"""Read every Toast menu in one visit, including menus not offered right now.

Toast's own menu request takes ``respectAvailability`` and ``dateTime``. With availability off it
returns all menus; with a date and time it returns the menus offered then. Checked live December 23,
2026 on La Jali Taqueria (Taylor): the page had 445 items, all menus had 464 (Brunch, Breakfast and
Taco Tuesday were not showing), and Tuesday noon had 448. The page's items were in both answers.

A menu can be in the full list yet never be offered, so each menu keeps the sampled times it was
seen at. The request only reads menus; nothing is added to a cart.
"""
from __future__ import annotations

import copy
from dataclasses import replace
from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
from typing import Any, Callable
from zoneinfo import ZoneInfo

from menu_capture_storage import atomic_json, capture_lock, read_artifact
from menu_daypart_merge import ledger_path, read_ledger
from menu_daypart_policy import DEFAULT_POLICY, WEEKDAY_NAMES, format_utc, parse_utc
import toast_options_api as api
from toast_capture_control import ToastBatchError
from toast_daypart import (load_ledger_valid_outcomes, publish_merged_toast_slice, resolve_toast_canonical_windows,
                           toast_scope, write_toast_daypart_assessment)
from toast_harvest_state import MODAL_CAPTURED, MODAL_CONFIRMED_OPTIONLESS, modal_outcome

OPERATION = ('PaginatedMenuItems', '7b0ec649f0bfb5bea51749e89bd53325a3167a14')
SLICE_ID = 'full_catalog'
METHOD = 'toast_all_menus_v1'
FEATURED = 'featured items'
MAX_PAGES = 10


class FullCatalogError(RuntimeError):
    """The all-menus answer could not be trusted; the ordinary capture stays as it was."""


def page_input(ordering_state: str | dict[str, Any] | None, restaurant_guid: str) -> dict[str, Any]:
    """The exact menu request input this page used for this restaurant."""
    state = json.JSONDecoder().raw_decode(ordering_state)[0] if isinstance(ordering_state, str) else ordering_state or {}
    for key in state.get('ROOT_QUERY', {}):
        if key.startswith('paginatedMenuItems:'):
            given = json.loads(key.split(':', 1)[1]).get('input') or {}
            if str(given.get('restaurantGuid', '')).lower() == restaurant_guid.lower() and not given.get('filters'):
                return given
    raise FullCatalogError('page_menu_request_missing')


def menu_expression(context: api.OptionsContext, given: dict[str, Any]) -> str:
    name, digest = OPERATION
    args = {'url': api.ENDPOINT, 'headers': {
        'content-type': 'application/json', 'apollographql-client-name': 'sites-web-client',
        'apollographql-client-version': api.CLIENT_VERSION, 'toast-session-id': context.session_id,
        'toast-graphql-operation': name, 'toast-persistent-query-hash': digest},
        'body': {'operationName': name, 'variables': {'input': given},
                 'extensions': {'persistedQuery': {'version': 1, 'sha256Hash': digest}}}}
    return r'''(async args => {
      const controller=new AbortController(),timer=setTimeout(()=>controller.abort(),25000);
      try {
        const response=await fetch(args.url,{method:'POST',headers:args.headers,credentials:'include',
          signal:controller.signal,body:JSON.stringify(args.body)});
        try {return {http_status:response.status,body:await response.json()};}
        catch (_) {return {http_status:response.status,error:'response_not_json'};}
      } catch (_) {return {error:'request_failed'};}
      finally {clearTimeout(timer);}
    })(%s)''' % json.dumps(args)


def preselected_charge(groups: list[dict[str, Any]] | None) -> float:
    """What the options already chosen when a dish opens add to its price."""
    return sum((o.get('price') or 0) + preselected_charge(o.get('option_groups'))
               for g in groups or [] for o in g.get('options') or [] if o.get('selected'))


def price_text(prices: list[float] | None, groups: list[dict[str, Any]] | None = None) -> str | None:
    """The price as the menu card shows it: "$14.99", or "$3.45+" when sizes differ.

    Toast's list leaves out preselected options and the page adds them. All 14 dishes with such a
    charge at Detroit Perk Coffee matched this on December 23, 2026 ($6.85 listed, $8.85 on the page).
    """
    if not prices:
        return None
    return f'${min(prices) + preselected_charge(groups):,.2f}' + ('+' if len(prices) > 1 else '')


