"""Read accepted native Paytronix state and public menu responses in its browser."""
import json
import re

import requests

from menu_browser_interactions import poll_until
from paytronix_contract import API_ORIGIN, CHOICE_FIELDS, GROUP_FIELDS, ITEM_FIELDS, PaytronixError, storefront

STATE = r"""(() => {
 const shown = e => !!(e && e.getClientRects().length && getComputedStyle(e).visibility !== 'hidden');
 const dialogs = [...document.querySelectorAll('[role="dialog"][aria-modal="true"]')].filter(shown);
 const setup = dialogs.find(e => [...e.querySelectorAll('button')].some(b => b.innerText.trim() === 'Start your order!'));
 const details = [...document.querySelectorAll('.order-type-time-details')].find(shown);
 const itemDialog = dialogs.find(e => e.getAttribute('aria-labelledby')?.startsWith('menuitem-name-'));
 const resources = performance.getEntriesByType('resource');
 const appIds = [...new Set(resources.filter(r => r.initiatorType === 'xmlhttprequest' && r.responseStatus === 200
   && r.name.startsWith('https://oxb.pxsweb.com/api/v1/apps/restaurants/'))
   .map(r => new URL(r.name).pathname.match(/\/apps\/restaurants\/([0-9a-f]{24})$/)?.[1]).filter(Boolean))];
 const req = resources.some(r =>
   r.initiatorType === 'xmlhttprequest' && r.name.startsWith('https://oxb.pxsweb.com/api/v1/restaurants/')
   && new URL(r.name).pathname.endsWith('/menu/tier') && r.responseStatus === 200);
 const cart = [...document.querySelectorAll('[aria-label]')].filter(e =>
   shown(e) && /^(shopping )?(cart|bag|basket)/i.test(e.getAttribute('aria-label')))
   .slice(0, 3).map(e => e.getAttribute('aria-label'));
 return {
   observed_at: new Date().toISOString(), url: location.origin + location.pathname,
   setup: !!setup, mode_checked: setup?.querySelector('input[value=takeout]')?.checked === true,
   asap_checked: setup?.querySelector('input[value=now]')?.checked === true,
   mode: details?.querySelector('.order-type')?.innerText?.trim() || null,
   date: details?.querySelector('.date')?.innerText?.trim() || '',
   time: details?.querySelector('.time')?.innerText?.trim() || null,
   modal_count: dialogs.length,
   detail_id: itemDialog?.getAttribute('aria-labelledby')?.slice('menuitem-name-'.length) || null,
   detail_name: itemDialog?.querySelector('.menuitem-name')?.innerText?.trim() || null,
   detail_text: itemDialog?.innerText?.slice(0, 3500) || null,
   tier_ready: req, app_ids: appIds, cart,
 };
})()"""

CARD_SELECTOR = r"""(({category, name}) => {
 const cards = [...document.querySelectorAll(`#category-block-${category} .item-card[role="button"]`)];
 const normalize = s => s.normalize('NFKC').trim().replace(/\s+/g,' ').toLowerCase();
 return cards.flatMap((card,index) => {
   const label = card.querySelector('.item-card-name')?.innerText;
   return label && normalize(label) === normalize(name) && card.getClientRects().length ? [index] : [];
 });
})(CARD)"""

# Keep session values in the browser. Only sanitized response bodies, paths
# and timestamps leave the page. An unknown nonempty advanced field is retained
# as an unsupported marker rather than copied wholesale.
READ_RESPONSE = r"""(async (config) => {
 const started = new Date().toISOString();
 try {
   const entry = performance.getEntriesByType('resource').filter(r =>
     r.initiatorType === 'xmlhttprequest' && r.responseStatus === 200
     && r.name.split('?')[0] === config.path).at(-1);
   if (!entry) return {status: 0, reason: 'native_resource_missing'};
   const response = await fetch(entry.name, {signal: AbortSignal.timeout(15000)});
   const path = response.url.split('?')[0];
   const media = response.headers.get('content-type')?.split(';')[0];
   if (!response.ok || media !== 'application/json' || path !== config.path)
     return {status: response.status, reason: 'source_http_or_content_failure'};
   const raw = await response.json();
   const pick = (obj, fields) => Object.fromEntries(fields.filter(k => obj && Object.hasOwn(obj,k)).map(k => [k,obj[k]]));
   const protect = rows => Array.isArray(rows) ? rows.map(row => {
     if (typeof row === 'string' && /^[0-9a-f]{24}$/.test(row)) return row;
     if (row && typeof row === 'object') return pick(row,['id','name','type','item_id','menuitem_id','start','end','day','o']);
     return {unsupported: true};
   }) : rows;
   function item(obj) {
     const row = pick(obj,config.itemFields);
     for (const key of ['dates','available_combos']) if (key in row) row[key] = protect(row[key]);
     if (Array.isArray(row.images)) row.images = row.images.filter(u => typeof u === 'string' && u.startsWith('https://')).map(u => u.split('?')[0].split('#')[0]);
     if (Array.isArray(row.prices)) row.prices = row.prices.map(p => pick(p,['id','name','price','is_default','o']));
     if (Object.hasOwn(obj,'option_groups')) row.option_groups = Array.isArray(obj.option_groups) ?
       obj.option_groups.map(g => ({...pick(g,config.groupFields), options: Array.isArray(g.options)
         ? g.options.map(c => ({...pick(c,config.choiceFields), nested_unverified: !!(c.option_groups?.length || c.groups?.length || c.options?.length)})) : g.options})) : obj.option_groups;
     return row;
   }
   const body = config.kind === 'catalog' ? {
     ...pick(raw,['id','name','can_order']), menu: Array.isArray(raw.menu) ? raw.menu.map(category =>
       ({...pick(category,['id','name','tz','o','o_m']),
         items: Array.isArray(category.items) ? category.items.map(item) : category.items})) : raw.menu,
   } : item(raw);
   return {path,status: response.status,started_at:started,finished_at:new Date().toISOString(),body};
 } catch (_) {return {status:0,reason:'in_browser_read_failed'};}
})(CONFIG)"""


