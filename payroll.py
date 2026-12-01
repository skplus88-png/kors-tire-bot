"""Payroll: pay stubs from the accountant -> Dropbox -> (later) Telegram.

Read the info@ mailbox through Microsoft Graph (app "KORS Mail Collector",
Mail.Read application permission), find the accountant's pay stub emails, save
every PDF attachment to Dropbox and next to each PDF the text pypdf reads out
of it, then read the net pay of every person out of the PP-*.pdf stubs.

Nothing is guessed. A person counts only when the stub balances:
Total Pay (a "$" figure printed on the stub) = Net Pay + Taxes + Deductions.
One stub that does not balance, or one page without a name or net pay, and
the message says so instead of giving a list.

Dropbox: the bot's app folder (/Apps/KORS Card Scans), sub-folder PAYROLL.
Every run writes PAYROLL/_status.txt so the result can be checked without logs.
"""
import base64
import datetime
import io
import json
import logging
import os
import re

import requests

log = logging.getLogger('kors-reports.payroll')

MS_TENANT_ID = os.environ.get('MS_TENANT_ID', '4533cce6-c54f-4fba-ae5e-bc8e44bc59d3')
MS_CLIENT_ID = os.environ.get('MS_CLIENT_ID', '621dea03-417e-46a7-b4ff-214318123cee')
MS_CLIENT_SECRET = os.environ.get('MS_CLIENT_SECRET')
PAYROLL_MAILBOX = os.environ.get('PAYROLL_MAILBOX', 'info@korstire.ca')
PAYROLL_SENDER_DOMAIN = os.environ.get('PAYROLL_SENDER_DOMAIN', 'timan-associates.com')
PAYROLL_LOOKBACK_DAYS = int(os.environ.get('PAYROLL_LOOKBACK_DAYS', '14'))
PAYROLL_DIR = '/PAYROLL'

DROPBOX_APP_KEY = os.environ.get('DROPBOX_APP_KEY')
DROPBOX_APP_SECRET = os.environ.get('DROPBOX_APP_SECRET')
DROPBOX_REFRESH_TOKEN = os.environ.get('DROPBOX_REFRESH_TOKEN')

GRAPH = 'https://graph.microsoft.com/v1.0'
BAD_IN_NAME = re.compile(r'[/\\:?*"<>|]')

_done = set()   # message ids saved since this process started


# ---------------------------------------------------------------- Graph

def graph_token() -> str:
    if not MS_CLIENT_SECRET:
        raise RuntimeError('MS_CLIENT_SECRET не задан в Railway')
    r = requests.post(
        f'https://login.microsoftonline.com/{MS_TENANT_ID}/oauth2/v2.0/token',
        data={'grant_type': 'client_credentials', 'client_id': MS_CLIENT_ID,
              'client_secret': MS_CLIENT_SECRET,
              'scope': 'https://graph.microsoft.com/.default'},
        timeout=30)
    if r.status_code != 200:
        raise RuntimeError(f'Microsoft не выдал токен: {r.status_code} {r.text[:300]}')
    return r.json()['access_token']


def graph_get(token: str, url: str, params=None) -> dict:
    r = requests.get(url, params=params, timeout=60,
                     headers={'Authorization': f'Bearer {token}'})
    if r.status_code != 200:
        raise RuntimeError(f'Graph {r.status_code}: {r.text[:300]}')
    return r.json()


def payroll_messages(token: str, now: datetime.datetime) -> list:
    """Messages in the mailbox from the accountant's domain that carry PP-*.pdf."""
    since = (now - datetime.timedelta(days=PAYROLL_LOOKBACK_DAYS)).strftime('%Y-%m-%dT%H:%M:%SZ')
    url = f'{GRAPH}/users/{PAYROLL_MAILBOX}/messages'
    params = {'$filter': f'receivedDateTime ge {since}',
              '$orderby': 'receivedDateTime desc',
              '$select': 'id,subject,from,receivedDateTime,hasAttachments,body',
              '$top': '100'}
    found = []
    while url:
        body = graph_get(token, url, params)
        params = None
        for m in body.get('value', []):
            addr = (((m.get('from') or {}).get('emailAddress') or {}).get('address') or '').lower()
            if m.get('hasAttachments') and addr.endswith('@' + PAYROLL_SENDER_DOMAIN):
                found.append(m)
        url = body.get('@odata.nextLink')
    return found


