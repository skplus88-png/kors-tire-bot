"""Payroll: pay stubs from the accountant -> Dropbox -> (later) Telegram.

Stage 1 (this version): read the info@ mailbox through Microsoft Graph
(app "KORS Mail Collector", Mail.Read application permission), find the
accountant's pay stub emails, save every PDF attachment to Dropbox and next to
each PDF the text pypdf reads out of it. Nothing is posted to Telegram yet:
the parser is written against that text in stage 2.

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
              '$select': 'id,subject,from,receivedDateTime,hasAttachments',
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


# ---------------------------------------------------------------- run

def folder_for(msg: dict) -> str:
    day = (msg.get('receivedDateTime') or '')[:10] or 'unknown-date'
    subj = BAD_IN_NAME.sub(' ', msg.get('subject') or 'no subject')
    subj = re.sub(r'\s+', ' ', subj).strip()[:80]
    return f'{PAYROLL_DIR}/{day} {subj}'


def run_once(now: datetime.datetime = None) -> str:
    """Save every new pay stub email. Returns a one-paragraph status."""
    now = now or datetime.datetime.now(datetime.timezone.utc)
    token = graph_token()
    msgs = payroll_messages(token, now)
    lines = [f'{now:%Y-%m-%d %H:%M} UTC: писем от {PAYROLL_SENDER_DOMAIN} с вложениями '
             f'за {PAYROLL_LOOKBACK_DAYS} дн. в {PAYROLL_MAILBOX}: {len(msgs)}']
    for m in msgs:
        if m['id'] in _done:
            continue
        files = attachments(token, m['id'])
        if not is_pay_stub_email(files):
            continue
        folder = folder_for(m)
        saved = []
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
            saved.append(f'{safe} ({len(data)} байт, текста {len(text)} знаков)')
        dropbox_put(f'{folder}/_message.json', json.dumps(
            {'id': m['id'], 'subject': m.get('subject'),
             'received': m.get('receivedDateTime'),
             'from': ((m.get('from') or {}).get('emailAddress') or {}).get('address')},
            ensure_ascii=False, indent=1).encode('utf-8'))
        _done.add(m['id'])
        lines.append(f'Сохранено в {folder}: ' + '; '.join(saved))
    return '\n'.join(lines)


def run_and_record() -> str:
    """run_once, and whatever happens leave PAYROLL/_status.txt behind."""
    try:
        status = 'OK\n' + run_once()
    except Exception as exc:
        log.error('Payroll run failed: %s', exc, exc_info=True)
        status = f'ОШИБКА\n{type(exc).__name__}: {exc}'
    try:
        dropbox_put(f'{PAYROLL_DIR}/_status.txt', status.encode('utf-8'))
    except Exception as exc:
        log.error('Payroll status not written: %s', exc)
    log.info('Payroll: %s', status.replace('\n', ' | '))
    return status
