"""Traverse each declared Uber Eats desktop menu in the same verified tab."""
from __future__ import annotations

import json
from urllib.parse import parse_qs, urlsplit
from uuid import UUID

from menu_browser_interactions import InteractionError, poll_until, reload_stalled_menu, scroll_into_view
import ubereats_capture as capture


# The desktop menu title and hours share one button above the category links.
# Read only. Use the menu's own link if present, otherwise native controls.
PICKER_JS = r"""(() => {
 const [menus, wanted] = MENU_ARGS;
 const norm = s => (s || '').trim().replace(/\s+/g,' ').toLowerCase();
 const mounted = e => e.getClientRects().length && getComputedStyle(e).visibility !== 'hidden';
 const matches = (e, m) => {
   const lines = (e.innerText || '').split('\n').map(norm).filter(Boolean);
   return lines[0] === norm(m.title) ||
     (m.subtitle && norm(e.innerText) === norm(m.title + ' ' + m.subtitle));
 };
 const control = 'button#menu-switcher, #store-desktop-vertical-menu-nav :is(button,[role="button"])';
 const buttons = Array.from(document.querySelectorAll(control));
 const active = buttons.find(e => mounted(e) && !e.closest('nav') && menus.some(m => matches(e,m)));
 const current = active && menus.find(m => matches(active,m)).uuid;
 const candidate = ':is(button,[role="button"],[role="option"],[role="menuitem"],[role="menuitemradio"],[role="radio"],[role="tab"],[role="dialog"] li,[data-baseweb="popover"] li,[data-baseweb="popover"] li a)';
 const nodes = wanted ? Array.from(document.querySelectorAll(candidate)) : buttons;
 const options = wanted ? nodes.filter(e => e!==active && !e.closest('[data-testid^="store-item-"],nav') &&
   mounted(e) && matches(e,wanted)) : [active].filter(Boolean);
 const targets = options.filter(e => !options.some(c => c!==e && e.contains(c)));
 if(targets.length!==1)return {current,found:false};
 const target=targets[0], r=target.getBoundingClientRect();
 if(target.closest(':disabled,[aria-disabled="true"]'))return {current,found:false};
 const hit=document.elementFromPoint(r.x+r.width/2, r.y+r.height/2);
 return {current,found:true,selector:(wanted?candidate:control)+' >> nth='+nodes.indexOf(target),
   href:wanted && target.matches('a[href]') ? target.href : null, page:location.href,
   visible:r.top>=0 && r.bottom<=innerHeight && !!hit && target.contains(hit),
   direction:r.top<innerHeight/2?'up':'down',amount:Math.max(80,Math.min(innerHeight*.8,Math.abs(r.top-innerHeight*.3)))};
})()"""


def validate_menu_link(page, href, store_id, menu_id):
    """Only allow the observed same-store menu route, never an item or redirect."""
    current, link = urlsplit(page), urlsplit(href)
    parts = current.path.strip('/').split('/')
    prefix = '/' + '/'.join(parts[:3])
    link_q = parse_qs(link.query, keep_blank_values=True)
    allowed_q_keys = {'ps', 'diningMode', 'd', 'st', 'et'}
    query_ok = (
        link.query in ('', 'ps=1')
        or (
            bool(link_q)
            and set(link_q).issubset(allowed_q_keys)
            and all(
                link_q[k] == parse_qs(current.query, keep_blank_values=True).get(k)
                for k in ('diningMode', 'd', 'st', 'et')
                if k in link_q and k in parse_qs(current.query, keep_blank_values=True)
            )
        )
    )
    if (current.scheme != 'https' or current.netloc not in ('www.ubereats.com', 'ubereats.com')
            or parts[0] != 'store' or capture.store_id_from_url(page) != store_id
            or link.scheme != 'https' or link.netloc != current.netloc
            or str(UUID(menu_id)) != menu_id or link.path != prefix + '/' + menu_id
            or not query_ok or link.fragment):
        raise ValueError('Unexpected Uber Eats menu link')


