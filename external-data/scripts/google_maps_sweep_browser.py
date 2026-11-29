"""Native interactions and result evidence for one Google Maps sweep worker."""
from __future__ import annotations

from dataclasses import dataclass
import hashlib
import math
import os
import random
import re
import time
from urllib.parse import parse_qs, quote, unquote_plus, urlsplit

from camoufox_rest_client import EGRESS_URLS, ProxyVerificationError, direct_egress_ip, parse_ip
from google_maps_sweep_metadata import enrich_card, places_from_search
from google_maps_sweep_plan import (
    CENTER_TOLERANCE, VISIBLE, WINDOW, ZOOM, contains, coordinates, geographic_box, project, view_scale,
)

GOOGLE = 'https://www.google.com'
MAX_SCROLLS = 120
BOTTOM_QUIET_SECONDS = 12
UPDATE_SECONDS = 18
BETWEEN_AREA_PAUSE_CHANCE = .15
BETWEEN_AREA_PAUSE_SECONDS = (5, 15)
DRAG_PAUSE_SECONDS = (3.8, 7.2)
DRAG_MOVE_WEIGHTS = (76, 17, 7)
MIN_MULTI_MOVE_DISTANCE = 150
CAMERA_PATTERN = re.compile(r'/@(-?[\d.]+),(-?[\d.]+),(\d+)z(?:/|$)')
FEEDBACK_TITLE = re.compile(r'^(?:Help(?: us)? )?Improve Google Maps(?: by answering a question)?[.!]?$',re.I)
DECLINE_FEEDBACK = re.compile(r'^No,? thanks[.!]?$',re.I)
REOPEN_VIEW_REASONS = {'map_recentered_outside_area', 'zoom_restore_unverified',
                       'map_viewport_unverified', 'target_area_not_reached',
                       'map_drag_surface_occluded', 'area_refresh_unverified'}

READ = r"""() => {
  const feed = document.querySelector('[role="feed"]');
  const map = document.querySelector('[role="application"][aria-label^="Map"] canvas');
  const rect = e => e ? Object.fromEntries(['left','top','right','bottom','width','height']
    .map(k => [k, e.getBoundingClientRect()[k]])) : null;
  const visible = e => e && e.getClientRects().length && getComputedStyle(e).visibility !== 'hidden';
  const links = feed ? [...feed.querySelectorAll('[role="article"] a[href*="/maps/place/"]')] : [];
  const cards = links.map(a => {
    const key = a.href.match(/!1s(0x[0-9a-f]+:0x[0-9a-f]+)/i)?.[1] ?? null;
    const point = a.href.match(/!3d(-?[0-9.]+)!4d(-?[0-9.]+)/)?.slice(1).map(Number) ?? null;
    const article = a.closest('[role="article"]');
    return {key, point, url:a.origin+a.pathname, name:a.getAttribute('aria-label'),
      rating_label:[...article.querySelectorAll('[role="img"][aria-label]')]
        .map(e=>e.getAttribute('aria-label')).find(label=>/stars? .*reviews?$/i.test(label)) ?? null,
      text:article.innerText.split('\n').map(s=>s.trim()).filter(Boolean)};
  });
  const pane = rect(feed);
  const loader = feed?.getAnimations({subtree:true}).some(a=>{
    const e = a.effect?.target;
    if (!e?.classList?.contains('uj8Yqe')) return false;
    const r = e.getBoundingClientRect();
    return r.width && r.height && r.bottom > pane.top && r.top < pane.bottom;
  });
  if (!window.__viewportSweepFeeds)
    window.__viewportSweepFeeds = {ids:new WeakMap(), next:1};
  const tracker = window.__viewportSweepFeeds;
  if (feed && !tracker.ids.has(feed)) tracker.ids.set(feed, tracker.next++);
  const close = [...document.querySelectorAll('button')].find(e =>
    visible(e) && (e.getAttribute('aria-label') || '').startsWith('Collapse side panel'));
  const content = feed?.innerText || '';
  const body = document.body?.innerText || '';
  return {path:location.pathname, feedId:feed ? tracker.ids.get(feed) : null, pane, map:rect(map),
    // The panel edge is the left edge of the native Collapse side panel handle.
    visibleLeft:close ? rect(close).left : pane ? pane.right + 10 : null,
    top:feed?.scrollTop ?? null,
    remaining:feed ? feed.scrollHeight-feed.clientHeight-feed.scrollTop : null,
    extent:feed?.scrollHeight ?? null, cards, loader:!!loader, busy:feed?.getAttribute('aria-busy') === 'true',
    explicitEnd:/you(?:'|’)ve reached the end of the list/i.test(content),
    limited:/limited view of Google Maps/i.test(content),
    empty:/^No results (found|for\b)/im.test(content || body),
    blocked:location.pathname.startsWith('/sorry') || /unusual traffic|verify (that )?you are (a )?human/i.test(body.slice(0,1200))};
}"""


