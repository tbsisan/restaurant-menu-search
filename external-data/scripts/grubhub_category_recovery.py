"""Revisit gaps in a virtualized Grubhub pickup menu using its own category tabs."""
from collections import defaultdict
import re
from urllib.parse import parse_qs, urlsplit

from grubhub_capture_control import restaurant_identity
from grubhub_order_mode import DELIVERY_ADDRESS_PROMPT_JS, ORDER_MODE_STATE_JS, check_pickup_prompt


def _label(text):
    return " ".join((text or "").casefold().split())


TABS = r"""(() => {
  // The navigation and footer use the same DOM category ID. The API's
  // category ID can differ, even for this same store and mode.
  const more = [...document.querySelectorAll('[data-testid^="restaurant-menu-section-footer-"] button')]
    .filter(e=>e.getClientRects().length && /^view more items$/i.test(e.innerText.trim())
      && !e.closest('article, form, [role="dialog"], [disabled], [aria-disabled="true"]'))
    .map(e=>e.closest('[data-testid^="restaurant-menu-section-footer-"]').dataset.testid);
  const dialog = [...document.querySelectorAll('[role="dialog"],dialog[open]')].some(e=>e.getClientRects().length);
  return {
    url:location.href, document_start:performance.timeOrigin,
    back:[...document.querySelectorAll('button[data-testid="back-to-restaurant"]')]
      .filter(e=>e.getClientRects().length && !e.disabled).length,
    heading:document.querySelector('[data-testid="category-page-content-header"]')?.innerText,
    section_items:[...document.querySelectorAll('.categoryPage-menuItemRow article.restaurant-menu-item')]
      .map(n=>n.querySelector('button.restaurant-menu-item__button')?.getAttribute('impressionid')),
    mode:document.querySelector('input[name="orderMethod"]:checked')?.value,
    delivery_address_prompt:DELIVERY_ADDRESS_PROMPT,
    more, dialog, can_page:!dialog && !document.activeElement?.closest(
      'input,textarea,select,[contenteditable],[role="textbox"]'),
    tabs:[...document.querySelectorAll('li[role="tab"][id^="menuNavCategory"]')]
      .filter(e=>e.getClientRects().length && e.getAttribute('aria-disabled')!=='true')
      .map(e=>({id:e.id, name:e.innerText.trim()}))
  };
})()""".replace('DELIVERY_ADDRESS_PROMPT', DELIVERY_ADDRESS_PROMPT_JS)


def _expanded_section(client, tab, before, state, category_id, label, wanted, *,
                      read_position, read_items, settle, remaining, check):
    """View more can open a virtualized category page that omits mode and card wrappers."""
    origin = before.get('document_start')
    parent = urlsplit(before['url'])
    query = parse_qs(parent.query, keep_blank_values=True)
    recovered = {}
    scrolls = 0
    previous = None
    while True:
        url = urlsplit(state['url'])
        params = parse_qs(url.query, keep_blank_values=True)
        params.pop('merchantHeader', None)
        # Only the first frame has a heading once Grubhub starts recycling rows.
        if (not origin or state.get('document_start') != origin
                or url._replace(query='') != parent._replace(query='')
                or params != {**query, 'category': [category_id]}
                or state.get('back') != 1 or state.get('dialog')
                or state.get('mode') not in (None, 'PICKUP')
                or ((not scrolls or state.get('heading')) and _label(state.get('heading')) != _label(label))):
            raise ValueError("Grubhub expanded category context mismatch")
        check_pickup_prompt(state, restaurant_identity(before['url']), 'expanded category recovery')
        vp = read_position()
        mounted = set(state['section_items'])
        for card in read_items().items:
            key = card['id']
            if (key in mounted and key in wanted and not card.get('category_name')
                    and not card.get('category_id') and (card.get('name') or '').strip()
                    and (card.get('price') or '').strip()):
                recovered[key] = dict(card, category_name=label, category_id=category_id)
        if (len(recovered) == len(wanted) or scrolls >= remaining
                or vp.y + vp.height >= vp.total - 8 or vp.y == previous):
            break
        previous = vp.y
        # This view mounts overlapping rows far beyond the visible screen.
        # A page at a time leaves enough of the original scroll budget to
        # reach the last rows. Missing catalog IDs still fail verification.
        if state.get('can_page'):
            client.press(tab, 'PageDown')
        else:
            client.scroll(tab, max(1, round(vp.height * .7)))
        scrolls += 1
        settle()
        state = client.evaluate(tab, TABS)

    # No category-only cards enter the pickup observation until the branch
    # and mode have been verified again on the original menu.
    client.click(tab, 'button[data-testid="back-to-restaurant"]')
    settle()
    restored = check()
    if (restored.get('document_start') != origin or restored['url'] != before['url']
            or restored.get('back') or restored.get('dialog') or not restored.get('tabs')):
        raise ValueError("Grubhub restaurant did not return after category recovery")
    return list(recovered.values()), scrolls


