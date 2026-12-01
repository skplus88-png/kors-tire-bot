# KORS Tire Reports Bot (@KorsTireLeads_bot)

Posts automatic reports into the Telegram group **KORS Reports** (group with topics).

## Reports
- **Meta ads** — every day at 8:00 Vancouver time, topic "Marketing": yesterday's spend, leads, cost per lead by campaign, plus the last 7 days.

- **Shopify refunds** — every day at 8:15, topic "Возвраты": one message per refund made the day before, with a button "Проверено". The message stays as a reminder until the button is pressed. Topic id 17 (`REFUNDS_TOPIC_ID`).

## Commands
- `/refunds [days]` — posts the refunds of the last N days (default 1) again
- `/id` — chat id, topic id
- `/health` — checks the Meta connection
- `/report` — sends the Meta report now

## Railway variables
- `TELEGRAM_TOKEN` — from BotFather (required)
- `META_TOKEN` — system user token of app kors-marketing (Okanagan Kors)
- `ADMIN_CHAT_ID` — optional
- Optional overrides: `REPORTS_CHAT_ID` (-1005683194620), `MARKETING_TOPIC_ID` (2), `REPORT_HOUR` (8), `META_AD_ACCOUNT` (act_401532813728918), `META_API_VERSION` (v23.0), `LOCAL_TZ` (America/Vancouver)

The old call-card → Kommo lead bot is in git history (commit f81c8a2 and earlier).