def attachments(token: str, message_id: str) -> list:
    body = graph_get(token, f'{GRAPH}/users/{PAYROLL_MAILBOX}/messages/{message_id}/attachments')
    out = []
    for a in body.get('value', []):
        if a.get('@odata.type') != '#microsoft.graph.fileAttachment':
            continue
        out.append((a.get('name') or 'file', base64.b64decode(a.get('contentBytes') or '')))
    return out


def is_pay_stub_email(files: list) -> bool:
    return any(n.upper().startswith('PP-') and n.lower().endswith('.pdf') for n, _ in files)


# ---------------------------------------------------------------- Dropbox

_DBX = {'value': None, 'expires': datetime.datetime.min}


def dropbox_token() -> str:
    now = datetime.datetime.utcnow()
    if _DBX['value'] and now < _DBX['expires']:
        return _DBX['value']
    if not (DROPBOX_APP_KEY and DROPBOX_APP_SECRET and DROPBOX_REFRESH_TOKEN):
        raise RuntimeError('Dropbox не настроен (DROPBOX_APP_KEY/SECRET/REFRESH_TOKEN)')
    r = requests.post('https://api.dropboxapi.com/oauth2/token',
                      data={'grant_type': 'refresh_token',
                            'refresh_token': DROPBOX_REFRESH_TOKEN},
                      auth=(DROPBOX_APP_KEY, DROPBOX_APP_SECRET), timeout=20)
    if r.status_code != 200:
        raise RuntimeError(f'Dropbox refused the refresh token: {r.status_code} {r.text[:200]}')
    body = r.json()
    _DBX['value'] = body['access_token']
    _DBX['expires'] = now + datetime.timedelta(seconds=int(body.get('expires_in', 14400)) - 60)
    return _DBX['value']


def dropbox_put(path: str, data: bytes):
    """Write (overwrite) one file. Returns the path Dropbox stored it under."""
    args = {'path': path, 'mode': 'overwrite', 'autorename': False, 'mute': True}
    r = requests.post('https://content.dropboxapi.com/2/files/upload',
                      headers={'Authorization': f'Bearer {dropbox_token()}',
                               'Dropbox-API-Arg': json.dumps(args, ensure_ascii=True),
                               'Content-Type': 'application/octet-stream'},
                      data=data, timeout=120)
    if r.status_code != 200:
        raise RuntimeError(f'Dropbox upload {path}: {r.status_code} {r.text[:200]}')
    return r.json().get('path_display', path)


# ---------------------------------------------------------------- PDF text

def pdf_text(data: bytes) -> str:
    from pypdf import PdfReader
    reader = PdfReader(io.BytesIO(data))
    pages = []
    for i, page in enumerate(reader.pages, 1):
        pages.append(f'===== PAGE {i} =====\n{page.extract_text() or ""}')
    return '\n'.join(pages)


# ---------------------------------------------------------------- parse

MONEY = re.compile(r'^\$(-?[\d,]+\.\d\d)$')
DATE = re.compile(r'^(\d{4})\.(\d\d)\.(\d\d)$')
WARN_WORDS = re.compile(r'balance|advance|remaining|already (been )?(paid|transferred)|'
                        r'e-?transfer|owing|owed|deduct|correction|corrected|revised|instead',
                        re.I)


def _num(x: str) -> float:
    return round(float(x.replace(',', '')), 2)


