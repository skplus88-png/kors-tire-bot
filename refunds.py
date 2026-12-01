"""Shopify refunds -> Telegram topic "Возвраты" (Sergey, 1 Dec 2026).

One message per refund with a button "Проверено". The message stays in the
topic as a reminder until Sergey presses the button; then it is removed.
Posted every morning for the refunds of the day before; nothing is stored,
the day itself is the key.
"""
import datetime
import html
import os
import time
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


# ------------------------------------------------------------------ all changes
# Sergey, 1 Dec 2026: every change to an existing order that moves tires or
# money -- refund, return (incl. exchange), order edit, cancellation.  A new
# sale and its fulfilment are not changes.  Source: Order.agreements (one
# agreement per change, with happenedAt) plus Order.cancelledAt.

SCAN_Q = """
query($q: String!, $since: String!, $after: String) {
  orders(first: 50, query: $q, sortKey: UPDATED_AT, after: $after) {
    pageInfo { hasNextPage endCursor }
    nodes {
      id createdAt cancelledAt
      refunds(first: 20) { createdAt }
      transactions(first: 20) { kind status processedAt }
      agreements(first: 10, query: $since) { nodes { reason happenedAt } }
    }
  }
}"""

DETAIL_Q = """
query($id: ID!, $since: String!) {
  order(id: $id) {
    name createdAt cancelledAt cancelReason
    customer { displayName }
    refunds(first: 50) {
      legacyResourceId createdAt note
      totalRefundedSet { shopMoney { amount } }
      refundLineItems(first: 50) {
        nodes { quantity restockType lineItem { name sku } }
      }
    }
    transactions(first: 30) {
      kind status processedAt gateway
      amountSet { shopMoney { amount } }
    }
    agreements(first: 25, query: $since) {
      nodes {
        __typename reason happenedAt
        ... on ReturnAgreement { return { name status } }
        sales(first: 50) {
          nodes {
            actionType lineType quantity
            totalAmount { shopMoney { amount } }
            ... on ProductSale { lineItem { name sku } }
          }
        }
      }
    }
  }
}"""

CANCEL_RU = {
    'CUSTOMER': 'клиент передумал', 'DECLINED': 'платёж отклонён',
    'FRAUD': 'мошенничество', 'INVENTORY': 'нет товара',
    'STAFF': 'ошибка сотрудника', 'OTHER': 'другое',
}
RETURN_STATUS_RU = {
    'OPEN': 'открыт', 'CLOSED': 'закрыт', 'REQUESTED': 'запрошен',
    'CANCELED': 'отменён', 'DECLINED': 'отклонён',
}
LINE_TYPE_RU = {
    'ADJUSTMENT': 'корректировка суммы', 'SHIPPING': 'доставка',
    'TIP': 'чаевые', 'GIFT_CARD': 'подарочная карта', 'DUTY': 'пошлина',
    'FEE': 'сбор', 'ADDITIONAL_FEE': 'сбор',
}
# refunds that come with a cancellation belong to it, not to a message of their own
CANCEL_MERGE = datetime.timedelta(minutes=60)


def _gql(query: str, variables: dict) -> dict:
    if not SHOPIFY_TOKEN:
        raise RuntimeError("SHOPIFY_TOKEN not set in Railway variables")
    url = f"https://{SHOPIFY_SHOP}/admin/api/{SHOPIFY_API_VERSION}/graphql.json"
    for attempt in range(6):
        r = requests.post(url, timeout=60, json={'query': query, 'variables': variables},
                          headers={'X-Shopify-Access-Token': SHOPIFY_TOKEN})
        body = r.json() if r.content else {}
        errs = body.get('errors') or []
        throttled = r.status_code == 429 or any(
            (e.get('extensions') or {}).get('code') == 'THROTTLED' for e in errs
            if isinstance(e, dict))
        if throttled:
            time.sleep(2 + attempt * 3)
            continue
        if r.status_code != 200 or errs:
            raise RuntimeError(f"Shopify: HTTP {r.status_code} {str(errs)[:200]}")
        return body['data']
    raise RuntimeError("Shopify: throttled")


def _in(dt_str, since, until) -> bool:
    return bool(dt_str) and since <= _parse_dt(dt_str).date() <= until


def shopify_changes(since: datetime.date, until: datetime.date) -> list:
    """Changes to orders on local dates since..until (inclusive), oldest first."""
    start = datetime.datetime.combine(since, datetime.time(), tzinfo=LOCAL_TZ).isoformat()
    q, since_q = f"updated_at:>='{start}'", f"happened_at:>='{start}'"
    ids, after = [], None
    for _ in range(100):
        conn = _gql(SCAN_Q, {'q': q, 'since': since_q, 'after': after})['orders']
        for o in conn['nodes']:
            hit = (_in(o.get('cancelledAt'), since, until)
                   or any(_in(r.get('createdAt'), since, until) for r in o.get('refunds') or [])
                   or any(_late_payment(o, t, since, until) for t in o.get('transactions') or [])
                   or any(a['reason'] != 'ORDER' and _in(a['happenedAt'], since, until)
                          for a in o['agreements']['nodes']))
            if hit and o['id'] not in ids:
                ids.append(o['id'])
        if not conn['pageInfo']['hasNextPage']:
            break
        after = conn['pageInfo']['endCursor']
    out = []
    for oid in ids:
        order = _gql(DETAIL_Q, {'id': oid, 'since': since_q})['order']
        if order:
            out.extend(pick_changes(order, since, until))
    out.sort(key=lambda x: x['when'])
    return out


