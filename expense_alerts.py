"""Expense table robot -> Telegram: bills that did not arrive.

The scheduled Claude robot «Таблица расходов» (set up 05.12.2026) writes one
new .md file per day into the bot's Dropbox app folder, sub-folder
EXPENSE_ALERTS, only when some bill did not arrive. This module posts each
new file once into the topic «Стейтменты» and remembers it in statements_seen
(key expalert:<file name>), so a restart never posts it twice.
"""
import html
import json

import requests

import payroll

ALERTS_DIR = '/EXPENSE_ALERTS'
MAX_LEN = 3500


def list_files() -> list:
    """Names of .md files in ALERTS_DIR, oldest first. Empty list if the folder is missing."""
    r = requests.post('https://api.dropboxapi.com/2/files/list_folder',
                      headers={'Authorization': f'Bearer {payroll.dropbox_token()}',
                               'Content-Type': 'application/json'},
                      data=json.dumps({'path': ALERTS_DIR}), timeout=30)
    if r.status_code == 409 and 'not_found' in r.text:
        return []
    if r.status_code != 200:
        raise RuntimeError(f'Dropbox list_folder {ALERTS_DIR}: {r.status_code} {r.text[:200]}')
    body = r.json()
    entries = body.get('entries', [])
    while body.get('has_more'):
        r = requests.post('https://api.dropboxapi.com/2/files/list_folder/continue',
                          headers={'Authorization': f'Bearer {payroll.dropbox_token()}',
                                   'Content-Type': 'application/json'},
                          data=json.dumps({'cursor': body['cursor']}), timeout=30)
        if r.status_code != 200:
            raise RuntimeError(f'Dropbox list_folder/continue: {r.status_code} {r.text[:200]}')
        body = r.json()
        entries += body.get('entries', [])
    names = [e['name'] for e in entries
             if e.get('.tag') == 'file' and e['name'].endswith('.md') and not e['name'].startswith('_')]
    return sorted(names)


def to_message(text: str) -> str:
    """Plain text of the alert file -> Telegram HTML."""
    lines = [ln.rstrip() for ln in text.strip().splitlines() if ln.strip()]
    if not lines:
        return ''
    head = lines[0].lstrip('# ').strip()
    body = [html.escape(ln.lstrip('-* ').strip()) for ln in lines[1:]]
    msg = '\n'.join([f'⚠️ <b>{html.escape(head)}</b>'] + [f'• {ln}' for ln in body])
    return msg[:MAX_LEN]


def collect(seen: set) -> list:
    """[(seen_key, text_html, summary)] for alert files not posted yet."""
    out = []
    for name in list_files():
        key = f'expalert:{name}'
        if key in seen:
            continue
        raw = payroll.dropbox_get(f'{ALERTS_DIR}/{name}').decode('utf-8', 'replace')
        msg = to_message(raw)
        if msg:
            out.append((key, msg, f'счета не пришли: {name}'))
    return out