def parse_stub_page(text: str) -> dict:
    """One page = one person. Raises ValueError when anything is missing."""
    lines = [l.strip() for l in text.splitlines()]
    nets = [l for l in lines if l.startswith('NET PAY: $')]
    if len(nets) != 1:
        raise ValueError(f'строк «NET PAY: $» на странице {len(nets)}, нужна одна')
    i = lines.index(nets[0])
    net = _num(nets[0][len('NET PAY: $'):])
    after = [MONEY.match(l) for l in lines[i + 1:i + 3]]
    if not all(after):
        raise ValueError('после NET PAY нет двух сумм (налоги, удержания)')
    taxes, deductions = (_num(m.group(1)) for m in after)
    gross = round(net + taxes + deductions, 2)
    printed = {_num(m.group(1)) for m in (MONEY.match(l) for l in lines) if m}
    if gross not in printed:
        raise ValueError(f'не сходится: на руки {net:,.2f} + налоги {taxes:,.2f} + '
                         f'удержания {deductions:,.2f} = {gross:,.2f}, такой суммы '
                         f'«Total Pay» в листке нет')
    names = [l for k, l in enumerate(lines[:-1])
             if l and l == lines[k + 1] and re.fullmatch(r"[A-Za-z][A-Za-z .'\-]+", l)
             and 'CANADA INC' not in l.upper()]
    if not names:
        raise ValueError('не найдено имя')
    dates = sorted({datetime.date(int(m[1]), int(m[2]), int(m[3]))
                    for m in (DATE.match(l) for l in lines) if m})
    if len(dates) < 2:
        raise ValueError('не найден период')
    return {'name': names[0], 'net': net, 'taxes': taxes, 'deductions': deductions,
            'gross': gross, 'start': dates[0], 'end': dates[-1]}


def split_pages(text: str) -> list:
    return [p for p in re.split(r'===== PAGE \d+ =====\n', text) if p.strip()]


def parse_das(text: str):
    """Total to remit = the figure that equals three other figures added up."""
    vals = sorted({_num(m.group(1)) for m in (MONEY.match(l.strip()) for l in text.splitlines()) if m})
    for total in sorted(vals, reverse=True):
        rest = [v for v in vals if v < total]
        for a in range(len(rest)):
            for b in range(a + 1, len(rest)):
                for c in range(b + 1, len(rest)):
                    if round(rest[a] + rest[b] + rest[c], 2) == total:
                        return total
    return None


def body_text(msg: dict) -> str:
    raw = ((msg.get('body') or {}).get('content') or '')
    raw = re.sub(r'(?is)<(style|script).*?</\1>', ' ', raw)
    raw = re.sub(r'<[^>]+>', ' ', raw)
    raw = (raw.replace('&nbsp;', ' ').replace('&amp;', '&').replace('&#8211;', '-')
              .replace('–', '-'))
    return re.sub(r'\s+', ' ', raw).strip()


def money(x: float) -> str:
    return f'${x:,.2f}'


def build_message(msg: dict, files: dict, folder: str) -> str:
    """files: name -> extracted text. Returns the Telegram text (HTML)."""
    import html
    out = ['💵 <b>Зарплата — к переводу</b>']
    problems, grand = [], 0.0
    stubs = sorted(n for n in files if n.upper().startswith('PP-') and n.lower().endswith('.pdf'))
    for name in stubs:
        pages = split_pages(files[name])
        people = []
        for k, page in enumerate(pages, 1):
            try:
                people.append(parse_stub_page(page))
            except ValueError as exc:
                problems.append(f'{name}, стр. {k}: {exc}')
        if not people:
            continue
        periods = {(p['start'], p['end']) for p in people}
        per = '; '.join(f'{a:%d.%m}–{b:%d.%m.%Y}' for a, b in sorted(periods))
        out.append(f'\n<b>{per}</b>')
        for p in people:
            out.append(f'• {html.escape(p["name"])} — <b>{money(p["net"])}</b>')
        sub = round(sum(p['net'] for p in people), 2)
        grand += sub
        out.append(f'Итого: {money(sub)}')
    names = [l for l in out if l.startswith('• ')]
    if len(names) != len(set(names)):
        problems.append('один и тот же человек встречается дважды')
    if not stubs:
        problems.append('в письме нет листков PP-*.pdf')
    if problems:
        return ('⛔ <b>Зарплата: список НЕ выдаю — листки не сошлись</b>\n'
                + '\n'.join(html.escape(p) for p in problems)
                + f'\n\nПисьмо: {html.escape(msg.get("subject") or "")}\nPDF: {html.escape(folder)}')
    out.append(f'\n<b>Всего к переводу: {money(round(grand, 2))}</b>')
    das = [n for n in files if n.upper().startswith('DAS') and n.lower().endswith('.pdf')]
    body = body_text(msg)
    if das:
        total = parse_das(files[das[0]])
        due = re.search(r'due (?:by|on) ([A-Z][a-z]+ \d{1,2}, \d{4})', body)
        if total:
            out.append(f'\nНалоги в CRA (не сотрудникам): {money(total)}'
                       + (f', срок {due.group(1)}' if due else ''))
        else:
            out.append('\n⚠️ Сумму налогов в CRA из DAS не прочитал — смотри PDF')
    warn = [s.strip() for s in re.split(r'(?<=[.!?])\s+', body) if WARN_WORDS.search(s)]
    if warn:
        out.append('\n⚠️ <b>В письме Алёны есть про остаток/аванс — суммы выше могут '
                   'быть не к переводу целиком:</b>\n«' + html.escape(' '.join(warn)[:600]) + '»')
    out.append('\n✅ У каждого сходится: начислено = на руки + налоги + удержания.')
    out.append(f'PDF: Dropbox {html.escape("/Apps/KORS Card Scans" + folder)}')
    return '\n'.join(out)