class ViewUnavailable(RuntimeError):
    """No validated result set for the requested area."""


class BrowserBlocked(RuntimeError):
    """A browser-level block needs to be reported to the dispatcher."""


def verify_egress(page):
    from playwright.sync_api import Error as PlaywrightError

    direct = direct_egress_ip()
    for url in EGRESS_URLS:
        try:
            page.goto(url, wait_until='domcontentloaded', timeout=18000)
            observed = parse_ip(page.locator('body').inner_text(timeout=6000))
        except PlaywrightError:
            continue
        if observed:
            if observed == direct:
                raise ProxyVerificationError('Browser egress matches the home connection')
            return {'verified': True, 'browser_sha256': hashlib.sha256(observed.encode()).hexdigest()}
    raise ProxyVerificationError('Could not verify browser egress before target navigation')


def browser_options(values, headful):
    host, port, user, password = [values['CAMOFOX_PROXY_' + k] for k in ('HOST','PORT','USERNAME','PASSWORD')]
    env = dict(os.environ)
    if headful:
        env.update(GDK_BACKEND='x11', MOZ_ENABLE_WAYLAND='0', DISPLAY=env.get('DISPLAY', ':0'))
        env.pop('WAYLAND_DISPLAY', None)
    return dict(headless=not headful, humanize=True, geoip=True, os='linux', env=env,
                proxy={'server':f'http://{host}:{port}', 'username':user, 'password':password},
                locale='en-US', timezone_id='America/Detroit',
                geolocation={'latitude':42.2133, 'longitude':-83.1994},
                permissions=['geolocation'],
                viewport={'width':WINDOW[0], 'height':WINDOW[1]})


def camera(state):
    match = CAMERA_PATTERN.search(state['path'])
    if not match:
        return None
    lat, lon, zoom = match.groups()
    return (project(float(lat), float(lon)), int(zoom))


@dataclass(frozen=True)
class View:
    center: tuple[float, float]
    rect: tuple[float, float, float, float]
    zoom: int

    def evidence(self):
        return {'actual_center':coordinates(*self.center), 'visible_bounds':geographic_box(self.rect),
                'zoom':self.zoom}


def view_for(state):
    position, surface, visible_left = camera(state), state['map'], state['visibleLeft']
    if not position or not surface or visible_left is None:
        return None
    (x, y), zoom = position
    scale = view_scale(zoom)
    left = x + (visible_left - surface['left'] - surface['width'] / 2) * scale
    top = y - surface['height'] / 2 * scale
    right = x + surface['width'] / 2 * scale
    bottom = y + surface['height'] / 2 * scale
    return View(((left+right)/2, (top+bottom)/2), (left,top,right,bottom), zoom)


def require_near_cell(state, cell, scale=1):
    view = view_for(state)
    if view and any(abs(target-current) > 4*span*scale
                    for target,current,span in zip(cell.center,view.center,VISIBLE)):
        raise ViewUnavailable('map_recentered_outside_area')
    return view


def signature(state):
    return state['feedId'], tuple(card['key'] or card['url'] for card in state['cards'])


def is_map_search(url):
    parsed = urlsplit(url)
    if parsed.hostname != 'www.google.com':
        return False
    return parsed.path == '/maps/preview/search' or (
        parsed.path == '/search' and parse_qs(parsed.query).get('tbm') == ['map'])


