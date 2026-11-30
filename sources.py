"""Where paying customers come from — weekly report for the Sales topic.

Idea (Sergey, 30 Nov 2026): Protractor stores a marketing source on every
customer card. Take customers with a Facebook / Marketplace source, find what
they bought (Protractor invoices + Shopify orders), and take out those who are
proven paid Meta (left a lead through a Meta lead form). What is left is
Marketplace.

Credentials come from the kors-marketing service through Railway variable
references; nothing is copied by hand.
"""
import base64
import datetime
import hashlib
import hmac
import html
import json
import logging
import os
import re

import requests

log = logging.getLogger('sources')

SHOPIFY_SHOP = os.environ.get('SHOPIFY_SHOP', 'sierra-tires.myshopify.com')
SHOPIFY_TOKEN = os.environ.get('SHOPIFY_TOKEN')
SHOPIFY_API_VERSION = os.environ.get('SHOPIFY_API_VERSION', '2026-01')

PROTRACTOR_BASE = os.environ.get(
    'PROTRACTOR_BASE', 'https://integration.protractor.com/IntegrationServices/2.0')
META_PAGE_ID = os.environ.get('META_PAGE_ID', '216945489158202')

FB_WORDS = ('facebook', 'marketplace', 'market place', 'fb', 'meta', 'instagram')


def protractor_locations() -> list:
    out = []
    for name in os.environ.get('PROTRACTOR_LOCATION_NAMES', 'KELOWNA,VERNON').split(','):
        name = name.strip().upper()
        cid = os.environ.get(f'PROTRACTOR_{name}_CONNECTION_ID', '').strip()
        key = os.environ.get(f'PROTRACTOR_{name}_API_KEY', '').strip()
        if cid and key:
            out.append({'name': name.title(), 'cid': cid, 'key': key})
    return out


# ---------------------------------------------------------------- matching keys

def phone_key(p) -> str:
    d = re.sub(r'\D', '', str(p or ''))
    return d[-10:] if len(d) >= 10 else ''


def name_key(first, last) -> str:
    f = re.sub(r'[^a-z]', '', str(first or '').lower())
    l = re.sub(r'[^a-z]', '', str(last or '').lower())
    return f"{f}|{l}" if f and l else ''


def email_key(e) -> str:
    return str(e or '').strip().lower()


def keys_of(rec: dict) -> set:
    ks = set()
    if phone_key(rec.get('phone')):
        ks.add('p:' + phone_key(rec.get('phone')))
    if email_key(rec.get('email')):
        ks.add('e:' + email_key(rec.get('email')))
    if name_key(rec.get('first'), rec.get('last')):
        ks.add('n:' + name_key(rec.get('first'), rec.get('last')))
    return ks


def is_facebook(source: str) -> bool:
    s = (source or '').lower()
    return any(re.search(rf'\b{re.escape(w)}\b', s) for w in FB_WORDS)


# ---------------------------------------------------------------- Protractor

def _pt_headers(loc):
    digest = hmac.new(loc['key'].lower().encode(), loc['cid'].lower().encode(),
                      hashlib.sha1).digest()
    return {'connectionId': loc['cid'], 'apiKey': loc['key'],
            'authentication': base64.b64encode(digest).decode(),
            'Accept': 'application/json'}


def source_text(v) -> str:
    if isinstance(v, dict):
        for k in ('Name', 'Description', 'Value', 'Code'):
            if v.get(k):
                return str(v[k])
        return ''
    return str(v or '')


def protractor_invoices(since: datetime.date, until: datetime.date) -> list:
    locs = protractor_locations()
    if not locs:
        raise RuntimeError("Protractor keys not set in Railway variables")
    out = []
    for loc in locs:
        r = requests.get(f"{PROTRACTOR_BASE}/Invoice", headers=_pt_headers(loc), timeout=120,
                         params={'startDate': f"{since}T00:00:00",
                                 'endDate': f"{until + datetime.timedelta(days=1)}T00:00:00"})
        if r.status_code != 200:
            raise RuntimeError(f"Protractor {loc['name']}: HTTP {r.status_code}")
        for n in r.json().get('ItemCollection') or []:
            if (n.get('WorkflowStage') or '') != 'Invoice':
                continue
            c = n.get('Contact') or {}
            nm = c.get('Name') or {}
            out.append({
                'loc': loc['name'],
                'source': source_text(c.get('MarketingSource')).strip(),
                'phone': c.get('Phone1') or c.get('Phone2'),
                'email': c.get('Email'),
                'first': nm.get('FirstName'), 'last': nm.get('LastName'),
                'amount': float((n.get('Summary') or {}).get('GrandTotal') or 0),
            })
    return out