def revisit(client, tab, store_id, catalog, observed, *, read_items, read_position,
            settle, budget, checkpoint):
    """Add only missing, named, priced cards seen on this branch in pickup mode."""
    present = {(_label(i['category_name']), i['id']) for i in observed}
    missing = defaultdict(set)
    for item in catalog['items']:
        key = _label(item.get('category_name'))
        if (key and item.get('available') is True and item.get('category_available') is True
                and item.get('id') and (key, item['id']) not in present):
            missing[key].add(item['id'])
    if not missing:
        return []

    def check():
        state = client.evaluate(tab, TABS)
        if restaurant_identity(state['url']) != store_id:
            raise ValueError("Grubhub restaurant identity mismatch during category recovery")
        check_pickup_prompt(state, store_id, 'category recovery')
        if not state.get("mode"):
            # Narrow layouts unmount the method radios when scrolling. Only
            # continue an initially verified pickup session on the same store.
            mode = client.evaluate(tab, ORDER_MODE_STATE_JS)
            check_pickup_prompt(mode, store_id, 'category recovery')
            if (mode.get('restaurant_id') != store_id or not mode.get('request_matches_restaurant')
                    or mode.get('last_request_mode') != 'PICKUP' or mode.get('offered')
                    or mode.get('dialog_visible') or mode.get('delivery_header') or mode.get('delivery_only')):
                raise ValueError("Grubhub pickup mode mismatch during category recovery")
        elif state['mode'].lower() != 'pickup':
            raise ValueError("Grubhub pickup mode changed during category recovery")
        return state

    reports = []
    wheels = min(12, max(0, budget))
    for name in sorted(missing, key=lambda k: -len(missing[k]))[:2]:
        candidates = [t for t in check()['tabs'] if _label(t['name']) == name]
        if len(candidates) != 1 or not re.fullmatch(r'menuNavCategory-?\d+', candidates[0]['id']):
            continue
        category_id = candidates[0]['id'].removeprefix('menuNavCategory')
        footer = 'restaurant-menu-section-footer-' + category_id
        wanted = missing[name]
        report = dict(category=name, missing_before=len(wanted), recovered=[], scrolls=0,
                      budget_at_start=max(0, budget - sum(r['scrolls'] for r in reports)))
        reports.append(report)
        client.click(tab, 'li[role="tab"]#' + candidates[0]['id'])
        settle()
        previous = None
        while True:
            vp = read_position()
            frame = read_items()
            state = check()
            here = False
            for card in frame.items:
                if _label(card.get('category_name')) != name:
                    continue
                here = True
                if (card['id'] in wanted and (card.get('name') or '').strip()
                        and (card.get('price') or '').strip()):
                    observed.append(card)
                    report['recovered'].append(card['id'])
                    wanted.remove(card['id'])
            report['remaining'] = len(wanted)
            checkpoint(reports)
            if not wanted:
                break
            if not here:
                # A tab jump may first show the previous section or a skeleton.
                # Give the destination one more render before giving up.
                if not report.get('waited_for_section') and not report['scrolls']:
                    report['waited_for_section'] = True
                    settle()
                    continue
                break
            if state.get('more', []).count(footer) == 1 and not report.get('expanded'):
                client.click(tab, f'[data-testid="{footer}"] button:has-text("View more items")')
                report['expanded'] = True
                previous = None
                settle()
                page = client.evaluate(tab, TABS)
                check_pickup_prompt(page, store_id, 'category recovery')
                if page.get('back') or 'category' in parse_qs(urlsplit(page['url']).query):
                    cards, used = _expanded_section(
                        client, tab, state, page, category_id, candidates[0]['name'], wanted,
                        read_position=read_position, read_items=read_items, settle=settle,
                        remaining=max(0, budget - sum(r['scrolls'] for r in reports)), check=check)
                    wheels = max(0, wheels - used)
                    report['scrolls'] += used
                    report['expanded_page'] = dict(category_id=category_id, recovered=len(cards),
                                                   scrolls=used, pickup_reverified=True)
                    for card in cards:
                        observed.append(card)
                        report['recovered'].append(card['id'])
                        wanted.remove(card['id'])
                    report['remaining'] = len(wanted)
                    checkpoint(reports)
                    break
                continue
            if not wheels or vp.y + vp.height >= vp.total - 8:
                break
            if vp.y == previous or report.get('page_down'):
                if not state.get('can_page') or (vp.y == previous and report.get('page_down')):
                    break
                client.press(tab, 'PageDown')
                report['page_down'] = True
            else:
                client.scroll(tab, max(1, round(vp.height * .5)))
            previous = vp.y
            wheels -= 1
            report['scrolls'] += 1
            settle()
    return reports
