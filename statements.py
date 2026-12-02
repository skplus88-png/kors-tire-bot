"""Supplier statements: accounting@ -> Dropbox -> one Telegram line per statement.

Same pattern as payroll.py. Every email in accounting@ that carries a supplier
statement PDF (DT, NCT, Formula, Prema, Plett, ACE, Southwest, Cherry Hill...)
is saved to Dropbox (bot app folder, STATEMENTS/<supplier>/) and the amount owing
is posted to the Telegram topic «Стейтменты».

Nothing is guessed. The amount is taken only from the statement's aging row:
a run of 4-7 money figures on the statement where the last one equals the sum
of the others (Current + 30 + 60 + 90 ... = Balance). No such row, or two
different rows, and the message says «сумму не прочитал — смотри PDF».

DT sends one statement per account: 1054381 = Kelowna, 1088358 = Vernon.
"""
import datetime
import html
import json
import logging
import os
import re

import payroll   # Graph token, Dropbox upload, PDF text — same app and folder

log = logging.getLogger('kors-reports.statements')

STATEMENTS_MAILBOX = os.environ.get('STATEMENTS_MAILBOX', 'accounting@korstire.ca')
STATEMENTS_LOOKBACK_DAYS = int(os.environ.get('STATEMENTS_LOOKBACK_DAYS', '10'))
STATEMENTS_DIR = '/STATEMENTS'
DATABASE_URL = os.environ.get('DATABASE_URL')
GRAPH = payroll.GRAPH

DT_ACCOUNTS = {'1054381': 'Kelowna', '1088358': 'Vernon'}

# Sender -> supplier name. Anyone else: the name from the subject or the sender.
SUPPLIERS = {
    'statement@grtouchette.com': 'DT Tire',
    'noreply@tirebase.io': 'NCT (North Country Tire)',
    'info@northcountrytire.ca': 'NCT (North Country Tire)',
    'sales@formuladistributors.com': 'Formula Distributors',
    'rmceache@okanagan.net': 'Prema Okanagan North',
    'south-central-bc@premacanada.ca': 'Prema South Central',
    'office@southwestsales.ca': 'Southwest Sales',
    'noreply@acecourier.ca': 'ACE Courier',
    'ar-vernon@acecourier.ca': 'ACE Courier',
    'accounting@cherryhillcoffee.com': 'Cherry Hill Coffee',
}
# Bank, card and merchant statements are not supplier debts.
SKIP_SENDER = re.compile(r'scotiabank|wise\.com|rbc|commercecontrol|ringcentral|airtable|'
                         r'@korstire\.ca$|stripe\.com|affirm', re.I)
STATEMENT_WORD = re.compile(r'statement|ACCPS1NST', re.I)

PAID_PREFIX = 'stmok:'


# ---------------------------------------------------------------- storage

def _db():
    import psycopg2
    conn = psycopg2.connect(DATABASE_URL)
    conn.autocommit = True
    with conn.cursor() as cur:
        cur.execute('CREATE TABLE IF NOT EXISTS statements_seen ('
                    'msg_id TEXT PRIMARY KEY, posted_at TIMESTAMPTZ DEFAULT now(), '
                    'tg_message_id BIGINT, summary TEXT)')
    return conn


def topic_id_saved():
    conn = _db()
    try:
        with conn.cursor() as cur:
            cur.execute('CREATE TABLE IF NOT EXISTS statements_kv (k TEXT PRIMARY KEY, v TEXT)')
            cur.execute("SELECT v FROM statements_kv WHERE k='topic_id'")
            row = cur.fetchone()
            return int(row[0]) if row else None
    finally:
        conn.close()


def save_topic_id(tid: int):
    conn = _db()
    try:
        with conn.cursor() as cur:
            cur.execute('CREATE TABLE IF NOT EXISTS statements_kv (k TEXT PRIMARY KEY, v TEXT)')
            cur.execute("INSERT INTO statements_kv (k, v) VALUES ('topic_id', %s) "
                        "ON CONFLICT (k) DO UPDATE SET v = EXCLUDED.v", (str(tid),))
    finally:
        conn.close()


def seen_ids() -> set:
    conn = _db()
    try:
        with conn.cursor() as cur:
            cur.execute('SELECT msg_id FROM statements_seen')
            return {r[0] for r in cur.fetchall()}
    finally:
        conn.close()


def mark_seen(msg_id: str, tg_message_id=None, summary: str = ''):
    conn = _db()
    try:
        with conn.cursor() as cur:
            cur.execute('INSERT INTO statements_seen (msg_id, tg_message_id, summary) '
                        'VALUES (%s, %s, %s) ON CONFLICT (msg_id) DO NOTHING',
                        (msg_id, tg_message_id, summary))
    finally:
        conn.close()


# ---------------------------------------------------------------- mail

