"""KORS Tire reports bot.

Posts automatic reports into the Telegram group "KORS Reports"
(a group with topics; one topic per report category).

Reports
- Meta ads, daily at REPORT_HOUR local time -> topic "Marketing".

Commands
- /id      chat id, topic id, user id
- /health  checks the Meta connection
- /report  sends the Meta report now to the Marketing topic
- /sources [days]  where paying customers come from -> Sales topic (also weekly, Monday)
- /refunds [days]  changes to Shopify orders (refund, return, exchange, edit, cancel) of the last N days -> Refunds topic (also daily, for yesterday)

Background
- payroll: every 15 min reads the accountant's pay stub emails in info@,
  saves the PDFs (and their text) to Dropbox /Apps/KORS Card Scans/PAYROLL and
  posts who gets how much (net pay, read from the stubs) to topic "Зарплата"
  (created by the bot on first use). Once per email (marker _sent.txt).
  Each person has a "✅ Оплачено" button: the line disappears, the remaining
  total is recounted, the message is deleted when everybody is paid; every
  press is logged as a file in PAYROLL/_paid/.

The old call-card -> Kommo lead bot lived here until 30 Nov 2026; it is in
git history (commit f81c8a2 and earlier).
"""
import asyncio
import datetime
import html
import logging
import os
import zoneinfo
from zoneinfo import ZoneInfo

import requests

# Time zone rules come from the tzdata package (requirements.txt), not from the
# zone files of the server image: those were old and put Vancouver an hour off.
zoneinfo.reset_tzpath(to=[])

import payroll
import statements
import manual_bills
import expense_alerts
import etransfer
import refunds
import sources
from telegram import (BotCommand, BotCommandScopeAllPrivateChats,
                      InlineKeyboardButton, InlineKeyboardMarkup, Update)
from telegram.error import RetryAfter
from telegram.ext import (Application, CallbackQueryHandler, CommandHandler,
                          ContextTypes)

logging.basicConfig(format='%(asctime)s %(levelname)s %(message)s',
                    level=logging.INFO)
logging.getLogger('httpx').setLevel(logging.WARNING)
log = logging.getLogger('kors-reports')

TELEGRAM_TOKEN = os.environ['TELEGRAM_TOKEN']
ADMIN_CHAT_ID = os.environ.get('ADMIN_CHAT_ID')
LOCAL_TZ = ZoneInfo(os.environ.get('LOCAL_TZ', 'America/Vancouver'))

REPORTS_CHAT_ID = int(os.environ.get('REPORTS_CHAT_ID', '-1005683194620'))
MARKETING_TOPIC_ID = int(os.environ.get('MARKETING_TOPIC_ID', '2'))
SALES_TOPIC_ID = os.environ.get('SALES_TOPIC_ID', '3')
SOURCES_DAYS = int(os.environ.get('SOURCES_DAYS', '28'))
REFUNDS_TOPIC_ID = os.environ.get('REFUNDS_TOPIC_ID', '17')
REFUND_OK = 'refund_ok'
REPORT_HOUR = int(os.environ.get('REPORT_HOUR', '8'))

META_TOKEN = os.environ.get('META_TOKEN')
META_AD_ACCOUNT = os.environ.get('META_AD_ACCOUNT', 'act_401532813728918')
META_API_VERSION = os.environ.get('META_API_VERSION', 'v23.0')
GRAPH = f"https://graph.facebook.com/{META_API_VERSION}"

# Lead forms on Facebook report under one of these; first one found wins,
# so a lead is never counted twice.
LEAD_ACTIONS = ('onsite_conversion.lead_grouped', 'leadgen_grouped', 'lead')
CHAT_ACTIONS = ('onsite_conversion.messaging_conversation_started_7d',)


# ---------------------------------------------------------------- Meta

class MetaError(Exception):
    pass