def _sale(s: dict) -> dict:
    li = s.get('lineItem') or {}
    return {'action': s.get('actionType') or '', 'type': s.get('lineType') or '',
            'qty': s.get('quantity') or 0,
            'amount': float(((s.get('totalAmount') or {}).get('shopMoney') or {})
                            .get('amount') or 0),
            'name': ' '.join((li.get('name') or '').split()), 'sku': li.get('sku') or ''}


def _refund_dict(order: dict, rf: dict) -> dict:
    return pick_refunds([{'name': order.get('name'), 'customer': order.get('customer'),
                          'refunds': [rf]}],
                        datetime.date.min, datetime.date.max)[0]


SAME_EVENT = datetime.timedelta(seconds=5)


def _late_payment(order: dict, t: dict, since, until) -> bool:
    """A payment taken on an order that already existed: money moved later."""
    if t.get('kind') not in ('SALE', 'CAPTURE') or t.get('status') != 'SUCCESS':
        return False
    if not _in(t.get('processedAt'), since, until) or not order.get('createdAt'):
        return False
    # same-day extra payments (split card/cash) belong to the sale itself
    return _parse_dt(t['processedAt']).date() > _parse_dt(order['createdAt']).date()


def pick_changes(order: dict, since: datetime.date, until: datetime.date) -> list:
    """Refunds come from Order.refunds (complete: Shopify does not create an
    agreement for every refund, seen on #15523-HC 17.11).  Returns and order
    edits come from agreements; a refund made in the same second belongs to
    that return/edit.  Late payments come from transactions."""
    name = order.get('name') or '?'
    base = {'order': name,
            'customer': ((order.get('customer') or {}).get('displayName') or '').strip()}
    refunds_ = {}
    for rf in order.get('refunds') or []:
        rid = rf.get('legacyResourceId')
        if rid not in refunds_ and _in(rf.get('createdAt'), since, until):
            refunds_[rid] = _refund_dict(order, rf)
    used = set()
    out = []

    def take_refunds(when, before=SAME_EVENT, after=SAME_EVENT):
        got = []
        for rid, r in refunds_.items():
            if rid not in used and when - before <= r['when'] <= when + after:
                used.add(rid)
                got.append(r)
        return got

    cancel_at = order.get('cancelledAt')
    if cancel_at and _in(cancel_at, since, until):
        when = _parse_dt(cancel_at)
        out.append(dict(base, kind='cancel', when=when, reason=order.get('cancelReason') or '',
                        refunds=take_refunds(when, datetime.timedelta(minutes=5), CANCEL_MERGE)))
    for a in (order.get('agreements') or {}).get('nodes') or []:
        reason = a.get('reason')
        if reason in ('ORDER', 'REFUND') or not _in(a.get('happenedAt'), since, until):
            continue
        when = _parse_dt(a['happenedAt'])
        sales = [_sale(x) for x in ((a.get('sales') or {}).get('nodes') or [])]
        paid = take_refunds(when)
        if reason == 'RETURN':
            ret = a.get('return') or {}
            exch = [{'qty': abs(x['qty']), 'name': x['name'], 'sku': x['sku']}
                    for x in sales if x['action'] == 'ORDER' and x['type'] == 'PRODUCT'
                    and x['sku'] != ECO_SKU and x['name']]
            out.append(dict(base, kind='return', when=when, rname=ret.get('name') or '',
                            status=ret.get('status') or '', sales=sales, exchange=exch,
                            refunds=paid))
        else:  # ORDER_EDIT and anything new Shopify may add
            out.append(dict(base, kind='edit', when=when, reason=reason or '', sales=sales,
                            refunds=paid))
    for rid, r in refunds_.items():
        if rid not in used:
            out.append(dict(r, kind='refund'))
    for t in order.get('transactions') or []:
        if _late_payment(order, t, since, until):
            out.append(dict(base, kind='payment', when=_parse_dt(t['processedAt']),
                            amount=float(((t.get('amountSet') or {}).get('shopMoney') or {})
                                         .get('amount') or 0),
                            gateway=t.get('gateway') or '',
                            created=_parse_dt(order['createdAt'])))
    return out


def _money(x: float) -> str:
    if abs(x) < 0.005:
        return "$0.00"
    return f"{'−' if x < 0 else '+'}${abs(x):,.2f}"