# ---------------------------------------------------------------- Shopify

SHOPIFY_Q = """
query($q: String!, $after: String) {
  orders(first: 100, query: $q, sortKey: CREATED_AT, after: $after) {
    pageInfo { hasNextPage endCursor }
    nodes {
      cancelledAt
      currentTotalPriceSet { shopMoney { amount } }
      phone
      customer { firstName lastName
                 defaultPhoneNumber { phoneNumber }
                 defaultEmailAddress { emailAddress } }
    }
  }
}"""


def shopify_orders(since: datetime.date, until: datetime.date) -> list:
    if not SHOPIFY_TOKEN:
        raise RuntimeError("SHOPIFY_TOKEN not set in Railway variables")
    url = f"https://{SHOPIFY_SHOP}/admin/api/{SHOPIFY_API_VERSION}/graphql.json"
    q = f"created_at:>={since} created_at:<={until}"
    out, after = [], None
    for _ in range(100):
        r = requests.post(url, timeout=60, json={'query': SHOPIFY_Q,
                                                 'variables': {'q': q, 'after': after}},
                          headers={'X-Shopify-Access-Token': SHOPIFY_TOKEN})
        body = r.json() if r.content else {}
        if r.status_code != 200 or body.get('errors'):
            raise RuntimeError(f"Shopify: HTTP {r.status_code} {str(body.get('errors'))[:200]}")
        conn = body['data']['orders']
        for n in conn['nodes']:
            if n.get('cancelledAt'):
                continue
            c = n.get('customer') or {}
            out.append({
                'phone': n.get('phone') or (c.get('defaultPhoneNumber') or {}).get('phoneNumber'),
                'email': (c.get('defaultEmailAddress') or {}).get('emailAddress'),
                'first': c.get('firstName'), 'last': c.get('lastName'),
                'amount': float(((n.get('currentTotalPriceSet') or {}).get('shopMoney') or {})
                                .get('amount') or 0),
            })
        if not conn['pageInfo']['hasNextPage']:
            break
        after = conn['pageInfo']['endCursor']
    return out


# ---------------------------------------------------------------- Meta lead forms

def meta_leads(meta_get, since: datetime.date) -> list:
    """People who left a lead through a paid Meta lead form since `since`."""
    page = meta_get(META_PAGE_ID, {'fields': 'access_token'})
    ptoken = page.get('access_token')
    if not ptoken:
        raise RuntimeError("Meta did not return a page token")
    graph = os.environ.get('META_GRAPH', 'https://graph.facebook.com/' +
                           os.environ.get('META_API_VERSION', 'v23.0'))

    def pget(path, params):
        r = requests.get(f"{graph}/{path}", params=params, timeout=60,
                         headers={'Authorization': f'Bearer {ptoken}'})
        d = r.json() if r.content else {}
        if r.status_code != 200 or 'error' in d:
            raise RuntimeError(f"Meta leads: {r.status_code} "
                               f"{(d.get('error') or {}).get('message', '')[:150]}")
        return d

    ts = int(datetime.datetime.combine(since, datetime.time()).timestamp())
    out = []
    forms = pget(f"{META_PAGE_ID}/leadgen_forms", {'fields': 'id', 'limit': 200}).get('data', [])
    for f in forms:
        params = {'fields': 'field_data', 'limit': 500,
                  'filtering': json.dumps([{'field': 'time_created',
                                            'operator': 'GREATER_THAN', 'value': ts}])}
        path = f"{f['id']}/leads"
        for _ in range(50):
            d = pget(path, params)
            for lead in d.get('data', []):
                fd = {x.get('name', '').lower(): (x.get('values') or [''])[0]
                      for x in lead.get('field_data') or []}
                full = fd.get('full_name', '').split()
                out.append({
                    'phone': fd.get('phone_number') or fd.get('phone'),
                    'email': fd.get('email'),
                    'first': fd.get('first_name') or (full[0] if full else ''),
                    'last': fd.get('last_name') or (full[-1] if len(full) > 1 else ''),
                })
            nxt = (d.get('paging') or {}).get('cursors', {}).get('after')
            if not (d.get('paging') or {}).get('next') or not nxt:
                break
            params = dict(params, after=nxt)
    return out