def meta_get(path: str, params: dict) -> dict:
    if not META_TOKEN:
        raise MetaError("META_TOKEN not set in Railway variables")
    # Token goes in the header, never in the URL, so it never lands in logs.
    r = requests.get(f"{GRAPH}/{path}", params=params, timeout=60,
                     headers={'Authorization': f'Bearer {META_TOKEN}'})
    data = r.json() if r.content else {}
    if r.status_code != 200 or 'error' in data:
        err = data.get('error', {})
        raise MetaError(f"{r.status_code} {err.get('type', '')}: "
                        f"{err.get('message', r.text[:200])}")
    return data


def action_count(row: dict, names) -> int:
    acts = {a.get('action_type'): a.get('value')
            for a in row.get('actions') or []}
    for n in names:
        if n in acts:
            return int(float(acts[n]))
    return 0


def campaign_rows(since: datetime.date, until: datetime.date) -> list:
    params = {
        'level': 'campaign',
        'fields': 'campaign_name,spend,actions',
        'time_range': f'{{"since":"{since}","until":"{until}"}}',
        'limit': 500,
    }
    rows, path = [], f"{META_AD_ACCOUNT}/insights"
    while True:
        data = meta_get(path, params)
        rows.extend(data.get('data', []))
        nxt = data.get('paging', {}).get('cursors', {}).get('after')
        if not data.get('paging', {}).get('next') or not nxt:
            return rows
        params = dict(params, after=nxt)


def summarise(rows: list) -> dict:
    camps = []
    for r in rows:
        spend = float(r.get('spend') or 0)
        if spend <= 0:
            continue
        camps.append({'name': r.get('campaign_name', '?'), 'spend': spend,
                      'leads': action_count(r, LEAD_ACTIONS),
                      'chats': action_count(r, CHAT_ACTIONS)})
    camps.sort(key=lambda c: -c['spend'])
    return {'camps': camps,
            'spend': sum(c['spend'] for c in camps),
            'leads': sum(c['leads'] for c in camps),
            'chats': sum(c['chats'] for c in camps)}


def money(x: float) -> str:
    return f"${x:,.2f}"


def per_lead(spend: float, leads: int) -> str:
    return money(spend / leads) if leads else "—"


def build_meta_report(today: datetime.date = None, fetch=campaign_rows) -> str:
    today = today or datetime.datetime.now(LOCAL_TZ).date()
    day = today - datetime.timedelta(days=1)
    week_start = today - datetime.timedelta(days=7)
    d = summarise(fetch(day, day))
    w = summarise(fetch(week_start, day))

    lines = [f"📊 <b>Реклама Meta — {day:%d.%m}</b>",
             f"Потрачено: <b>{money(d['spend'])}</b>",
             f"Лиды: <b>{d['leads']}</b>, цена лида {per_lead(d['spend'], d['leads'])}"]
    if d['chats']:
        lines.append(f"Переписки: {d['chats']}")
    if d['camps']:
        lines.append("")
        lines.append("<b>По кампаниям:</b>")
        for c in d['camps']:
            extra = f", переписок {c['chats']}" if c['chats'] else ""
            lines.append(f"• {html.escape(c['name'])} — {money(c['spend'])}, "
                         f"лидов {c['leads']}, {per_lead(c['spend'], c['leads'])}"
                         f"{extra}")
    else:
        lines.append("Расхода не было.")
    lines.append("")
    lines.append(f"<b>7 дней ({week_start:%d.%m}–{day:%d.%m}):</b> "
                 f"{money(w['spend'])}, лидов {w['leads']}, "
                 f"цена лида {per_lead(w['spend'], w['leads'])}")
    lines.append(f"<i>Источник: Meta Ads, аккаунт {META_AD_ACCOUNT}</i>")
    return "\n".join(lines)


# ---------------------------------------------------------------- Telegram

