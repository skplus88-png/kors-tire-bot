# KORS Tire Reports Bot (@KorsTireLeads_bot)

Posts automatic reports into the Telegram group **KORS Reports** (group with topics).

## Reports
- **Meta ads** — every day at 8:00 Vancouver time, topic "Marketing": yesterday's spend, leads, cost per lead by campaign, plus the last 7 days.

- **Shopify order changes** — every day at 8:15, topic "Возвраты": one message per change to an existing order made the day before (refund, return, exchange, order edit, cancellation; source `Order.agreements` + `cancelledAt`; a new sale and its fulfilment are not posted), with a button "Проверено". The message stays as a reminder until the button is pressed. Topic id 17 (`REFUNDS_TOPIC_ID`).

- **Bills that did not arrive** — every 30 min, topic "Стейтменты": the scheduled Claude robot «Таблица расходов» writes one empty file per late bill into the Dropbox app folder `EXPENSE_ALERTS`, the alert text is the file name `<date> -- <text>.md` (the app has no files.content.read scope); files of one date are posted once as one message (key `expalert:<file>` in `statements_seen`). Switch `EXPENSE_ALERTS_ENABLED` (default 1).

## Commands
- `/refunds [days]` — posts the order changes of the last N days (default 1, max 14) again
- `/id` — chat id, topic id
- `/health` — checks the Meta connection
- `/report` — sends the Meta report now

## Railway variables
- `TELEGRAM_TOKEN` — from BotFather (required)
- `META_TOKEN` — system user token of app kors-marketing (Okanagan Kors)
- `ADMIN_CHAT_ID` — optional
- Optional overrides: `REPORTS_CHAT_ID` (-1005683194620), `MARKETING_TOPIC_ID` (2), `REPORT_HOUR` (8), `META_AD_ACCOUNT` (act_401532813728918), `META_API_VERSION` (v23.0), `LOCAL_TZ` (America/Vancouver)

The old call-card → Kommo lead bot is in git history (commit f81c8a2 and earlier).