class MapsBrowser:
    def __init__(self, page, *, zoom=ZOOM, pin_store=None, query=None):
        self.page = page
        self.zoom = zoom
        self.query = query
        self.scale = view_scale(zoom)
        self.random = random.Random()
        self.next_drag_at = 0.0
        self.requests = {}
        self.finished = []
        self.place_metadata = {}
        self.metadata_responses = []
        self.pin_hovers = None
        if pin_store is not None:
            from google_maps_sweep_pins import PinHovers
            self.pin_hovers = PinHovers(page,pin_store)

        def started(req):
            if is_map_search(req.url):
                self.requests[req] = time.monotonic()

        def ended(req):
            started_at = self.requests.pop(req, None)
            response = req.response() if started_at is not None else None
            if response and response.ok:
                self.finished.append(started_at)
                if 'application/json' in response.headers.get('content-type',''):
                    self.metadata_responses.append(response)

        page.on('request', started)
        page.on('requestfinished', ended)
        page.on('requestfailed', lambda req: self.requests.pop(req, None))

    def read(self):
        state = self.page.evaluate(READ)
        if state['blocked'] or urlsplit(self.page.url).path.startswith('/sorry'):
            raise BrowserBlocked('Google reported a browser access block')
        self.collect_metadata()
        state['cards'] = [enrich_card(card,self.place_metadata) for card in state['cards']]
        return state

    def collect_metadata(self):
        if not self.metadata_responses:
            return
        from playwright.sync_api import Error as PlaywrightError

        pending, self.metadata_responses = self.metadata_responses, []
        for response in pending:
            try:
                places = places_from_search(response.body())
            except PlaywrightError:
                continue
            for key, fields in places.items():
                self.place_metadata.setdefault(key,{}).update(fields)

    def wait(self, seconds):
        self.page.wait_for_timeout(seconds * 1000)

    def pause_between_areas(self):
        if self.random.random() < BETWEEN_AREA_PAUSE_CHANCE:
            seconds = self.random.uniform(*BETWEEN_AREA_PAUSE_SECONDS)
            print(f'Pausing {seconds:.1f}s before the next area',flush=True)
            self.wait(seconds)

    def press_control(self, element):
        element.wait_for(state='visible', timeout=10000)
        box = element.bounding_box()
        if box is None:
            raise ViewUnavailable('control_not_visible')
        x = box['x'] + box['width'] * self.random.uniform(.38, .62)
        y = box['y'] + box['height'] * self.random.uniform(.38, .62)
        self.page.mouse.move(x,y)
        self.wait(self.random.uniform(.35,.65))
        self.page.mouse.down()
        self.page.mouse.up()

    def dismiss_feedback_prompt(self):
        for frame in self.page.frames:
            from playwright.sync_api import Error as PlaywrightError, TimeoutError as PlaywrightTimeout

            if frame.is_detached():
                continue
            clicked = False
            stage = 'locating survey controls'
            try:
                title = frame.get_by_text(FEEDBACK_TITLE).filter(visible=True)
                if not title.count():
                    continue
                dialog = frame.get_by_role('dialog').filter(has=title)
                if dialog.count() != 1:
                    # A role-less survey card also contains the Show question action.
                    show_question = frame.get_by_role('button',name='Show question',exact=True)
                    dialog = title.locator('xpath=ancestor::*').filter(has=show_question).last
                decline = dialog.get_by_role('button',name=DECLINE_FEEDBACK).filter(visible=True)
                if decline.count() != 1:
                    print('Improve Google Maps survey has no unique No thanks control',flush=True)
                    raise ViewUnavailable('maps_feedback_prompt_unresolved')
                stage = 'clicking No thanks'
                decline.click(trial=True,timeout=2000)
                self.press_control(decline)
                clicked = True
                stage = 'verifying dismissal'
                if not frame.is_detached():
                    title.wait_for(state='hidden',timeout=3000)
            except PlaywrightError as exc:
                if frame.is_detached() and not self.page.is_closed():
                    if not clicked:
                        continue
                elif isinstance(exc,PlaywrightTimeout):
                    print(f'Improve Google Maps survey timed out while {stage}',flush=True)
                    raise ViewUnavailable('maps_feedback_prompt_unresolved') from exc
                else:
                    raise
            print('Dismissed the Improve Google Maps survey',flush=True)
            return True
        return False

    def seed(self, cell, *, restaurants_open=False):
        # Start west of the first cell so the first receipt also uses a native map-area refresh.
        shift = (WINDOW[0] - VISIBLE[0]) / 2
        lat, lon = coordinates(cell.center[0] - (shift + .55 * VISIBLE[0]) * self.scale,
                               cell.center[1] + 35 * self.scale)
        if self.query:
            restaurants_open = True
            path = '/maps/search/' + quote(self.query,safe='')
        else:
            path = '/maps/search/Restaurants' if restaurants_open else '/maps'
        camera_path = f'@{lat:.7f},{lon:.7f},{self.zoom}z?hl=en'
        url = f'{GOOGLE}{path}/{camera_path}'
        try:
            self.seed_view(url,restaurants_open)
        except ViewUnavailable as exc:
            self.read()
            print(f'Retrying Maps setup in the same browser ({exc})',flush=True)
            self.wait(1.2)
            if self.query and str(exc) == 'seed_query_results_timeout':
                lat, lon = coordinates(cell.center[0] - shift * self.scale, cell.center[1])
                url = f'{GOOGLE}{path}/@{lat:.7f},{lon:.7f},{self.zoom}z?hl=en'
            elif not restaurants_open and str(exc) == 'seed_restaurants_control_timeout':
                restaurants_open = True
                url = f'{GOOGLE}/maps/search/Restaurants/{camera_path}'
            self.seed_view(url,restaurants_open)
        self.wait(6 if restaurants_open else 1.2)

    def seed_view(self, url, restaurants_open):
        from playwright.sync_api import TimeoutError as PlaywrightTimeout

        stage = 'navigation'
        try:
            self.page.goto(url,wait_until='commit',timeout=30000)
            self.read()
            self.dismiss_feedback_prompt()
            if self.query:
                reject = self.page.get_by_role('button',name='Reject all',exact=True)
                search = self.page.get_by_role('checkbox',name='Update results when map moves')
                stage = 'query_results'
                search.or_(reject).first.wait_for(state='visible',timeout=18000)
                if reject.is_visible():
                    self.press_control(reject)
            if not restaurants_open:
                stage = 'restaurants_control'
                reject = self.page.get_by_role('button',name='Reject all',exact=True)
                restaurants = self.page.get_by_role('button',name='Restaurants',exact=True)
                restaurants.or_(reject).first.wait_for(state='visible',timeout=18000)
                if reject.is_visible():
                    self.press_control(reject)
                self.dismiss_feedback_prompt()
                self.press_control(restaurants)
            stage = 'auto_update_checkbox'
            checkbox = self.page.get_by_role('checkbox',name='Update results when map moves')
            checkbox.wait_for(state='visible',timeout=18000)
            self.dismiss_feedback_prompt()
            if checkbox.get_attribute('aria-checked') != 'true':
                self.press_control(checkbox)
                for _ in range(12):
                    if checkbox.get_attribute('aria-checked') == 'true':
                        break
                    self.wait(.25)
            if checkbox.get_attribute('aria-checked') != 'true':
                raise ViewUnavailable('auto_update_checkbox_not_enabled')
        except PlaywrightTimeout as exc:
            self.read()
            raise ViewUnavailable(f'seed_{stage}_timeout') from exc

    def drag(self, state, dx, dy):
        remaining_pause = self.next_drag_at - time.monotonic()
        if remaining_pause > 0:
            self.wait(remaining_pause)
        self.dismiss_feedback_prompt()
        surface = state['map']
        left, right = state['visibleLeft'] + 12, surface['right'] - 12
        top, bottom = surface['top'] + 64, surface['bottom'] - 36
        fraction = min(1, (right - left - 10) / (abs(dx) or 1),
                       (bottom - top - 10) / (abs(dy) or 1))
        # If a move needs multiple gestures, split it into useful moves.
        # An intermediate long move followed by a tiny correction may leave
        # the result panel showing the intermediate position's search.
        fraction = 1 / math.ceil(1 / fraction)
        dx, dy = dx * fraction, dy * fraction
        for _ in range(10):
            start_x = self.random.uniform(left + max(0,-dx), right - max(0,dx))
            start_y = self.random.uniform(top + max(0,-dy), bottom - max(0,dy))
            if self.page.evaluate('([x,y]) => document.elementFromPoint(x,y)?.tagName === "CANVAS"',
                                  [start_x,start_y]):
                break
        else:
            raise ViewUnavailable('map_drag_surface_occluded')
        move_count = 1
        if math.hypot(dx,dy) >= MIN_MULTI_MOVE_DISTANCE:
            move_count, = self.random.choices((1,2,3),weights=DRAG_MOVE_WEIGHTS)
        self.page.mouse.move(start_x, start_y)
        self.wait(self.random.uniform(.44,.65))
        started = time.monotonic()
        self.page.mouse.down()
        try:
            # Each move gets its own native trajectory. Keep the occasional
            # waypoints on the same line and run them without extra pauses.
            for index in range(1,move_count+1):
                progress = index / move_count
                self.page.mouse.move(start_x+dx*progress,start_y+dy*progress)
            self.wait(self.random.uniform(.12,.175))
        finally:
            self.page.mouse.up()
            self.next_drag_at = time.monotonic() + self.random.uniform(*DRAG_PAUSE_SECONDS)
        return started

    def settle_camera(self):
        last = None
        for _ in range(12):
            self.wait(.35)
            state = self.read()
            pose = camera(state)
            if pose is not None and pose == last:
                return state
            last = pose
        return state

    def restore_zoom(self):
        state = self.read()
        for _ in range(4):
            pose = camera(state)
            if pose and pose[1] == self.zoom:
                return state
            if pose is None:
                raise ViewUnavailable('map_camera_unverified')
            label = 'Zoom in' if pose[1] < self.zoom else 'Zoom out'
            self.dismiss_feedback_prompt()
            self.press_control(self.page.get_by_role('button',name=label,exact=True))
            for _ in range(16):
                self.wait(.45)
                state = self.read()
                moved = camera(state)
                if moved and moved[1] != pose[1]:
                    break
            else:
                raise ViewUnavailable('zoom_restore_unverified')
        if camera(state) and camera(state)[1] == self.zoom:
            return state
        raise ViewUnavailable('zoom_restore_unverified')

    def refreshed(self, cell, before, since):
        original = signature(before)
        transitioned = False
        candidate = None
        for _ in range(math.ceil(UPDATE_SECONDS / .55)):
            self.wait(.55)
            state = self.read()
            ready = require_near_cell(state,cell,self.scale)
            current = signature(state)
            transitioned |= current != original or state['busy']
            network = any(stamp >= since for stamp in self.finished)
            pending = any(stamp >= since for stamp in self.requests.values())
            if (time.monotonic() - since >= 2.5 and ready and ready.zoom == self.zoom
                    and contains(ready.rect, cell.core) and (state['cards'] or state['empty'])
                    and not state['busy'] and not pending and (state['top'] or 0) <= 4
                    and (transitioned or network)):
                if candidate == current:
                    state['refresh'] = {'map_response_finished':network,
                                        'feed_transition':transitioned,
                                        'listing_keys_changed':current[1] != original[1]}
                    return state
                candidate = current
            else:
                candidate = None
        return None

    def move_to(self, cell, state):
        before, since = state, None
        max_drags = 6
        for attempt in range(max_drags+1):
            view = require_near_cell(state,cell,self.scale)
            if view is None or view.zoom != self.zoom:
                raise ViewUnavailable('map_viewport_unverified')
            dx, dy = (target - actual for target,actual in zip(cell.center,view.center))
            if (since is not None and max(abs(dx),abs(dy)) <= CENTER_TOLERANCE*self.scale
                    and contains(view.rect,cell.core)):
                return before,since
            if attempt == max_drags:
                break
            before = state
            since = self.drag(state,-dx/self.scale,-dy/self.scale)
            state = self.settle_camera()
        raise ViewUnavailable('target_area_not_reached')

    def position(self, cell):
        try:
            return self.position_current_view(cell)
        except ViewUnavailable as exc:
            if str(exc) not in REOPEN_VIEW_REASONS:
                raise
            print(f'{cell.key}: Reopening the local {self.query or "Restaurants"} search ({exc})',flush=True)
            if self.query:
                return self.position_query_view(cell)
            self.seed(cell,restaurants_open=True)
            return self.position_current_view(cell)

    def position_query_view(self, cell):
        # Align the center of the exposed map after the search panel opens.
        shift = (WINDOW[0] - VISIBLE[0]) / 2
        lat, lon = coordinates(cell.center[0] - shift * self.scale,cell.center[1])
        query_path = '/maps/search/' + quote(self.query,safe='')
        url = f'{GOOGLE}{query_path}/@{lat:.7f},{lon:.7f},{self.zoom}z?hl=en'
        since = time.monotonic()
        self.seed_view(url,True)
        self.restore_zoom()
        # A new document starts without the old result feed. Require a
        # stable loaded feed and the planned core at the requested zoom.
        refreshed = self.refreshed(cell,{'feedId':None,'cards':[]},since)
        if not refreshed or not unquote_plus(refreshed['path']).casefold().startswith(
                f'/maps/search/{self.query.casefold()}/'):
            raise ViewUnavailable('area_refresh_unverified')
        refreshed['refresh']['trigger'] = 'query_navigation'
        return refreshed

    def position_current_view(self, cell):
        # A category search may automatically frame a wider area in sparse
        # neighborhoods. Restore the planned zoom before using drag geometry.
        require_near_cell(self.read(),cell,self.scale)
        before,since = self.move_to(cell,self.restore_zoom())
        refreshed = self.refreshed(cell,before,since)
        if refreshed:
            refreshed['refresh']['trigger'] = 'auto_update'
            return refreshed
        button = self.page.get_by_role('button', name='Search this area', exact=True)
        if button.is_visible():
            before = self.read()
            self.dismiss_feedback_prompt()
            since = time.monotonic()
            self.press_control(button)
            refreshed = self.refreshed(cell,before,since)
            if refreshed:
                refreshed['refresh']['trigger'] = 'search_this_area'
                return refreshed
        # Re-approach the same target from far enough away to trigger a fresh
        # search when the last eligible landing needed only a small movement.
        at_cell = self.read()
        current = view_for(at_cell)
        if current is not None and current.zoom == self.zoom:
            self.drag(at_cell,.57*VISIBLE[0],self.random.uniform(35,60))
            state = self.settle_camera()
            before,since = self.move_to(cell,state)
            refreshed = self.refreshed(cell,before,since)
            if refreshed:
                refreshed['refresh']['trigger'] = 'auto_update_after_reposition'
                return refreshed
        raise ViewUnavailable('area_refresh_unverified')

    def scroll_results(self, first, cell, publish):
        state = first
        seen = {}
        quiet_since = time.monotonic()
        for index in range(MAX_SCROLLS+1):
            view = view_for(state)
            if not view or view.zoom != self.zoom or not contains(view.rect,cell.core):
                return 'viewport_changed'
            previous_count = len(seen)
            changed = False
            for card in state['cards']:
                key = card['key'] or card['url']
                previous = seen.get(key,{})
                # Keep already-observed fields when the mounted card loses
                # content, and checkpoint metadata upgrades for existing IDs.
                merged = {**previous, **{k:v for k,v in card.items() if v is not None or k not in previous}}
                if card.get('review_count') == 0 and card.get('rating') is None:
                    merged['rating'] = None
                if merged != previous:
                    seen[key] = merged
                    changed = True
            if index == 0 or len(seen) != previous_count:
                quiet_since = time.monotonic()
            if index == 0 or changed:
                publish(state, list(seen.values()))
            if state['empty'] and not seen and not state['busy']:
                return 'verified_empty'
            if state['remaining'] is None:
                return 'results_feed_lost'
            if state['remaining'] <= 6:
                if state['explicitEnd'] and not (state['loader'] or state['busy']):
                    return 'explicit_end'
                if time.monotonic() - quiet_since >= BOTTOM_QUIET_SECONDS:
                    return 'spinner_stalled' if state['loader'] or state['busy'] else 'bottom_unconfirmed'
            else:
                quiet_since = time.monotonic()
            pane = state['pane']
            self.dismiss_feedback_prompt()
            self.page.mouse.move(pane['left'] + pane['width']*.53, pane['top'] + pane['height']*.5)
            self.page.mouse.wheel(0, round(pane['height']*self.random.uniform(.78,.9)))
            self.wait(self.random.uniform(.72,1.12))
            state = self.read()
        return 'scroll_limit'
