"""Incoming Interac e-Transfer -> Asana task for store managers.

Every ETRANSFER_POLL_SECONDS the bot reads the info@korstire.ca mailbox
(Microsoft Graph, the payroll app's Mail.Read) for new letters from
notify@payments.interac.ca. For each incoming transfer it creates one task in
the Asana project E-Transfers (English, no assignee, no due date) and removes
the token owner from the task's followers. Transfers between our own accounts
(sender 8948135 CANADA INC.) are skipped.

Handled message ids and the start time live in Postgres (DATABASE_URL), so a
redeploy loses nothing and creates no duplicates. On the very first run only
letters from that moment on are taken.

Console: python etransfer.py status | once | dry <ISO time>
"""
import datetime
import html
import logging
import os
import re
import sys
from zoneinfo import ZoneInfo

import psycopg2
import requests

log = logging.getLogger('etransfer')

GRAPH = 'https://graph.microsoft.com/v1.0'
MAILBOX = os.environ.get('ETRANSFER_MAILBOX', 'info@korstire.ca')
INTERAC = 'notify@payments.interac.ca'
SKIP_SENDERS = [s.strip().upper() for s in
                os.environ.get('ETRANSFER_SKIP', '8948135').split(',') if s.strip()]

ASANA_TOKEN = os.environ.get('ASANA_TOKEN')
ASANA_PROJECT = os.environ.get('ETRANSFER_ASANA_PROJECT', '1221080953635912')
ASANA = 'https://app.asana.com/api/1.0'
ACTION_LINE = ("When you find what this payment is for, add a comment with the order "
               "number and anything else useful. Then mark this task complete.")
DATABASE_URL = os.environ.get('DATABASE_URL')
LOCAL_TZ = ZoneInfo(os.environ.get('LOCAL_TZ', 'America/Vancouver'))
MAX_PAGES = 40
# The mailbox is re-read from the newest handled letter minus this margin, not
# from the very first day: the query stays small, and a letter that lands late
# is still inside the window. Handled ids are in etransfer_seen, so no doubles.
OVERLAP = datetime.timedelta(days=3)


# ---------- storage ----------

def _db():
    return psycopg2.connect(DATABASE_URL)


def _init():
    with _db() as c, c.cursor() as cur:
        cur.execute("CREATE TABLE IF NOT EXISTS etransfer_kv (k text PRIMARY KEY, v text)")
        cur.execute("CREATE TABLE IF NOT EXISTS etransfer_seen ("
                    "msg_id text PRIMARY KEY, task_gid text, at timestamptz DEFAULT now())")


def _get(k):
    with _db() as c, c.cursor() as cur:
        cur.execute("SELECT v FROM etransfer_kv WHERE k=%s", (k,))
        r = cur.fetchone()
        return r[0] if r else None


def _set(k, v):
    with _db() as c, c.cursor() as cur:
        cur.execute("INSERT INTO etransfer_kv (k, v) VALUES (%s, %s) "
                    "ON CONFLICT (k) DO UPDATE SET v=EXCLUDED.v", (k, v))


def _seen(msg_id):
    with _db() as c, c.cursor() as cur:
        cur.execute("SELECT 1 FROM etransfer_seen WHERE msg_id=%s", (msg_id,))
        return cur.fetchone() is not None


def _mark(msg_id, task_gid):
    with _db() as c, c.cursor() as cur:
        cur.execute("INSERT INTO etransfer_seen (msg_id, task_gid) VALUES (%s, %s) "
                    "ON CONFLICT DO NOTHING", (msg_id, task_gid))


# ---------- Microsoft ----------
# Same Graph app as payroll ("KORS Mail Collector", Mail.Read application
# permission, client secret in MS_CLIENT_SECRET) — no separate sign-in.

def _messages(since):
    import payroll
    tok = payroll.graph_token()
    params = {
        '$filter': f"receivedDateTime ge {since} and from/emailAddress/address eq '{INTERAC}'",
        '$orderby': 'receivedDateTime asc',
        '$select': 'id,subject,receivedDateTime,body',
        '$top': '25',
    }
    # Graph gives the letters in pages; follow @odata.nextLink to the end so
    # that no letter is left behind however many have piled up.
    url, out = f'{GRAPH}/users/{MAILBOX}/messages', []
    for _ in range(MAX_PAGES):
        r = requests.get(url, params=params, timeout=60,
                         headers={'Authorization': 'Bearer ' + tok,
                                  'Prefer': 'outlook.body-content-type="text"'})
        if r.status_code != 200:
            raise RuntimeError(f'Graph {r.status_code}: {r.text[:300]}')
        data = r.json()
        out.extend(data.get('value', []))
        url, params = data.get('@odata.nextLink'), None
        if not url:
            return out
    raise RuntimeError(f'Graph: more than {MAX_PAGES} pages of Interac letters')


