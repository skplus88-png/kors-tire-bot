"""Shopify refunds -> Telegram topic "Возвраты" (Sergey, 1 Dec 2026).

One message per refund with a button "Проверено". The message stays in the
topic as a reminder until Sergey presses the button; then it is removed.
Posted every morning for the refunds of the day before; nothing is stored,
the day itself is the key.
"""
import datetime
import html
import os
import zoneinfo
from zoneinfo import ZoneInfo

import requests

zoneinfo.reset_tzpath(to=[])  # tzdata package only, see bot.py

SHOPIFY_SHOP = os.environ.get('SHOPIFY_SHOP', 'sierra-tires.myshopify.com')
SHOPIFY_TOKEN = os.environ.get('SHOPIFY_TOKEN')
SHOPIFY_API_VERSION = os.environ.get('SHOPIFY_API_VERSION', '2026-01')
LOCAL_TZ = ZoneInfo(os.environ.get('LOCAL_TZ', 'America/Vancouver'))

ECO_SKU = '6.5 ECO TSBC FEE'
RESTOCK_RU = {
    'RETURN': 'вернулось на склад',
    'CANCEL': 'отмена до отгрузки',
    'NO_RESTOCK': 'на склад не вернулось',
    'LEGACY_RESTOCK': 'вернулось на склад',
}
LOCATIONS = {'HC': 'Kelowna', 'VN': 'Vernon', 'PC': 'Penticton'}

REFUNDS_Q = """
query($q: String!, $after: String) {
  orders(first: 50, query: $q, sortKey: UPDATED_AT, after: $after) {
    pageInfo { hasNextPage endCursor }
    nodes {
      name
      customer { displayName }
      refunds(first: 50) {
        legacyResourceId createdAt note
        totalRefundedSet { shopMoney { amount } }
        refundLineItems(first: 50) {
          nodes { quantity restockType lineItem { name sku } }
        }
      }
    }
  }
}"""


def _parse_dt(s: str) -> datetime.datetime:
    return datetime.datetime.fromisoformat(s.replace('Z', '+00:00')).astimezone(LOCAL_TZ)


def shopify_refunds(since: datetime.date, until: datetime.date) -> list:
    """Refunds created on local dates since..until (inclusive), oldest first."""
    if not SHOPIFY_TOKEN:
        raise RuntimeError("SHOPIFY_TOKEN not set in Railway variables")
    url = f"https://{SHOPIFY_SHOP}/admin/api/{SHOPIFY_API_VERSION}/graphql.json"
    start = datetime.datetime.combine(since, datetime.time(), tzinfo=LOCAL_TZ)
    q = (f"updated_at:>='{start.isoformat()}' AND "
         f"(financial_status:refunded OR financial_status:partially_refunded)")
    out, after = [], None
    for _ in range(100):
        r = requests.post(url, timeout=60,
                          json={'query': REFUNDS_Q, 'variables': {'q': q, 'after': after}},
                          headers={'X-Shopify-Access-Token': SHOPIFY_TOKEN})
        body = r.json() if r.content else {}
        if r.status_code != 200 or body.get('errors'):
            raise RuntimeError(f"Shopify: HTTP {r.status_code} {str(body.get('errors'))[:200]}")
        conn = body['data']['orders']
        out.extend(pick_refunds(conn['nodes'], since, until))
        if not conn['pageInfo']['hasNextPage']:
            break
        after = conn['pageInfo']['endCursor']
    out.sort(key=lambda x: x['when'])
    return out


def pick_refunds(order_nodes: list, since: datetime.date, until: datetime.date) -> list:
    out = []
    for o in order_nodes:
        for rf in o.get('refunds') or []:
            when = _parse_dt(rf['createdAt'])
            if not (since <= when.date() <= until):
                continue
            out.append({
                'id': str(rf.get('legacyResourceId') or ''),
                'order': o.get('name') or '?',
                'customer': ((o.get('customer') or {}).get('displayName') or '').strip(),
                'when': when,
                'note': (rf.get('note') or '').strip(),
                'amount': float(((rf.get('totalRefundedSet') or {}).get('shopMoney') or {})
                                .get('amount') or 0),
                'lines': [{'qty': n.get('quantity') or 0,
                           'restock': n.get('restockType') or '',
                           'name': ' '.join(((n.get('lineItem') or {}).get('name') or '').split()),
                           'sku': (n.get('lineItem') or {}).get('sku') or ''}
                          for n in ((rf.get('refundLineItems') or {}).get('nodes') or [])],
            })
    return out


def location_of(order_name: str) -> str:
    suffix = order_name.rsplit('-', 1)[-1].upper() if '-' in order_name else ''
    return LOCATIONS.get(suffix, 'Online')


def refund_text(rf: dict) -> str:
    lines = [f"↩️ <b>Возврат — заказ {html.escape(rf['order'])}</b> ({location_of(rf['order'])})",
             f"Клиент: {html.escape(rf['customer'] or 'не указан')}"]
    if rf['amount'] > 0:
        lines.append(f"Сумма: <b>${rf['amount']:,.2f}</b>")
    else:
        lines.append("Сумма: <b>$0.00</b> — деньги не возвращались")
    lines.append(f"Когда: {rf['when']:%d.%m %H:%M}")
    goods = [l for l in rf['lines'] if l['sku'] != ECO_SKU]
    for l in goods:
        sku = f" ({html.escape(l['sku'])})" if l['sku'] else ''
        lines.append(f"• {l['qty']} × {html.escape(l['name'])}{sku} — "
                     f"{RESTOCK_RU.get(l['restock'], l['restock'].lower())}")
    if not goods:
        lines.append("• без товара — только деньги")
    lines.append(f"Причина: {html.escape(rf['note']) if rf['note'] else '<b>не указана</b>'}")
    return "\n".join(lines)