def menu_coverage(sections, cards):
    """Equal category and item IDs in different menus require separate observations."""
    result = capture.check_coverage(sections, cards)
    menus = {s['menu_uuid'] for s in sections}
    if len(menus) > 1:
        missing = []
        unexpected = set(result['unexpected_item_ids'])
        for menu in sorted(menus):
            local = capture.check_coverage([s for s in sections if s['menu_uuid'] == menu],
                                           [c for c in cards if c.get('menu_uuid') == menu])
            missing.extend(dict(row, menu_uuid=menu) for row in local['missing_occurrences'])
            unexpected.update(local['unexpected_item_ids'])
        result['missing_occurrences'] = missing
        result['unexpected_item_ids'] = sorted(unexpected)
        result['complete'] = not missing and not unexpected
    return result


def _only_empty_footer_overlap_gaps(progress):
    """Return True when every unresolved overlap gap is a proven empty page-footer frame."""
    gaps = progress.get('overlap_gaps')
    if not isinstance(gaps, list) or not gaps:
        return False
    unresolved = [g for g in gaps if isinstance(g, dict) and g.get('status') != 'resolved']
    if not unresolved:
        return False
    traces_by_menu = {
        m.get('menu_uuid'): m.get('scroll_trace') or []
        for m in (progress.get('menus') or [])
        if isinstance(m, dict)
    }
    default_trace = progress.get('scroll_trace') or []
    for g in unresolved:
        if (g.get('reason') not in ('no_overlap_bridge', 'frontier_not_restored')
                or g.get('forward_keys') != []
                or g.get('resume_keys') != []):
            return False
        trace = traces_by_menu.get(g.get('menu_uuid'), default_trace)
        if trace:
            last_backtrack = max((b.get('frame', 0) for b in (g.get('backtracks') or []) if isinstance(b, dict)), default=g.get('frame', 0))
            after_frames = [row for row in trace if isinstance(row, dict) and (row.get('frame') or 0) > last_backtrack]
            if any((row.get('visible_item_count') or 0) > 0 for row in after_frames):
                return False
    return True


def reconcile_inventory(checks, sections, cards, progress):
    """Allow declaration-only category/menu IDs only after exact regular-card coverage in every menu."""
    cat_candidates = checks.get('declaration_only_candidates') or []
    menu_candidates = checks.get('declaration_only_menu_candidates') or []
    blocking_overlap = bool(progress.get('overlap_review_required')) and not _only_empty_footer_overlap_gaps(progress)
    if (not (cat_candidates or menu_candidates) or progress.get('stop_reason') != 'bottom_stable'
            or blocking_overlap or not menu_coverage(sections, cards)['complete']):
        return checks
    menus = {s['menu_uuid'] for s in sections}
    default = next(iter(menus)) if len(menus) == 1 else None
    expected = {(s['menu_uuid'], s['name'], i['platform_item_id']) for s in sections for i in s['items']}
    observed = {(c.get('menu_uuid', default), c.get('section_name'), c.get('item_id')) for c in cards
                if not c.get('in_featured_carousel')}
    if not expected or expected != observed:
        return checks
    warnings = []
    if cat_candidates:
        warnings.append(f"omitted_declaration_only_categories:{len(cat_candidates)}")
    if menu_candidates:
        warnings.append(f"omitted_declaration_only_menus:{len(menu_candidates)}")
    reconciled = {**checks, 'complete': True, 'errors': [], 'warnings': warnings}
    if cat_candidates:
        reconciled['declaration_only_category_ids'] = cat_candidates
    if menu_candidates:
        reconciled['declaration_only_menu_ids'] = menu_candidates
    return reconciled