def candidate_messages(token: str, now: datetime.datetime) -> list:
    since = (now - datetime.timedelta(days=STATEMENTS_LOOKBACK_DAYS)).strftime('%Y-%m-%dT%H:%M:%SZ')
    url = f'{GRAPH}/users/{STATEMENTS_MAILBOX}/messages'
    params = {'$filter': f'receivedDateTime ge {since} and hasAttachments eq true',
              '$orderby': 'receivedDateTime asc',
              '$select': 'id,subject,from,receivedDateTime,hasAttachments,body',
              '$top': '100'}
    out = []
    while url:
        body = payroll.graph_get(token, url, params)
        params = None
        for m in body.get('value', []):
            addr = sender(m)
            if SKIP_SENDER.search(addr):
                continue
            out.append(m)
        url = body.get('@odata.nextLink')
    return out


def sender(msg: dict) -> str:
    return (((msg.get('from') or {}).get('emailAddress') or {}).get('address') or '').lower()


def sender_name(msg: dict) -> str:
    return (((msg.get('from') or {}).get('emailAddress') or {}).get('name') or '').strip()


def attachments(token: str, message_id: str) -> list:
    body = payroll.graph_get(
        token, f'{GRAPH}/users/{STATEMENTS_MAILBOX}/messages/{message_id}/attachments')
    import base64
    out = []
    for a in body.get('value', []):
        if a.get('@odata.type') != '#microsoft.graph.fileAttachment':
            continue
        name = a.get('name') or 'file'
        if name.lower().endswith('.pdf'):
            out.append((name, base64.b64decode(a.get('contentBytes') or '')))
    return out


# ---------------------------------------------------------------- reading

# "45 982,56$" (DT, French style) or "$1,064.71" / "1,203.97" / "($12.00)"
MONEY = re.compile(
    r'(?P<fr_neg>\()?(?P<fr>\d{1,3}(?:[   ]\d{3})*,\d{2})\s?\$(?P<fr_close>\))?'
    r'|(?P<us_neg>[(-])?\s?\$?\s?(?P<us>\d{1,3}(?:,\d{3})+\.\d{2}|\d+\.\d{2})(?P<us_close>\))?')


def money_values(text: str) -> list:
    vals = []
    for m in MONEY.finditer(text):
        if m.group('fr'):
            v = float(re.sub(r'[   ]', '', m.group('fr')).replace(',', '.'))
            if m.group('fr_neg') and m.group('fr_close'):
                v = -v
        else:
            v = float(m.group('us').replace(',', ''))
            if m.group('us_neg') == '-' or (m.group('us_neg') == '(' and m.group('us_close')):
                v = -v
        vals.append(round(v, 2))
    return vals


def aging_total(text: str):
    """(total, buckets) from the aging row, or (None, reason)."""
    vals = money_values(text)
    found = {}
    for size in range(7, 3, -1):
        for i in range(0, len(vals) - size + 1):
            w = vals[i:i + size]
            total, buckets = w[-1], w[:-1]
            if total == 0 or not any(buckets):
                continue
            if abs(round(sum(buckets), 2) - total) < 0.005:
                found.setdefault(size, {}).setdefault(total, buckets)
        if size in found:
            totals = found[size]
            if len(totals) == 1:
                total, buckets = next(iter(totals.items()))
                return total, buckets
            return None, 'нашлось несколько разных итогов: ' + ', '.join(
                money(t) for t in totals)
    return None, 'строки «по срокам = итог» в PDF нет'


REPLY = re.compile(r'^\s*(re|fw|fwd)\s*:', re.I)
INVOICE_FILE = re.compile(r'^inv|invoice', re.I)


def is_statement(msg: dict, name: str, text: str) -> bool:
    if REPLY.search(msg.get('subject') or ''):
        return False   # переписка по старому стейтменту, не новый стейтмент
    if INVOICE_FILE.search(name) and not STATEMENT_WORD.search(name):
        return False   # Prema шлёт инвойсы Inv000….pdf тем же письмом «From Prema…»
    if STATEMENT_WORD.search(msg.get('subject') or '') or STATEMENT_WORD.search(name):
        return True
    # Known supplier whose subject does not say so (Prema: «From Prema South Central BC»)
    return sender(msg) in SUPPLIERS and bool(re.search(r'statement', text[:1500], re.I))


def supplier_of(msg: dict) -> str:
    addr = sender(msg)
    if addr in SUPPLIERS:
        return SUPPLIERS[addr]
    m = re.search(r'Statement from (.+?)(?:\s+-\s+|$)', msg.get('subject') or '', re.I)
    if m:
        return m.group(1).strip().rstrip('.')
    return sender_name(msg) or addr


def location_of(msg: dict, supplier: str) -> str:
    subj = (msg.get('subject') or '')
    if supplier == 'DT Tire':
        for acc, loc in DT_ACCOUNTS.items():
            if acc in subj:
                return loc
        return ''
    if re.search(r'KELOWNA', subj, re.I):
        return 'Kelowna'
    if re.search(r'VERNON', subj, re.I):
        return 'Vernon'
    return ''


def money(x: float) -> str:
    return f'-${-x:,.2f}' if x < 0 else f'${x:,.2f}'


def received_local(msg: dict) -> datetime.datetime:
    from zoneinfo import ZoneInfo
    raw = (msg.get('receivedDateTime') or '').replace('Z', '+00:00')
    return datetime.datetime.fromisoformat(raw).astimezone(ZoneInfo('America/Vancouver'))