# ---------------------------------------------------------------- run

def folder_for(msg: dict) -> str:
    day = (msg.get('receivedDateTime') or '')[:10] or 'unknown-date'
    subj = BAD_IN_NAME.sub(' ', msg.get('subject') or 'no subject')
    subj = re.sub(r'\s+', ' ', subj).strip()[:80]
    return f'{PAYROLL_DIR}/{day} {subj}'


def dropbox_exists(path: str) -> bool:
    r = requests.post('https://api.dropboxapi.com/2/files/get_metadata',
                      headers={'Authorization': f'Bearer {dropbox_token()}',
                               'Content-Type': 'application/json'},
                      data=json.dumps({'path': path}), timeout=30)
    if r.status_code == 200:
        return True
    if r.status_code == 409 and 'not_found' in r.text:
        return False
    raise RuntimeError(f'Dropbox get_metadata {path}: {r.status_code} {r.text[:200]}')


def dropbox_get(path: str) -> bytes:
    r = requests.post('https://content.dropboxapi.com/2/files/download',
                      headers={'Authorization': f'Bearer {dropbox_token()}',
                               'Dropbox-API-Arg': json.dumps({'path': path}, ensure_ascii=True)},
                      timeout=60)
    if r.status_code != 200:
        raise RuntimeError(f'Dropbox download {path}: {r.status_code} {r.text[:200]}')
    return r.content


def collect(now: datetime.datetime = None):
    """Save every new pay stub email. Returns (status, [(folder, telegram text)])."""
    now = now or datetime.datetime.now(datetime.timezone.utc)
    token = graph_token()
    msgs = payroll_messages(token, now)
    lines = [f'{now:%Y-%m-%d %H:%M} UTC: писем от {PAYROLL_SENDER_DOMAIN} с вложениями '
             f'за {PAYROLL_LOOKBACK_DAYS} дн. в {PAYROLL_MAILBOX}: {len(msgs)}']
    to_post = []
    for m in msgs:
        if m['id'] in _done:
            continue
        folder = folder_for(m)
        if dropbox_exists(f'{folder}/_sent.txt'):
            sent = dropbox_get(f'{folder}/_sent.txt').decode('utf-8', 'replace')
            if 'message_id=' not in sent and dropbox_exists(f'{folder}/_message_to_telegram.txt'):
                # sent before the "paid" buttons existed: post once more, with buttons
                text = dropbox_get(f'{folder}/_message_to_telegram.txt').decode('utf-8')
                to_post.append((m['id'], folder, text))
                lines.append(f'Повтор с кнопками: {folder}')
            else:
                _done.add(m['id'])
            continue
        files = attachments(token, m['id'])
        if not is_pay_stub_email(files):
            _done.add(m['id'])
            continue
        texts = {}
        for name, data in files:
            if not name.lower().endswith('.pdf'):
                continue
            safe = BAD_IN_NAME.sub(' ', name)
            dropbox_put(f'{folder}/{safe}', data)
            try:
                text = pdf_text(data)
            except Exception as exc:
                text = f'PDF NOT READ: {type(exc).__name__}: {exc}'
            dropbox_put(f'{folder}/{safe}.txt', text.encode('utf-8'))
            texts[safe] = text
        dropbox_put(f'{folder}/_message.json', json.dumps(
            {'id': m['id'], 'subject': m.get('subject'),
             'received': m.get('receivedDateTime'),
             'from': ((m.get('from') or {}).get('emailAddress') or {}).get('address'),
             'body': body_text(m)},
            ensure_ascii=False, indent=1).encode('utf-8'))
        text = build_message(m, texts, folder)
        dropbox_put(f'{folder}/_message_to_telegram.txt', text.encode('utf-8'))
        to_post.append((m['id'], folder, text))
        lines.append(f'Новое письмо: {folder} — к отправке в Telegram')
    return '\n'.join(lines), to_post