def read_page(response: Any) -> tuple[list[dict[str, Any]], int | None]:
    """Menu cards from one answer, and how many Toast says there are. Errors are rejected, not repaired."""
    if not isinstance(response, dict) or response.get('http_status') != 200:
        raise FullCatalogError(f"menu_request_failed:{(response or {}).get('error') or (response or {}).get('http_status')}")
    body = response.get('body')
    body = body[0] if isinstance(body, list) and body else body
    if not isinstance(body, dict) or body.get('errors'):
        raise FullCatalogError('menu_request_rejected')
    page = (body.get('data') or {}).get('paginatedMenuItems')
    if not isinstance(page, dict) or not isinstance(page.get('menus'), list):
        raise FullCatalogError('menu_list_missing')
    cards = []
    for menu in page['menus']:
        for group in menu.get('groups') or []:
            for item in group.get('items') or []:
                cards.append({'item_id': item['guid'], 'section': group.get('name'), 'section_id': group['guid'],
                              'name': item.get('name'), 'description': item.get('description') or '',
                              'prices': item.get('prices') or [], 'menu': menu.get('name'),
                              'request_group': item.get('itemGroupGuid')})
    if page.get('count') is not None and page['count'] != len(cards):
        raise FullCatalogError('menu_list_miscounted')
    return cards, page.get('totalCount')


def read_answer(receipt: dict[str, Any]) -> tuple[list[dict[str, Any]], bool]:
    """All cards from one request's pages, and whether they reach the end of the list.

    Toast's total can include dishes it never sends (862 stated, 859 sent, at one large store on
    December 23, 2026), so an empty page after the last dish also proves the end.
    """
    cards, ended = [], False
    for response in receipt.get('responses') or [receipt['response']]:
        page, total = read_page(response)
        cards += page
        ended = total is None or len(cards) >= total or not page
    return cards, ended


def other_days(schedule: dict[str, Any], sampled: list[dict[str, Any]], zone: str, now: datetime) -> list[dict[str, Any]]:
    """Lunch and dinner on each weekday not sampled yet, at the first date the store offers them.

    A holiday can remove a weekday from the coming week, so every date Toast lists is considered.
    """
    seen = {(w['weekday'], w['local_start'] >= '16:00') for w in sampled}
    found = []
    for day in schedule.get('future_schedule_dates') or []:
        slots = [(at.astimezone(ZoneInfo(zone)), raw) for raw in day.get('times') or [] if (at := parse_utc(raw))]
        for hour, part in ((12, 'lunch'), (18, 'dinner')):
            near = [(abs(at.hour * 60 + at.minute - hour * 60), at, raw) for at, raw in slots
                    if at > now and abs(at.hour * 60 + at.minute - hour * 60) <= 60]
            if not near:
                continue
            _, at, raw = min(near)
            if (f'{at:%A}', part == 'dinner') in seen:
                continue
            seen.add((f'{at:%A}', part == 'dinner'))
            found.append({'window_id': f'{at:%A}_{part}'.lower(), 'slice_id': f'window:{at:%A}_{part}'.lower(),
                          'label': f'{at:%A} {part} ({at:%H:%M})', 'local_date': f'{at:%Y-%m-%d}', 'weekday': f'{at:%A}',
                          'local_start': f'{at:%H:%M}', 'timezone': zone, 'fulfillment_time_iso': raw})
    return found


def card_key(card: dict[str, Any]) -> tuple[str, str]:
    return str(card.get('section_id') or ''), str(card['item_id'])