def build_line(msg: dict, supplier: str, loc: str, pdf_name: str, text: str, path: str) -> dict:
    total, info = aging_total(text)
    when = received_local(msg)
    title = supplier + (f' — {loc}' if loc else '')
    out = [f'🧾 <b>{html.escape(title)}</b>']
    if total is None:
        out.append(f'⚠️ Сумму не прочитал ({html.escape(info)}) — смотри PDF')
    else:
        out.append(f'По стейтменту: <b>{money(total)}</b>')
        if supplier == 'DT Tire':
            due = datetime.date(when.year, when.month, 20) if when.day <= 15 else None
            if due:
                out.append(f'Срок DT: до {due:%d.%m}')
        out.append('✅ сходится: сумма по срокам = итог')
    out.append(f'Пришёл {when:%d.%m %H:%M} · PDF: Dropbox /Apps/KORS Card Scans{html.escape(path)}')
    return {'title': title, 'total': total, 'text': '\n'.join(out)}


def folder_for(msg: dict, supplier: str, loc: str) -> str:
    day = received_local(msg).strftime('%Y-%m-%d')
    name = payroll.BAD_IN_NAME.sub(' ', supplier + (f' {loc}' if loc else ''))
    return f'{STATEMENTS_DIR}/{name}/{day}'


# ---------------------------------------------------------------- run

def collect(now: datetime.datetime = None, dry: bool = False):
    """New statements -> (status, [(msg_id, text, summary)]). dry: read only, save nothing."""
    now = now or datetime.datetime.now(datetime.timezone.utc)
    token = payroll.graph_token()
    msgs = candidate_messages(token, now)
    done = set() if dry else seen_ids()
    lines = [f'{now:%Y-%m-%d %H:%M} UTC: писем с вложениями за '
             f'{STATEMENTS_LOOKBACK_DAYS} дн. в {STATEMENTS_MAILBOX}: {len(msgs)}']
    to_post = []
    for m in msgs:
        if m['id'] in done:
            continue
        files = attachments(token, m['id'])
        found = []
        for name, data in files:
            try:
                text = payroll.pdf_text(data)
            except Exception as exc:
                text = f'PDF NOT READ: {type(exc).__name__}: {exc}'
            if is_statement(m, name, text):
                found.append((name, data, text))
        if not found:
            if not dry:
                if STATEMENT_WORD.search(m.get('subject') or ''):
                    lines.append(f'Пропущено (в теме statement, но PDF не стейтмент): {m.get("subject")}')
                mark_seen(m['id'], None, 'не стейтмент')   # не скачивать его снова
            continue
        supplier = supplier_of(m)
        loc = location_of(m, supplier)
        folder = folder_for(m, supplier, loc)
        for name, data, text in found:
            safe = payroll.BAD_IN_NAME.sub(' ', name)
            path = f'{folder}/{safe}'
            if not dry:
                payroll.dropbox_put(path, data)
                payroll.dropbox_put(path + '.txt', text.encode('utf-8'))
            line = build_line(m, supplier, loc, name, text, path)
            to_post.append((m['id'], line['text'],
                            f"{line['title']}: {money(line['total']) if line['total'] is not None else '—'}"))
            lines.append(f"{line['title']}: {money(line['total']) if line['total'] is not None else 'НЕ ПРОЧИТАНО'} "
                         f"({m.get('subject')}, {name})")
        if not dry:
            payroll.dropbox_put(f'{folder}/_message.json', json.dumps(
                {'id': m['id'], 'subject': m.get('subject'), 'from': sender(m),
                 'received': m.get('receivedDateTime')}, ensure_ascii=False, indent=1).encode('utf-8'))
    return '\n'.join(lines), to_post


def preview() -> str:
    """What would be posted now, without saving or marking anything (Railway console)."""
    status, to_post = collect(dry=True)
    return status + '\n\n' + '\n\n'.join(t for _, t, _ in to_post)


def debug(subject_part: str):
    """Console: text pypdf reads from the PDFs of emails whose subject contains subject_part."""
    token = payroll.graph_token()
    for m in candidate_messages(token, datetime.datetime.now(datetime.timezone.utc)):
        if subject_part.lower() in (m.get('subject') or '').lower():
            for name, data in attachments(token, m['id']):
                text = payroll.pdf_text(data)
                print('=====', m.get('subject'), '|', name, '| bytes', len(data), '| chars', len(text))
                print(text[:1500])
                print('money:', money_values(text)[:40])


def log_paid(summary: str, when: str, who: str):
    safe = payroll.BAD_IN_NAME.sub(' ', f'{when.replace(":", "-")} {summary}')[:150]
    payroll.dropbox_put(f'{STATEMENTS_DIR}/_paid/{safe}.txt',
                        f'{when}\t{summary}\tотметил {who}\n'.encode('utf-8'))


def record_status(status: str):
    try:
        payroll.dropbox_put(f'{STATEMENTS_DIR}/_status.txt', status.encode('utf-8'))
    except Exception as exc:
        log.error('Statements status not written: %s', exc)
    log.info('Statements: %s', status.replace('\n', ' | '))