def accepted(native, context):
    try:
        url, _, _ = storefront(native["url"])
    except (KeyError, PaytronixError):
        return False
    return (url == context["source_url"] and native["setup"] is False
            and native["mode"] == "Takeout" and not native["date"]
            and bool(re.fullmatch(r"in [1-9][0-9]* minutes?", native["time"] or ""))
            and native["tier_ready"] is True and native["modal_count"] == int(bool(native["detail_id"]))
            and (context.get("app_id") is None or not native.get("app_ids") or
                 native["app_ids"] == [context["app_id"]]))


class PaytronixBrowser:
    def __init__(self, client, tab, context, timeout=20):
        self.client = client
        self.tab = tab
        self.context = context
        self.timeout = timeout

    def click(self, selector):
        try:
            self.client.click(self.tab, selector)
        except requests.HTTPError as error:
            if error.response is not None and error.response.status_code in (400, 409, 422, 502, 504):
                raise PaytronixError("native_action_rejected") from None
            raise

    def observe(self):
        return self.client.evaluate(self.tab, STATE, timeout=10)

    def prepare(self):
        wait = poll_until(self.observe, ready=lambda state: state["setup"] or accepted(state, self.context),
                          timeout_s=self.timeout, poll_s=.4)
        if not wait.ready:
            raise PaytronixError("native_fulfillment_not_ready")
        state = wait.value
        if state["setup"]:
            if storefront(state["url"])[0] != self.context["source_url"] or not state["mode_checked"] or not state["asap_checked"]:
                raise PaytronixError("native_pickup_asap_not_selected")
            self.click('[aria-modal="true"] button:has-text("Start your order!")')
        return self.require_accepted(wait=True)

    def require_accepted(self, *, wait=False, detail_id=None):
        def is_ready(state):
            return accepted(state, self.context) and state["detail_id"] == detail_id

        if wait:
            result = poll_until(self.observe, ready=is_ready, timeout_s=self.timeout, poll_s=.4)
            if result.ready:
                return result.value
        else:
            native = self.observe()
            if is_ready(native):
                return native
        raise PaytronixError("native_fulfillment_unverified")

    def read(self, kind, item_id=None):
        suffix = (f'/restaurants/{self.context["location_id"]}/menu/tier' if kind == "catalog"
                  else f"/menuitems/{item_id}")
        cfg = {"kind": kind, "path": API_ORIGIN + "/api/v1" + suffix,
               "itemFields": [name for name in ITEM_FIELDS if name not in ("sold_out_alternates", "tags")],
               "groupFields": GROUP_FIELDS, "choiceFields": [f for f in CHOICE_FIELDS if f != "tags"]}
        return self.client.evaluate(self.tab, READ_RESPONSE.replace("CONFIG", json.dumps(cfg)), timeout=20)

    def open_detail(self, item, catalog):
        category = item["category_ids"][0]
        category_block = f"#category-block-{category}"
        candidate = f'{category_block} .item-card[role="button"]'
        expression = CARD_SELECTOR.replace("CARD", json.dumps({"category": category, "name": item["name"]}))

        def read():
            return self.client.evaluate(self.tab, expression, timeout=10)

        indices = read()
        if not indices:
            label = next(c["name"] for c in catalog["categories"] if c["id"] == category)
            self.click(f"role=button[name={json.dumps(label)}s]")
            indices = poll_until(read, timeout_s=self.timeout, poll_s=.4).value
        if len(indices) == 1:
            self.click(f"{candidate} >> nth={indices[0]}")
            return self.require_accepted(wait=True, detail_id=item["id"])
        if len(indices) > 1:
            raise PaytronixError("native_item_card_ambiguous")
        raise PaytronixError("native_item_card_not_found")

    def close_detail(self):
        self.click('[aria-modal="true"] button[aria-label="Close sidebar"]')
        return self.require_accepted(wait=True)