async def post_marketing(bot, text: str):
    await bot.send_message(chat_id=REPORTS_CHAT_ID,
                           message_thread_id=MARKETING_TOPIC_ID,
                           text=text, parse_mode='HTML',
                           disable_web_page_preview=True)


async def post_sales(bot, text: str):
    if not SALES_TOPIC_ID:
        raise RuntimeError("SALES_TOPIC_ID not set in Railway variables")
    await bot.send_message(chat_id=REPORTS_CHAT_ID,
                           message_thread_id=int(SALES_TOPIC_ID),
                           text=text, parse_mode='HTML',
                           disable_web_page_preview=True)


async def send_sources_report(bot, days: int = None):
    try:
        text = sources.build_sources_report(meta_get, days or SOURCES_DAYS)
    except Exception as exc:
        log.error("Sources report failed: %s", exc, exc_info=True)
        text = f"❌ Отчёт по источникам не собран: {html.escape(str(exc)[:300])}"
    await post_sales(bot, text)
    log.info("Sources report posted")


async def weekly_sources_job(context: ContextTypes.DEFAULT_TYPE):
    await send_sources_report(context.bot)


async def cmd_sources(update: Update, context: ContextTypes.DEFAULT_TYPE):
    days = None
    if context.args and context.args[0].isdigit():
        days = max(7, min(90, int(context.args[0])))
    try:
        await send_sources_report(context.bot, days)
        if update.effective_chat.id != REPORTS_CHAT_ID:
            await update.message.reply_text("Отчёт отправлен в KORS Reports → Продажи.")
    except Exception as exc:
        await update.message.reply_text(f"❌ {exc}")


# ---------------------------------------------------------------- refunds

async def send_refunds(bot, days: int = 1) -> int:
    """One message per change to a Shopify order (refund, return, exchange,
    edit, cancellation) of the last `days` full days."""
    if not REFUNDS_TOPIC_ID:
        raise RuntimeError("REFUNDS_TOPIC_ID not set")
    today = datetime.datetime.now(LOCAL_TZ).date()
    items = await asyncio.to_thread(refunds.shopify_changes,
                                    today - datetime.timedelta(days=days),
                                    today - datetime.timedelta(days=1))
    button = InlineKeyboardMarkup([[InlineKeyboardButton("✅ Проверено",
                                                         callback_data=REFUND_OK)]])
    sent = 0
    for i, rf in enumerate(items):
        if i:
            # Telegram allows about twenty messages a minute into one group
            await asyncio.sleep(3.2 if len(items) > 15 else 1)
        for attempt in range(3):
            try:
                await bot.send_message(chat_id=REPORTS_CHAT_ID,
                                       message_thread_id=int(REFUNDS_TOPIC_ID),
                                       text=refunds.change_text(rf), parse_mode='HTML',
                                       reply_markup=button, disable_web_page_preview=True,
                                       read_timeout=30, write_timeout=30)
                sent += 1
                break
            except RetryAfter as exc:
                await asyncio.sleep(float(exc.retry_after) + 1)
    log.info("Order changes posted: %s of %s", sent, len(items))
    if sent < len(items):
        raise RuntimeError(f"отправлено {sent} из {len(items)}")
    return sent


async def daily_refunds_job(context: ContextTypes.DEFAULT_TYPE):
    if not REFUNDS_TOPIC_ID:
        log.warning("Refunds skipped: REFUNDS_TOPIC_ID not set")
        return
    try:
        await send_refunds(context.bot)
    except Exception as exc:
        log.error("Refunds failed: %s", exc, exc_info=True)
        await context.bot.send_message(
            chat_id=REPORTS_CHAT_ID, message_thread_id=int(REFUNDS_TOPIC_ID),
            text=f"❌ Изменения заказов за вчера не собраны: {html.escape(str(exc)[:300])}")