# ---------------------------------------------------------------- report

def money(x):
    return f"${x:,.0f}"


def build_sources_report(meta_get, days: int = 28, today: datetime.date = None,
                         fetch_pt=protractor_invoices, fetch_shop=shopify_orders,
                         fetch_leads=None) -> str:
    today = today or datetime.date.today()
    until = today - datetime.timedelta(days=1)
    since = today - datetime.timedelta(days=days)
    invoices = fetch_pt(since, until)
    orders = fetch_shop(since, until)
    lead_note = ''
    try:
        leads = (fetch_leads or (lambda s: meta_leads(meta_get, s)))(
            since - datetime.timedelta(days=60))
    except Exception as exc:
        leads, lead_note = None, f"⚠️ Лиды Meta не получены ({html.escape(str(exc)[:120])}) — платных не отнял."

    # one client = one set of keys; group invoices into clients
    clients = []
    index = {}
    for inv in invoices:
        ks = keys_of(inv)
        found = next((index[k] for k in ks if k in index), None)
        if found is None:
            found = {'keys': set(), 'source': '', 'pt': 0.0, 'shop': 0.0, 'n': 0}
            clients.append(found)
        found['keys'] |= ks
        for k in ks:
            index[k] = found
        found['pt'] += inv['amount']
        found['n'] += 1
        if inv['source'] and not found['source']:
            found['source'] = inv['source']

    for o in orders:
        for k in keys_of(o):
            if k in index:
                index[k]['shop'] += o['amount']
                break

    lead_keys = set()
    for l in leads or []:
        lead_keys |= keys_of(l)

    by_src = {}
    for c in clients:
        src = c['source'] or '(не указан)'
        s = by_src.setdefault(src, {'n': 0, 'sum': 0.0})
        s['n'] += 1
        s['sum'] += c['pt'] + c['shop']

    fb = [c for c in clients if is_facebook(c['source'])]
    fb_paid = [c for c in fb if c['keys'] & lead_keys]
    fb_mp = [c for c in fb if not (c['keys'] & lead_keys)]
    total_sum = sum(s['sum'] for s in by_src.values())
    empty = by_src.get('(не указан)', {'n': 0})['n']

    lines = [f"🧾 <b>Откуда клиенты — {since:%d.%m}–{until:%d.%m}</b>",
             f"Клиентов с инвойсом в Protractor: <b>{len(clients)}</b>, "
             f"продажи {money(total_sum)} (Protractor + Shopify)",
             f"Источник не указан: {empty} из {len(clients)}", "",
             "<b>По источникам:</b>"]
    for src, s in sorted(by_src.items(), key=lambda x: -x[1]['sum']):
        lines.append(f"• {html.escape(src)} — {s['n']} клиент., {money(s['sum'])}")
    lines += ["", "<b>Facebook / Marketplace:</b>",
              f"Всего: {len(fb)} клиент., {money(sum(c['pt'] + c['shop'] for c in fb))}"]
    if leads is not None:
        lines.append(f"Из них оставили заявку в форме Meta (платное): {len(fb_paid)}, "
                     f"{money(sum(c['pt'] + c['shop'] for c in fb_paid))}")
        lines.append(f"<b>Остаток = Marketplace: {len(fb_mp)}, "
                     f"{money(sum(c['pt'] + c['shop'] for c in fb_mp))}</b>")
    if lead_note:
        lines.append(lead_note)
    lines.append("<i>Источники: Protractor (обе точки), Shopify, формы Meta</i>")
    return "\n".join(lines)