def _sale_line(s: dict) -> str:
    if s['type'] != 'PRODUCT' or not s['name']:
        what = LINE_TYPE_RU.get(s['type'], s['type'].lower() or 'прочее')
        return f"• {what}: {_money(s['amount'])}"
    sku = f" ({html.escape(s['sku'])})" if s['sku'] else ''
    if s['action'] == 'UPDATE':
        return f"• цена изменена: {html.escape(s['name'])}{sku} — {_money(s['amount'])}"
    sign = '−' if s['action'] == 'RETURN' or s['qty'] < 0 else '+'
    word = 'убрано' if sign == '−' else 'добавлено'
    return (f"• {sign}{abs(s['qty'])} × {html.escape(s['name'])}{sku} — {word}, "
            f"{_money(s['amount'])}")


def _head(icon: str, title: str, it: dict) -> list:
    return [f"{icon} <b>{title} — заказ {html.escape(it['order'])}</b> ({location_of(it['order'])})",
            f"Клиент: {html.escape(it['customer'] or 'не указан')}",
            f"Когда: {it['when']:%d.%m %H:%M}"]


def change_text(it: dict) -> str:
    kind = it['kind']
    if kind == 'refund':
        return refund_text(it)
    if kind == 'cancel':
        lines = _head('❌', 'Отмена заказа', it)
        lines.append(f"Причина отмены: {CANCEL_RU.get(it['reason'], it['reason'].lower() or 'не указана')}")
        total = sum(r['amount'] for r in it['refunds'])
        if it['refunds']:
            lines.append(f"Вернули денег: <b>${total:,.2f}</b>" if total > 0
                         else "Вернули денег: <b>$0.00</b> — деньги не возвращались")
            for r in it['refunds']:
                for l in r['lines']:
                    if l['sku'] == ECO_SKU:
                        continue
                    sku = f" ({html.escape(l['sku'])})" if l['sku'] else ''
                    lines.append(f"• {l['qty']} × {html.escape(l['name'])}{sku} — "
                                 f"{RESTOCK_RU.get(l['restock'], l['restock'].lower())}")
            notes = '; '.join(r['note'] for r in it['refunds'] if r['note'])
            if notes:
                lines.append(f"Комментарий: {html.escape(notes)}")
        else:
            lines.append("Возврата денег при отмене не было")
        return "\n".join(lines)
    if kind == 'payment':
        lines = _head('💵', 'Оплата по ранее созданному заказу', it)
        lines.append(f"Заказ создан: {it['created']:%d.%m.%Y}")
        lines.append(f"Получено: <b>${it['amount']:,.2f}</b>"
                     + (f" ({html.escape(it['gateway'])})" if it['gateway'] else ''))
        return "\n".join(lines)
    goods = [s for s in it['sales'] if s['sku'] != ECO_SKU]
    total = sum(s['amount'] for s in it['sales'])
    eco = ' (с эко-сбором)' if len(goods) < len(it['sales']) else ''
    if kind == 'return':
        exchange = bool(it['exchange'])
        lines = _head('🔁' if exchange else '📦',
                      'Обмен' if exchange else 'Приём товара назад', it)
        if it['rname']:
            lines.append(f"Возврат {html.escape(it['rname'])}: "
                         f"{RETURN_STATUS_RU.get(it['status'], it['status'].lower())}")
        back = [s for s in goods if s['action'] == 'RETURN']
        for s in back:
            sku = f" ({html.escape(s['sku'])})" if s['sku'] else ''
            lines.append(f"• принято назад: {abs(s['qty'])} × {html.escape(s['name'])}{sku}, "
                         f"{_money(s['amount'])}")
        for e in it['exchange']:
            sku = f" ({html.escape(e['sku'])})" if e['sku'] else ''
            lines.append(f"• выдано взамен: {e['qty']} × {html.escape(e['name'])}{sku}")
        for s in goods:
            if s not in back and not (exchange and s['action'] == 'ORDER'):
                lines.append(_sale_line(s))
        if exchange:
            lines.append(f"Разница по сумме{eco}: <b>{_money(total)}</b>")
        else:
            lines.append(f"Сумма принятого{eco}: <b>{_money(total)}</b>")
        lines.extend(_paid_lines(it))
        return "\n".join(lines)
    lines = _head('✏️', 'Правка заказа', it)
    lines.extend(_sale_line(s) for s in goods)
    if not goods:
        lines.append("• товары не менялись")
    lines.append(f"Сумма заказа изменилась{eco}: <b>{_money(total)}</b>")
    lines.extend(_paid_lines(it))
    return "\n".join(lines)


def _paid_lines(it: dict) -> list:
    rs = it.get('refunds') or []
    paid = sum(r['amount'] for r in rs)
    out = [f"Деньги клиенту вернули: <b>${paid:,.2f}</b>" if paid > 0
           else "Деньги клиенту не возвращали"]
    notes = '; '.join(r['note'] for r in rs if r['note'])
    if notes:
        out.append(f"Комментарий: {html.escape(notes)}")
    return out