def proven_cards(document: dict[str, Any], page_cards: list[dict[str, Any]]) -> set[tuple] | None:
    """Check a saved menu against the page and Toast's saved answers; None when any card lacks proof.

    A full read must hold every card in the all-menus answer. A price read must hold exactly the
    dishes whose listed price differs at that time.
    """
    from toast_discovery import _card_tuple
    proof = document['harvest']['full_catalog']
    if proof.get('method') != METHOD or proof.get('complete') is not True:
        return None

    def answer(name: str, want: Callable[[dict[str, Any]], bool]) -> list[dict[str, Any]] | None:
        receipt = json.loads(read_artifact(proof[name]))
        cards, ended = read_answer(receipt)
        return cards if ended and receipt['source_url'] == document['source_url'] and want(receipt['change']) else None

    source = answer('artifact', lambda change: change == {'respectAvailability': False})
    if source is None:
        return None
    required, on_page = {card_key(c) for c in source}, {_card_tuple(c) for c in page_cards}
    if 'window_artifact' in proof:
        usual = {card_key(c): c['prices'] for c in source}
        source = answer('window_artifact', lambda change: set(change) == {'dateTime'})
        if source is None:
            return None
        required, on_page = set(repriced_cards(source, usual)), set()
    listed, published = {card_key(c): c for c in source}, document['result']

    def matches(card: dict[str, Any]) -> bool:
        found = listed.get(own_key(card))
        return bool(found) and (card.get('name'), card.get('price')) == (found['name'], price_text(found['prices'], card.get('option_groups')))

    if any(_card_tuple(c) not in on_page and not matches(c) for c in published):
        return None
    keys = {own_key(c) for c in published}
    if not required <= keys or 'window_artifact' in proof and keys != required:
        return None
    return {_card_tuple(c) for c in published}


def own_key(card: dict[str, Any]) -> tuple[str, str]:
    """card_key for a saved card, whose item ID may carry a price-variant suffix."""
    return card_key({**card, 'item_id': card.get('canonical_source_item_id') or card['item_id']})


def repriced_cards(cards: list[dict[str, Any]], usual: dict[tuple[str, str], list[float]]) -> dict[tuple[str, str], list[float]]:
    """Dishes whose listed price differs from the usual one. Listed prices are only compared with listed prices."""
    return {card_key(c): c['prices'] for c in cards if c['prices'] != usual.get(card_key(c), c['prices'])}


def is_featured(card: dict[str, Any]) -> bool:
    return ' '.join(str(card.get('section') or '').split()).lower() == FEATURED


def has_options(outcome: dict[str, Any]) -> bool:
    return modal_outcome(outcome) in (MODAL_CAPTURED, MODAL_CONFIRMED_OPTIONLESS)


def dropped(error: ToastBatchError) -> bool:
    """True when the connection failed, as opposed to Toast refusing or changing its answer."""
    try:
        return json.loads(read_artifact(error.artifact))['response'].get('error') == 'request_failed'
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        return False


def saved_options(folder: Path) -> dict[str, dict[str, Any]]:
    """Options read by an earlier visit that stopped partway."""
    found = {}
    for path in folder.glob('*.json'):
        outcome = json.loads(path.read_text(encoding='utf-8'))
        if has_options(outcome) and api.reusable_capture({'item_id': path.stem, **outcome}):
            found[path.stem] = outcome
    return found


def with_groups(context: api.OptionsContext, cards: list[dict[str, Any]]) -> api.OptionsContext:
    """Let option requests find dishes whose section is not on the page."""
    groups, requests_ = dict(context.item_groups), dict(context.request_groups)
    for card in cards:
        section, item = card_key(card)
        if not any(g['group_id'] == section for g in groups.get(item, [])):
            groups[item] = [*groups.get(item, []), {'group_id': section, 'name': card['section']}]
        if card.get('request_group'):
            requests_.setdefault((section, item), {card['request_group']})
    return replace(context, item_groups=groups, request_groups=requests_)