def mark_sent(msg_id: str, folder: str, when: str, message_id: int = None):
    dropbox_put(f'{folder}/_sent.txt',
                f'Отправлено в Telegram {when}\nmessage_id={message_id}\n'.encode('utf-8'))
    _done.add(msg_id)


# ---------------------------------------------------------------- "paid" buttons

BULLET = re.compile(r'^• (.+?) — <b>\$([\d,]+\.\d\d)</b>$')
PERIOD = re.compile(r'^<b>\d\d\.\d\d–')
PAID_PREFIX = 'payok:'


def people_in(text_html: str) -> list:
    """[(name, amount)] in the order they stand in the message."""
    out = []
    for line in text_html.split('\n'):
        m = BULLET.match(line)
        if m:
            out.append((m.group(1), _num(m.group(2))))
    return out


def button_data(name: str) -> str:
    return (PAID_PREFIX + name)[:64]


def remove_paid(text_html: str, data: str):
    """Drop the person the button stands for. Returns (new text or None when
    nobody is left, (name, amount) removed or None when already gone)."""
    lines = text_html.split('\n')
    gone = None
    for k, line in enumerate(lines):
        m = BULLET.match(line)
        if m and button_data(m.group(1)) == data:
            gone = (m.group(1), _num(m.group(2)))
            del lines[k]
            break
    if gone is None:
        return text_html, None
    out, k = [], 0
    while k < len(lines):
        line = lines[k]
        if PERIOD.match(line):
            j = k + 1
            bullets = []
            while j < len(lines) and BULLET.match(lines[j]):
                bullets.append(lines[j]); j += 1
            has_total = j < len(lines) and lines[j].startswith('Итого:')
            if bullets:
                out.append(line); out.extend(bullets)
                sub = round(sum(_num(BULLET.match(b).group(2)) for b in bullets), 2)
                out.append(f'Итого: {money(sub)}')
            elif out and out[-1] == '':
                out.pop()
            k = j + (1 if has_total else 0)
            continue
        out.append(line); k += 1
    left = people_in('\n'.join(out))
    if not left:
        return None, gone
    rest = round(sum(a for _, a in left), 2)
    out = [f'<b>Осталось перевести: {money(rest)}</b>'
           if (l.startswith('<b>Всего к переводу:') or l.startswith('<b>Осталось перевести:')) else l
           for l in out]
    return '\n'.join(out), gone


def log_paid(name: str, amount: float, when: str, who: str):
    path = f'{PAYROLL_DIR}/_paid_log.txt'
    old = dropbox_get(path).decode('utf-8') if dropbox_exists(path) else ''
    dropbox_put(path, (old + f'{when}\t{name}\t{money(amount)}\tотметил {who}\n').encode('utf-8'))


def topic_id_saved():
    path = f'{PAYROLL_DIR}/_topic.txt'
    return int(dropbox_get(path).decode().strip()) if dropbox_exists(path) else None


def save_topic_id(tid: int):
    dropbox_put(f'{PAYROLL_DIR}/_topic.txt', str(tid).encode())


def record_status(status: str):
    try:
        dropbox_put(f'{PAYROLL_DIR}/_status.txt', status.encode('utf-8'))
    except Exception as exc:
        log.error('Payroll status not written: %s', exc)
    log.info('Payroll: %s', status.replace('\n', ' | '))