# ---------- parsing ----------

SUBJ_RECEIVED = re.compile(r"received \$([\d,]+\.\d\d) from (.+?) and it has been", re.I)
SUBJ_SENT_YOU = re.compile(r"e-Transfer:\s*(.+?) sent you money", re.I)


def _field(text, label):
    m = re.search(label + r"\s*:?\s*\n+\s*([^\n]+)", text)
    return m.group(1).strip() if m else ''


def parse(msg):
    """Interac letter -> dict, or None if it is not an incoming transfer."""
    subj = msg.get('subject') or ''
    body = html.unescape((msg.get('body') or {}).get('content') or '')
    amount = sender = None
    m = SUBJ_RECEIVED.search(subj)
    if m:
        amount, sender = m.group(1), m.group(2).strip()
    else:
        m = SUBJ_SENT_YOU.search(subj)
        if not m:
            return None
        sender = m.group(1).strip()
        a = re.search(r"\$([\d,]+\.\d\d)", body)
        amount = a.group(1) if a else ''
    if any(s in sender.upper() for s in SKIP_SENDERS):
        return 'skip'
    when = datetime.datetime.fromisoformat(msg['receivedDateTime'].replace('Z', '+00:00'))
    return {
        'amount': amount,
        'sender': sender,
        'message': _field(body, 'Message'),
        'reference': _field(body, 'Reference Number'),
        'received': when.astimezone(LOCAL_TZ).strftime('%b %d, %Y %I:%M %p'),
        'deposited': 'automatically deposited' in subj.lower(),
    }


def task_text(t):
    name = f"e-Transfer received: ${t['amount']} from {t['sender']}"
    lines = [f"Amount: ${t['amount']} CAD",
             f"From: {t['sender']}",
             f"Received: {t['received']} (Vancouver time)",
             f"Message from sender: {t['message'] or '—'}"]
    if t['reference']:
        lines.append(f"Interac reference: {t['reference']}")
    lines.append('Status: ' + ('deposited automatically' if t['deposited']
                               else 'not deposited yet — needs to be accepted'))
    lines.append(f"Source: Interac notification to {MAILBOX}")
    lines.append('')
    lines.append(ACTION_LINE)
    return name, '\n'.join(lines)


# ---------- Asana ----------

def _asana(method, path, **kw):
    r = requests.request(method, ASANA + path, timeout=30, headers={
        'Authorization': 'Bearer ' + ASANA_TOKEN}, **kw)
    r.raise_for_status()
    return r.json().get('data')


def create_task(t):
    name, notes = task_text(t)
    task = _asana('POST', '/tasks', json={'data': {
        'name': name, 'notes': notes, 'projects': [ASANA_PROJECT]}})
    me = _asana('GET', '/users/me')
    _asana('POST', f"/tasks/{task['gid']}/removeFollowers",
           json={'data': {'followers': [me['gid']]}})
    return task['gid']


# ---------- loop ----------

def run_once():
    """Returns list of (task name) created; raises on infrastructure errors."""
    _init()
    since = _get('since')
    if not since:
        _set('since', datetime.datetime.now(datetime.timezone.utc)
             .strftime('%Y-%m-%dT%H:%M:%SZ'))
        return []
    done = []
    start = _get('cursor') or since
    newest = None
    for msg in _messages(start):
        newest = msg['receivedDateTime']
        if _seen(msg['id']):
            continue
        t = parse(msg)
        if t is None or t == 'skip':
            _mark(msg['id'], t or '')
            continue
        gid = create_task(t)
        _mark(msg['id'], gid)
        done.append(task_text(t)[0])
        log.info('e-Transfer task %s: %s', gid, task_text(t)[0])
    # Every letter up to `newest` is handled now (an error above leaves the
    # cursor where it was). Move the cursor forward only, never before `since`.
    if newest:
        when = datetime.datetime.fromisoformat(newest.replace('Z', '+00:00')) - OVERLAP
        cur = max(when.strftime('%Y-%m-%dT%H:%M:%SZ'), since)
        if cur > start:
            _set('cursor', cur)
    return done


def status():
    _init()
    with _db() as c, c.cursor() as cur:
        cur.execute("SELECT count(*) FROM etransfer_seen WHERE task_gid ~ '^[0-9]+$'")
        n = cur.fetchone()[0]
    return {'since': _get('since'), 'tasks': n}


if __name__ == '__main__':
    logging.basicConfig(level=logging.INFO)
    cmd = sys.argv[1] if len(sys.argv) > 1 else ''
    if cmd == 'status':
        print(status())
    elif cmd == 'once':
        print(run_once())
    elif cmd == 'dry':
        # Parse the letters since a given ISO time, create nothing.
        for m in _messages(sys.argv[2]):
            print(m['receivedDateTime'], parse(m))
    else:
        print(__doc__)