async def cmd_refunds(update: Update, context: ContextTypes.DEFAULT_TYPE):
    days = 1
    if context.args and context.args[0].isdigit():
        days = max(1, min(14, int(context.args[0])))
    try:
        n = await send_refunds(context.bot, days)
        await update.message.reply_text(
            f"Изменений заказов за {days} дн.: {n}" + (" — отправлены в «Возвраты»." if n else "."))
    except Exception as exc:
        await update.message.reply_text(f"❌ {exc}")


async def on_refund_ok(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Button "Проверено": remove the reminder; if Telegram refuses, mark it."""
    q = update.callback_query
    await q.answer("Отмечено")
    try:
        await q.message.delete()
    except Exception as exc:
        log.warning("Refund message not deleted (%s), marking instead", exc)
        stamp = datetime.datetime.now(LOCAL_TZ).strftime('%d.%m %H:%M')
        await q.edit_message_text(
            text=f"{q.message.text_html}\n✅ <b>Проверено {stamp}</b>",
            parse_mode='HTML', disable_web_page_preview=True)


PAYROLL_TOPIC_ID = os.environ.get('PAYROLL_TOPIC_ID', '45')
_PAYROLL_FAILS = {'n': 0}


def payroll_keyboard(text_html: str):
    people = payroll.people_in(text_html)
    if not people:
        return None
    return InlineKeyboardMarkup([[InlineKeyboardButton(
        f"✅ Оплачено: {name} {payroll.money(amount)}",
        callback_data=payroll.button_data(name))] for name, amount in people])


async def on_payroll_paid(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """A person is paid: take the line out of the message; nobody left -> delete it."""
    q = update.callback_query
    text, gone = payroll.remove_paid(q.message.text_html, q.data)
    if gone is None:
        await q.answer("Уже отмечено")
        return
    when = datetime.datetime.now(LOCAL_TZ).strftime('%Y-%m-%d %H:%M')
    who = (q.from_user.full_name if q.from_user else '?')
    try:
        await asyncio.to_thread(payroll.log_paid, gone[0], gone[1], when, who)
    except Exception as exc:
        log.error("Payroll paid log failed: %s", exc)
    await q.answer(f"Оплачено: {gone[0]} {payroll.money(gone[1])}")
    if text is None:
        try:
            await q.message.delete()
            return
        except Exception:
            text = f"✅ <b>Зарплата оплачена полностью</b> ({when})"
    await q.edit_message_text(text=text, parse_mode='HTML',
                              disable_web_page_preview=True,
                              reply_markup=payroll_keyboard(text))


async def payroll_topic(bot) -> int:
    if PAYROLL_TOPIC_ID:
        return int(PAYROLL_TOPIC_ID)
    tid = await asyncio.to_thread(payroll.topic_id_saved)
    if tid:
        return tid
    topic = await bot.create_forum_topic(chat_id=REPORTS_CHAT_ID, name='Зарплата')
    await asyncio.to_thread(payroll.save_topic_id, topic.message_thread_id)
    return topic.message_thread_id


async def payroll_job(context: ContextTypes.DEFAULT_TYPE):
    """Every 15 min: new pay stub email -> PDFs to Dropbox -> one message to 'Зарплата'."""
    bot = context.bot
    try:
        status, to_post = await asyncio.to_thread(payroll.collect)
        for msg_id, folder, text in to_post:
            tid = await payroll_topic(bot)
            sent = await bot.send_message(chat_id=REPORTS_CHAT_ID, message_thread_id=tid,
                                          text=text, parse_mode='HTML',
                                          disable_web_page_preview=True,
                                          reply_markup=payroll_keyboard(text))
            when = datetime.datetime.now(LOCAL_TZ).strftime('%Y-%m-%d %H:%M')
            await asyncio.to_thread(payroll.mark_sent, msg_id, folder, when, sent.message_id)
            status += f'\nОтправлено в тему {tid}: {folder}'
        _PAYROLL_FAILS['n'] = 0
        await asyncio.to_thread(payroll.record_status, 'OK\n' + status)
    except Exception as exc:
        log.error("Payroll failed: %s", exc, exc_info=True)
        _PAYROLL_FAILS['n'] += 1
        err = f'{type(exc).__name__}: {exc}'
        await asyncio.to_thread(payroll.record_status, 'ОШИБКА\n' + err)
        if _PAYROLL_FAILS['n'] == 4:   # an hour of failures: say it once
            try:
                tid = await payroll_topic(bot)
                await bot.send_message(
                    chat_id=REPORTS_CHAT_ID, message_thread_id=tid,
                    text=f"⛔ Зарплата: уже час не могу обработать почту info@ — "
                         f"листки Алёны не увижу, пока не починят.\n{html.escape(err[:400])}")
            except Exception as exc2:
                log.error("Payroll alert failed: %s", exc2)


STATEMENTS_ENABLED = os.environ.get('STATEMENTS_ENABLED', '1') == '1'
_STATEMENTS_FAILS = {'n': 0}
OVERDUE_ENABLED = os.environ.get('OVERDUE_ENABLED', '1') == '1'


def statement_keyboard():
    return InlineKeyboardMarkup([[InlineKeyboardButton(
        "✅ Оплачено", callback_data=statements.PAID_PREFIX + 'x')]])


async def on_statement_paid(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Statement paid: log it and remove the message."""
    q = update.callback_query
    when = datetime.datetime.now(LOCAL_TZ).strftime('%Y-%m-%d %H:%M')
    who = (q.from_user.full_name if q.from_user else '?')
    first = (q.message.text or '').split('\n')
    summary = ' '.join(first[:2])[:120]
    try:
        await asyncio.to_thread(statements.log_paid, summary, when, who)
    except Exception as exc:
        log.error("Statement paid log failed: %s", exc)
    await q.answer("Отмечено: оплачено")
    try:
        await q.message.delete()
    except Exception:
        await q.edit_message_text(text=f"{q.message.text_html}\n✅ <b>Оплачено {when}</b>",
                                  parse_mode='HTML', disable_web_page_preview=True)


def overdue_keyboard():
    return InlineKeyboardMarkup([[InlineKeyboardButton(
        "✅ Разобрано", callback_data=statements.DONE_PREFIX + 'x')]])


async def on_overdue_done(update: Update, context: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    await q.answer("Отмечено: разобрано")
    try:
        await q.message.delete()
    except Exception:
        when = datetime.datetime.now(LOCAL_TZ).strftime('%d.%m %H:%M')
        await q.edit_message_text(text=f"{q.message.text_html}\n✅ <b>Разобрано {when}</b>",
                                  parse_mode='HTML', disable_web_page_preview=True)


async def statements_topic(bot) -> int:
    tid = await asyncio.to_thread(statements.topic_id_saved)
    if tid:
        return tid
    topic = await bot.create_forum_topic(chat_id=REPORTS_CHAT_ID, name='Стейтменты',
                                         read_timeout=60, write_timeout=60)
    await asyncio.to_thread(statements.save_topic_id, topic.message_thread_id)
    return topic.message_thread_id


async def statements_job(context: ContextTypes.DEFAULT_TYPE):
    """Every 15 min: supplier statement in accounting@ -> PDF to Dropbox -> one line to 'Стейтменты'."""
    if not STATEMENTS_ENABLED or not statements.DATABASE_URL:
        return
    bot = context.bot
    try:
        status, to_post = await asyncio.to_thread(statements.collect)
        for msg_id, text, summary in to_post:
            tid = await statements_topic(bot)
            sent = await bot.send_message(chat_id=REPORTS_CHAT_ID, message_thread_id=tid,
                                          text=text, parse_mode='HTML',
                                          disable_web_page_preview=True,
                                          reply_markup=statement_keyboard(),
                                          read_timeout=60, write_timeout=60,
                                          connect_timeout=30, pool_timeout=30)
            await asyncio.to_thread(statements.mark_seen, msg_id, sent.message_id, summary)
        due = await asyncio.to_thread(statements.overdue_collect) if OVERDUE_ENABLED else []
        for key, text, summary in due:
            tid = await statements_topic(bot)
            sent = await bot.send_message(chat_id=REPORTS_CHAT_ID, message_thread_id=tid,
                                          text=text, parse_mode='HTML',
                                          disable_web_page_preview=True,
                                          reply_markup=overdue_keyboard(),
                                          read_timeout=60, write_timeout=60,
                                          connect_timeout=30, pool_timeout=30)
            await asyncio.to_thread(statements.mark_seen, key, sent.message_id, summary)
            status += f'\nДолг: {summary}'
        _STATEMENTS_FAILS['n'] = 0
        await asyncio.to_thread(statements.record_status, 'OK\n' + status)
    except Exception as exc:
        log.error("Statements failed: %s", exc, exc_info=True)
        _STATEMENTS_FAILS['n'] += 1
        err = f'{type(exc).__name__}: {exc}'
        await asyncio.to_thread(statements.record_status, 'ОШИБКА\n' + err)
        if _STATEMENTS_FAILS['n'] == 4:   # an hour of failures: say it once
            await alert_admin(bot, f"⛔ Стейтменты: уже час не могу обработать почту "
                                   f"accounting@ — {err[:400]}")


MANUAL_BILLS_ENABLED = os.environ.get('MANUAL_BILLS_ENABLED', '1') == '1'


async def manual_bills_job(context: ContextTypes.DEFAULT_TYPE):
    """Daily: bills without autopay (Shaw, Telus Hunter Court, Wiltech) -> reminder in 'Стейтменты'."""
    if not MANUAL_BILLS_ENABLED or not statements.DATABASE_URL:
        return
    bot = context.bot
    try:
        today = datetime.datetime.now(LOCAL_TZ).date()
        seen = await asyncio.to_thread(statements.seen_ids)
        for key, text, summary in manual_bills.due_now(today, seen):
            tid = await statements_topic(bot)
            sent = await bot.send_message(chat_id=REPORTS_CHAT_ID, message_thread_id=tid,
                                          text=text, parse_mode='HTML',
                                          disable_web_page_preview=True,
                                          reply_markup=statement_keyboard(),
                                          read_timeout=60, write_timeout=60,
                                          connect_timeout=30, pool_timeout=30)
            await asyncio.to_thread(statements.mark_seen, key, sent.message_id, summary)
    except Exception as exc:
        log.error("Manual bills failed: %s", exc, exc_info=True)
        await alert_admin(bot, f"⛔ Напоминания об оплате вручную не отправлены: {str(exc)[:300]}")


EXPENSE_ALERTS_ENABLED = os.environ.get('EXPENSE_ALERTS_ENABLED', '1') == '1'


async def expense_alerts_job(context: ContextTypes.DEFAULT_TYPE):
    """Every 30 min: files of the expense-table robot (bills that did not arrive) -> 'Стейтменты'."""
    if not EXPENSE_ALERTS_ENABLED or not statements.DATABASE_URL:
        return
    bot = context.bot
    try:
        seen = await asyncio.to_thread(statements.seen_ids)
        items = await asyncio.to_thread(expense_alerts.collect, seen)
        for keys, text, summary in items:
            tid = await statements_topic(bot)
            sent = await bot.send_message(chat_id=REPORTS_CHAT_ID, message_thread_id=tid,
                                          text=text, parse_mode='HTML',
                                          disable_web_page_preview=True,
                                          read_timeout=60, write_timeout=60,
                                          connect_timeout=30, pool_timeout=30)
            for key in keys:
                await asyncio.to_thread(statements.mark_seen, key, sent.message_id, summary)
    except Exception as exc:
        log.error("Expense alerts failed: %s", exc, exc_info=True)
        await alert_admin(bot, f"⛔ Счета не пришли — не смог отправить: {str(exc)[:300]}")


async def alert_admin(bot, text: str):
    if ADMIN_CHAT_ID:
        try:
            await bot.send_message(chat_id=ADMIN_CHAT_ID, text=text)
        except Exception as exc:
            log.error("Admin alert failed: %s", exc)


ETRANSFER_POLL_SECONDS = int(os.environ.get('ETRANSFER_POLL_SECONDS', '30'))
_etransfer_last_alert = [0.0]


async def etransfer_job(context: ContextTypes.DEFAULT_TYPE):
    """Incoming Interac e-Transfer on info@ -> task in Asana KORS General."""
    if not etransfer.DATABASE_URL or not etransfer.ASANA_TOKEN:
        return
    try:
        await asyncio.to_thread(etransfer.run_once)
    except Exception as exc:
        log.error("e-Transfer job failed: %s", exc)
        now = datetime.datetime.now().timestamp()
        if now - _etransfer_last_alert[0] > 3600:   # не чаще раза в час
            _etransfer_last_alert[0] = now
            await alert_admin(context.bot, f"❌ e-Transfer → Asana не работает: {exc}")


async def cmd_etransfer(update: Update, context: ContextTypes.DEFAULT_TYPE):
    try:
        st = await asyncio.to_thread(etransfer.status)
        await update.message.reply_text(
            f"e-Transfer → Asana: письма с {st['since'] or '—'}, задач создано: {st['tasks']}")
    except Exception as exc:
        await update.message.reply_text(f"❌ e-Transfer: {exc}")


async def send_meta_report(bot):
    try:
        text = build_meta_report()
    except Exception as exc:
        log.error("Meta report failed: %s", exc, exc_info=True)
        await post_marketing(bot, f"❌ Отчёт Meta не собран: {html.escape(str(exc))}")
        return
    await post_marketing(bot, text)
    log.info("Meta report posted")


async def daily_job(context: ContextTypes.DEFAULT_TYPE):
    await send_meta_report(context.bot)


async def cmd_report(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await send_meta_report(context.bot)
    if update.effective_chat.id != REPORTS_CHAT_ID:
        await update.message.reply_text("Отчёт отправлен в KORS Reports → Маркетинг.")


async def cmd_id(update: Update, context: ContextTypes.DEFAULT_TYPE):
    u = update.effective_user
    await update.message.reply_text(
        f"User id: <code>{u.id if u else '?'}</code>\n"
        f"Chat id: <code>{update.effective_chat.id}</code>\n"
        f"Topic id: <code>{update.effective_message.message_thread_id}</code>",
        parse_mode='HTML')


async def cmd_health(update: Update, context: ContextTypes.DEFAULT_TYPE):
    lines = []
    try:
        acc = meta_get(META_AD_ACCOUNT, {'fields': 'name,account_status'})
        lines.append(f"✅ Meta OK — {acc.get('name')} (status {acc.get('account_status')})")
    except Exception as exc:
        lines.append(f"❌ Meta FAILED — {exc}")
    try:
        lines.append(f"✅ Protractor OK — {len(sources.protractor_locations())} точки"
                     if sources.protractor_locations() else "❌ Protractor — ключи не заданы")
        if sources.protractor_locations():
            d = datetime.date.today()
            inv = sources.protractor_invoices(d - datetime.timedelta(days=3), d)
            lines[-1] += f", инвойсов за 3 дня: {len(inv)}"
    except Exception as exc:
        lines.append(f"❌ Protractor FAILED — {exc}")
    try:
        d = datetime.date.today()
        lines.append(f"✅ Shopify OK — заказов за 3 дня: "
                     f"{len(sources.shopify_orders(d - datetime.timedelta(days=3), d))}")
    except Exception as exc:
        lines.append(f"❌ Shopify FAILED — {exc}")
    lines.append(f"Тема «Продажи»: {SALES_TOPIC_ID or '❌ SALES_TOPIC_ID не задан'}")
    lines.append(f"Тема «Возвраты»: {REFUNDS_TOPIC_ID or '❌ REFUNDS_TOPIC_ID не задан'}")
    lines.append(f"Отчёт каждый день в {REPORT_HOUR}:00 ({LOCAL_TZ.key}) "
                 f"→ чат {REPORTS_CHAT_ID}, тема {MARKETING_TOPIC_ID}")
    await update.message.reply_text("\n".join(lines))


BOT_MENU = [
    BotCommand('health', 'Проверить подключения (Meta, Protractor, Shopify)'),
    BotCommand('report', 'Отчёт по рекламе Meta → тема Marketing'),
    BotCommand('sources', 'Откуда клиенты → тема Sales'),
    BotCommand('refunds', 'Изменения заказов за N дней (1–14) → тема Возвраты'),
    BotCommand('etransfer', 'Сколько задач e-Transfer создано'),
    BotCommand('id', 'Служебные номера чата'),
]


async def set_menu(app):
    """The «Menu» button in the private chat with the bot."""
    try:
        await app.bot.set_my_commands(BOT_MENU, scope=BotCommandScopeAllPrivateChats())
    except Exception as exc:
        log.error("Menu not set: %s", exc)


def main():
    app = Application.builder().token(TELEGRAM_TOKEN).post_init(set_menu).build()
    app.add_handler(CommandHandler("id", cmd_id))
    app.add_handler(CommandHandler("health", cmd_health))
    app.add_handler(CommandHandler("report", cmd_report))
    app.add_handler(CommandHandler("sources", cmd_sources))
    app.add_handler(CommandHandler("refunds", cmd_refunds))
    app.add_handler(CommandHandler("etransfer", cmd_etransfer))
    app.add_handler(CallbackQueryHandler(on_refund_ok, pattern=f'^{REFUND_OK}$'))
    app.add_handler(CallbackQueryHandler(on_payroll_paid, pattern=f'^{payroll.PAID_PREFIX}'))
    app.add_handler(CallbackQueryHandler(on_statement_paid, pattern=f'^{statements.PAID_PREFIX}'))
    app.add_handler(CallbackQueryHandler(on_overdue_done, pattern=f'^{statements.DONE_PREFIX}'))
    app.job_queue.run_daily(daily_job,
                            time=datetime.time(REPORT_HOUR, 0, tzinfo=LOCAL_TZ),
                            name='meta_daily')
    app.job_queue.run_daily(weekly_sources_job,
                            time=datetime.time(REPORT_HOUR, 5, tzinfo=LOCAL_TZ),
                            days=(1,), name='sources_weekly')
    app.job_queue.run_daily(daily_refunds_job,
                            time=datetime.time(REPORT_HOUR, 15, tzinfo=LOCAL_TZ),
                            name='refunds_daily')
    app.job_queue.run_repeating(payroll_job, interval=900, first=60,
                                name='payroll_poll')
    app.job_queue.run_repeating(statements_job, interval=900, first=120,
                                name='statements_poll')
    app.job_queue.run_daily(manual_bills_job,
                            time=datetime.time(REPORT_HOUR, 20, tzinfo=LOCAL_TZ),
                            name='manual_bills_daily')
    app.job_queue.run_repeating(expense_alerts_job, interval=1800, first=180,
                                name='expense_alerts')
    app.job_queue.run_repeating(etransfer_job, interval=ETRANSFER_POLL_SECONDS,
                                first=20, name='etransfer')
    log.info("Reports bot up. Meta token %s | daily at %s:00 %s | chat %s topic %s",
             "SET" if META_TOKEN else "MISSING", REPORT_HOUR, LOCAL_TZ.key,
             REPORTS_CHAT_ID, MARKETING_TOPIC_ID)
    app.run_polling(drop_pending_updates=True)


if __name__ == '__main__':
    main()