def capture_full_catalog(*, client: Any, tab_id: str, output_path: Path, source_url: str, resolved_url: str,
                         entries: list[dict[str, Any]], harvest: dict[str, Any], ordering_state: Any,
                         ordering_schedule: dict[str, Any] | None, assessment: Any,
                         capture_options_fn: Callable[[dict[str, Any]], dict[str, Any]], pacer: Any,
                         timezone_name: str = 'America/Detroit', writer: Callable | None = None,
                         policy: Any = DEFAULT_POLICY, now: datetime | None = None) -> dict[str, Any]:
    """Add every menu to a finished ordinary capture. On any doubt, record why and leave it unchanged."""
    now = now or datetime.now(timezone.utc)
    ledger_file = ledger_path(output_path)
    scope = toast_scope(source_url)
    earlier = (read_ledger(ledger_file, scope=scope) or {}).get('probe_state') or {}
    done = parse_utc(earlier.get('last_probed_at')) if earlier.get('scheduler_probe_status') == 'full_catalog' else None
    if done and now - done < timedelta(days=policy.dayparting_recheck_days):
        return earlier
    state: dict[str, Any] = {'action': 'full_catalog', 'last_evaluated_at': format_utc(now), 'errors': []}
    receipts = Path(output_path).parent / f'{Path(output_path).stem}-raw' / 'full-catalog'

    saved: dict[str, dict[str, str]] = {}

    def ask(name: str, change: dict[str, Any]) -> list[dict[str, Any]]:
        receipt = {'schema_version': 1, 'source_url': source_url, 'change': change, 'responses': []}
        cards, ended = [], False
        while not ended and len(receipt['responses']) < MAX_PAGES:
            if pacer is not None:
                pacer.wait()
            page = {**given, **change, **({'offset': len(cards)} if cards else {})}
            receipt['responses'].append(client.evaluate(tab_id, menu_expression(context, page), timeout=60))
            saved[name] = atomic_json(receipts / f'{now:%Y%m%dT%H%M%S}-{name}.json', receipt)
            cards, ended = read_answer(receipt)
        if not ended:
            raise FullCatalogError('menu_list_partial')
        return cards

    try:
        context = api.parse_context(client.evaluate(tab_id, api.CONTEXT_JS))
        given = page_input(ordering_state, context.restaurant_guid)
        everything = ask('all', {'respectAvailability': False})
        listed = {card_key(c) for c in everything}
        live = [e for e in entries if not is_featured(e)]
        missing = [e for e in live if e.get('section_id') and card_key(e) not in listed]
        if missing:
            raise FullCatalogError(f'page_items_missing_from_full_list:{len(missing)}')

        schedule = ordering_schedule or {}
        windows = resolve_toast_canonical_windows(
            reference_now=now, timezone_name=schedule.get('timezone') or timezone_name,
            daily_schedules=schedule.get('daily_schedules'),
            future_schedule_dates=schedule.get('future_schedule_dates'), policy=policy)['runnable']
        sampled = [(w, ask(w['window_id'], {'dateTime': w['fulfillment_time_iso']})) for w in windows]
        menu_of = {card_key(c): c['menu'] for c in everything}
        on_page = {menu_of[card_key(e)] for e in live if card_key(e) in menu_of}
        # Menus for one weekday can miss every typical time; look at the other days only for those.
        unseen = {c['menu'] for c in everything} - on_page - {c['menu'] for _, cards in sampled for c in cards}
        zone = schedule.get('timezone') or timezone_name
        for window in other_days(schedule, windows, zone, now) if unseen else []:
            sampled.append((window, ask(window['window_id'], {'dateTime': window['fulfillment_time_iso']})))
            unseen -= {c['menu'] for c in sampled[-1][1]}
            if not unseen:
                break

        # A menu is timed when some sampled time, or the page itself, did not offer it.
        times: dict[str, list[str]] = {c['menu']: [] for c in everything}
        for window, cards in sampled:
            for menu in {c['menu'] for c in cards}:
                times.setdefault(menu, []).append(window['label'])
        timed = {m for m, labels in times.items() if len(labels) < len(sampled) or m not in on_page}
        never = sorted(m for m in timed if not times[m] and m not in on_page)
        unchecked = [day for day in WEEKDAY_NAMES if day not in {w['weekday'] for w, _ in sampled}] if never else []
        unseen_label = 'No sampled time' + (f" (no pickup times to check on {', '.join(unchecked)})" if unchecked else '')

        outcomes = {**saved_options(receipts / 'options'), **load_ledger_valid_outcomes(output_path, source_url=source_url),
                    **{str(e['item_id']): e for e in entries if e.get('item_id') and has_options(e)}}
        reachable = with_groups(context, everything)

        def read_options(entry: dict[str, Any], tries: int = 2) -> dict[str, Any]:
            client._toast_options_context = (tab_id, reachable)
            if pacer is not None:
                pacer.wait()
            try:
                return capture_options_fn({**entry, 'any_time': True})
            except ToastBatchError as error:
                if tries > 1 and dropped(error):
                    return read_options(entry, tries - 1)
                raise

        shown = {card_key(e) for e in live}
        extra = []
        for card in everything:
            if card_key(card) in shown:
                continue
            entry = {k: v for k, v in card.items() if k not in ('request_group', 'prices')}
            item = str(card['item_id'])
            if item not in outcomes:
                outcomes[item] = read_options(entry)
                if not has_options(outcomes[item]):
                    raise FullCatalogError(f"options_missing:{card['name']}")
                atomic_json(receipts / 'options' / f'{item}.json', outcomes[item])
            entry.update({k: copy.deepcopy(v) for k, v in outcomes[item].items() if k not in entry and k not in ('observed_slices', 'dayparts')})
            entry['price'] = price_text(card['prices'], entry.get('option_groups'))
            extra.append(entry)

        def document(cards: list[dict[str, Any]], window: str | None = None) -> dict[str, Any]:
            proof = {'method': METHOD, 'complete': True, 'artifact': saved['all'], **({'window_artifact': saved[window]} if window else {})}
            return {'schema_version': 1, 'source_url': source_url, 'final_url': resolved_url, 'complete': True,
                    'options_captured': True, 'result': cards,
                    'harvest': {**copy.deepcopy(harvest), 'state': 'complete', 'full_catalog': proof}}

        merged = []
        for entry in [*copy.deepcopy(entries), *extra]:
            menu = entry.get('menu') or menu_of.get(card_key(entry))
            entry.pop('observed_slices', None); entry.pop('dayparts', None)
            if menu:
                entry['menu'] = menu
                entry['dayparts'] = (times[menu] or [unseen_label]) if menu in timed else ['All menus']
            merged.append(entry)
        assessment = replace(assessment, tier='A', verdict='confirmed_dayparting' if timed else 'no_dayparting',
                             reasons=[*assessment.reasons, f'toast_full_catalog:{len(timed)}_timed_menus'])
        write_toast_daypart_assessment(output_path, assessment)
        common = {'source_url': source_url, 'observed_at': now, 'complete': True, 'policy': policy, 'writer': writer,
                  'daypart_assessment': assessment.to_dict()}
        publish_merged_toast_slice(output_path, slice_id=SLICE_ID, kind='full_catalog', label='All menus',
                                   document=document(merged), **common)
        # A dish listed at another price at some times keeps its usual price and gains one variant per other price.
        usual = {card_key(c): c['prices'] for c in everything}
        by_prices: dict[str, list[dict[str, Any]]] = {}
        for window, cards in sampled:
            if changed := repriced_cards(cards, usual):
                by_prices.setdefault(json.dumps(sorted(map(list, changed.items()))), []).append({'window': window, 'changed': changed})
        for same in by_prices.values():
            window, changed = same[0]['window'], same[0]['changed']
            priced = [{**{k: v for k, v in e.items() if k != 'dayparts'}, 'price': price_text(changed[card_key(e)], e.get('option_groups'))}
                      for e in merged if not is_featured(e) and card_key(e) in changed]
            publish_merged_toast_slice(output_path, slice_id=window['slice_id'], kind='window',
                                       label=', '.join(s['window']['label'] for s in same),
                                       document=document(priced, window['window_id']), primary_slice_id=SLICE_ID,
                                       scheduled_for={k: window[k] for k in ('local_date', 'local_start', 'timezone', 'fulfillment_time_iso')},
                                       **common)
        repriced = [s['window']['window_id'] for same in by_prices.values() for s in same]
        state.update(scheduler_probe_status='full_catalog', last_probed_at=format_utc(now), has_dayparting=bool(timed),
                     page_items=len({e['item_id'] for e in live}), all_items=len({e['item_id'] for e in merged}),
                     added_items=len({e['item_id'] for e in extra} - {e['item_id'] for e in live}),
                     timed_menus={m: times[m] for m in sorted(timed)}, menus_never_offered=never, weekdays_not_checked=unchecked,
                     windows_with_other_prices=repriced, probed_window_ids=[w['window_id'] for w, _ in sampled],
                     next_recheck_at=format_utc(now + timedelta(days=policy.dayparting_recheck_days)))
    except (FullCatalogError, api.OptionsCaptureError, ValueError, KeyError, TypeError) as error:
        state.update(scheduler_probe_status='full_catalog_failed', has_dayparting=bool(earlier.get('has_dayparting')),
                     errors=[{'reason': f'{type(error).__name__}: {error}'[:300]}])
    finally:
        # Later option reads must rebuild this from the page.
        client._toast_options_context = None
    with capture_lock(Path(str(ledger_file) + '.lock')):
        ledger = read_ledger(ledger_file, scope=scope)
        if ledger is not None:
            ledger['probe_state'] = state
            atomic_json(ledger_file, ledger)
    return state
