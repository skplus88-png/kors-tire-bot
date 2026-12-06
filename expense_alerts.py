"""Expense table robot -> Telegram: bills that did not arrive.

The scheduled Claude robot «Таблица расходов» (set up 05.12.2026) writes one
empty .md file per late bill into the bot's Dropbox app folder, sub-folder
EXPENSE_ALERTS; the alert text is the file name. This module posts each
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


def collect(seen: set) -> list:
    """[(seen_key, text_html, summary)] for alert files not posted yet.

    The bot's Dropbox app can list files but has no files.content.read scope,
    so the robot puts the alert into the FILE NAME:
    "<YYYY-MM-DD> -- <one alert line>.md". Files of one date go in one message.
    """
    by_day = {}
    for name in list_files():
        key = f'expalert:{name}'
        if key in seen or ' -- ' not in name:
            continue
        day, line = name[:-3].split(' -- ', 1)
        by_day.setdefault(day.strip(), []).append((key, line.strip()))
    out = []
    for day in sorted(by_day):
        items = by_day[day]
        lines = [f'⚠️ <b>Счета не пришли — {html.escape(day)}</b>']
        lines += [f'• {html.escape(line)}' for _, line in items]
        msg = '\n'.join(lines)[:MAX_LEN]
        keys = [k for k, _ in items]
        out.append((keys, msg, f'счета не пришли: {day} ({len(items)})'))
    return out
