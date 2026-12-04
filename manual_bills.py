"""Bills paid by hand (no autopay): reminder in the Telegram topic «Стейтменты».

Source of the list: /0_KORS-AI/_LOG/2026-12-04T2225Z--oplata-schetov-prosrochki-svyaz-ohrana-oplacheny--t8vr.md
(Shaw Hunter Court, Telus Hunter Court, Wiltech Vernon). Everything else on
phone/internet/alarm is on autopay and is not listed here.

One message per bill per cycle. It appears on the reminder day and keeps trying
until the due day, so a bot restart on the reminder day does not lose it.
No amounts are invented: the message names the account and the date only.
"""
import datetime

BILLS = [
    {'key': 'shaw-01883399666',
     'title': 'Shaw — интернет и камеры, Hunter Court (Kelowna)',
     'account': '018-8339-9666',
     'how': 'онлайн-банк Scotiabank, получатель Shaw Cable',
     'months': range(1, 13), 'due_day': 18, 'remind_before': 5,
     'note': 'автосписания нет; просрочка — 2% в месяц'},
    {'key': 'telus-6080736633',
     'title': 'Telus — Fibre Internet, Hunter Court (Kelowna)',
     'account': '608073663 3',
     'how': 'онлайн-банк Scotiabank, получатель TELUS Communications',
     'months': range(1, 13), 'bill_day': 21,
     'note': 'автосписания нет; счёт от 21-го, срок в самом счёте; просрочка — 2,91% в месяц'},
    {'key': 'wiltech-WS00001376',
     'title': 'Wiltech Security — охрана, Vernon',
     'account': 'клиент WS00001376',
     'how': 'перевод вручную',
     'months': (2, 5, 8, 11), 'bill_day': 1,
     'note': 'счёт раз в квартал, срок — по получении'},
]


def window(bill: dict, today: datetime.date):
    """(cycle_date, first_day, last_day) of this month's reminder, or None."""
    if today.month not in bill['months']:
        return None
    if 'due_day' in bill:
        due = today.replace(day=bill['due_day'])
        return due, due - datetime.timedelta(days=bill['remind_before']), due
    issued = today.replace(day=bill['bill_day'])
    first = issued + datetime.timedelta(days=1)   # счёт приходит в день выставления
    return issued, first, first + datetime.timedelta(days=7)


def due_now(today: datetime.date, seen: set) -> list:
    """[(seen_key, text_html, summary)] to post today."""
    out = []
    for b in BILLS:
        w = window(b, today)
        if not w:
            continue
        cycle, first, last = w
        if not (first <= today <= last):
            continue
        key = f"manual:{b['key']}:{cycle.isoformat()}"
        if key in seen:
            continue
        if 'due_day' in b:
            when = f'срок оплаты {cycle:%d.%m.%Y}'
        else:
            when = f'счёт от {cycle:%d.%m.%Y} — оплатить'
        text = '\n'.join([
            f'📌 <b>Оплатить вручную: {b["title"]}</b>',
            f'Счёт {b["account"]} · {when}',
            f'Как: {b["how"]}',
            f'{b["note"]}',
            'Сумма — в счёте поставщика (accounting@).',
        ])
        out.append((key, text, f'вручную: {b["title"]} {cycle:%d.%m}'))
    return out