def traverse_menus(client, tab, store, context, *, scroll_menu, dismiss, max_scrolls, on_progress,
                   skip_menu_uuids=None):
    """Share one wheel budget and publish one final observation across all menus."""
    skipped = set(skip_menu_uuids or ())
    menus = [
        {k: row.get(k) for k in ('uuid', 'title', 'subtitle')}
        for row in store['sections']
        if row.get('uuid') not in skipped
    ]

    def picker(wanted=None):
        js = PICKER_JS.replace('MENU_ARGS', json.dumps([menus, wanted]))
        result = client.evaluate(tab, js)
        if not isinstance(result, dict):
            raise InteractionError('Cannot inspect Uber Eats menu picker')
        return result

    def wait_for(probe, ready, message):
        result = poll_until(probe, ready=ready, timeout_s=10, poll_s=.25)
        if not result.ready:
            raise InteractionError(message)
        return result.value

    def verify_context():
        state = client.evaluate(tab, capture.MODE_STATE_JS)
        if not isinstance(state, dict) or state.get('selected') != [context['order_mode'].upper()]:
            raise InteractionError('Uber Eats store or order mode changed during menu traversal')
        try:
            store_id = capture.store_id_from_url(state.get('url') or '')
        except ValueError as exc:
            raise InteractionError('Cannot verify Uber Eats store during menu traversal') from exc
        if store_id != context['store_uuid']:
            raise InteractionError('Uber Eats store changed during menu traversal')

    navigation_scrolls = 0
    completed = []
    accumulated = []

    def remaining():
        return max_scrolls - navigation_scrolls - sum(p['scrolls'] for p in completed)

    def click_control(wanted=None):
        def probe():
            return picker(wanted)
        choice = wait_for(probe, lambda s: s.get('found'), 'Uber Eats menu control missing or ambiguous')
        if wanted and choice.get('href'):
            # Native click preparation can scroll the page, which dismisses the
            # popover and removes the anchor before pointer-down (Stardust).
            if client.route_verified is not True:
                raise InteractionError('Uber Eats menu link requires a verified route')
            try:
                validate_menu_link(choice['page'], choice['href'], context['store_uuid'], wanted['uuid'])
            except (KeyError, ValueError, TypeError, AttributeError) as exc:
                raise InteractionError('Unverified Uber Eats menu link') from exc
            client._post(f'/tabs/{tab}/navigate', {'url': choice['href']})
            dismiss(client, tab)
            return True
        def counted_probe():
            nonlocal navigation_scrolls
            state = probe()
            if state.get('found') and not state.get('visible') and remaining() > 0:
                navigation_scrolls += 1
            return state
        target = scroll_into_view(client, tab, counted_probe, max_scrolls=remaining())
        client.click(tab, target['selector'])

    def summary(parts, phase, reason):
        gaps = [dict(gap, menu_uuid=p['menu_uuid']) for p in parts for gap in p['overlap_gaps']]
        return {'phase': phase, 'stop_reason': reason, 'menus': parts,
                'navigation_scrolls': navigation_scrolls,
                'scrolls': navigation_scrolls + sum(p['scrolls'] for p in parts),
                'observed_item_count': sum(p['observed_item_count'] for p in parts),
                'overlap_gaps': gaps, 'overlap_review_required': any(p['overlap_review_required'] for p in parts)}

    def current_menu():
        return picker().get('current')

    reload_used = False

    def reload_current():
        nonlocal reload_used
        if reload_used:
            return False
        reload_used = True
        expected, mode = context['store_uuid'], context['order_mode']

        def matches(url):
            try:
                return capture.store_id_from_url(url) == expected
            except ValueError:
                return False

        def restore():
            client.wait(tab, timeout_ms=3000)
            dismiss(client, tab)
            wait_for(lambda: client.evaluate(tab, capture.MODE_STATE_JS),
                     lambda s: isinstance(s, dict) and bool(s.get('selected')),
                     'Uber Eats mode missing after scroll reload')
            verify_context()
            fresh = capture.bootstrap_context(client.evaluate(tab, capture.BOOTSTRAP_JS), expected, mode)
            if not capture.same_order_time(fresh['request_body']['time'], context['request_body']['time']):
                raise InteractionError('Uber Eats order time changed after scroll reload')
            if len(menus) > 1 and current_menu() != menu['uuid']:
                raise InteractionError('Uber Eats active menu changed after scroll reload')
            raw = capture.read_store(client, tab, context)
            refreshed = raw['response']['body']['data']
            if capture.signature(capture.inventory(store, mode)[0]) != capture.signature(
                    capture.inventory(refreshed, mode)[0]):
                raise InteractionError('Uber Eats inventory changed after scroll reload')

        return reload_stalled_menu(client, tab, matches_url=matches, restore=restore)

    if len(menus) == 1:
        return scroll_menu(client, tab, max_passes=max_scrolls, on_progress=on_progress,
                           reload_on_stall=reload_current)

    if (any(not isinstance(m['title'], str) or not m['title'].strip() or not m['uuid'] for m in menus)
            or len({m['uuid'] for m in menus}) != len(menus)
            or len({' '.join(m['title'].casefold().split()) for m in menus}) != len(menus)):
        raise RuntimeError('Ambiguous Uber Eats top-level menus')

    def tagged(items):
        return [dict(item, menu_uuid=menu['uuid']) for item in items]

    def checkpoint(items, progress):
        part = dict(progress, menu_uuid=menu['uuid'], title=menu['title'])
        phase = progress['phase']
        if phase == 'finished' and progress['stop_reason'] == 'bottom_stable':
            phase = 'menu_finished'
        on_progress(accumulated + tagged(items), summary(completed + [part], phase, progress['stop_reason']))

    scanning = False
    try:
        dismiss(client, tab)
        first = wait_for(current_menu, bool, 'Cannot identify the current Uber Eats menu')
        menus.sort(key=lambda m: m['uuid'] != first)
        for index, menu in enumerate(menus):
            if index:
                dismiss(client, tab)
                click_control()
                followed_link = click_control(menu)
                wait_for(current_menu, lambda mid: mid == menu['uuid'], 'Uber Eats menu did not switch')
                if followed_link:
                    if context.get('verification_basis') == 'closed_store_scheduled_fallback':
                        state = client.evaluate(tab, capture.MODE_STATE_JS)
                        q = parse_qs(urlsplit((state or {}).get('url') or '').query)
                        req_time = context['request_body'].get('time') or {}
                        if (q.get('d') and q['d'][-1] != str(req_time.get('date'))
                                or q.get('st') and q['st'][-1] != str(req_time.get('startTime'))
                                or q.get('et') and q['et'][-1] != str(req_time.get('endTime'))):
                            raise InteractionError('Uber Eats scheduled order time changed during menu switch')
                    else:
                        try:
                            fresh = capture.bootstrap_context(client.evaluate(tab, capture.BOOTSTRAP_JS),
                                                              context['store_uuid'], context['order_mode'])
                        except RuntimeError as exc:
                            raise InteractionError('Cannot verify linked Uber Eats menu context') from exc
                        if not capture.same_order_time(fresh['request_body']['time'], context['request_body']['time']):
                            raise InteractionError('Uber Eats order time changed during menu switch')
            verify_context()
            scanning = True
            result = scroll_menu(client, tab, max_passes=remaining(), on_progress=checkpoint,
                                 reload_on_stall=reload_current)
            scanning = False
            accumulated.extend(tagged(result['items']))
            completed.append(dict(result['progress'], menu_uuid=menu['uuid'], title=menu['title']))
            verify_context()
            if current_menu() != menu['uuid']:
                raise InteractionError('Uber Eats menu changed while scrolling')
    except InteractionError:
        if not scanning:  # In-flight traversal failures already saved their last frame.
            on_progress(accumulated, summary(completed, 'finished', 'menu_selection_failed'))
        raise
    progress = summary(completed, 'finished', 'bottom_stable')
    on_progress(accumulated, progress)
    return {'items': accumulated, 'scrolls': progress['scrolls'], 'stop_reason': 'stable_bottom',
            'progress': progress, 'overlap_gaps': progress['overlap_gaps'],
            'overlap_review_required': progress['overlap_review_required']}
