"""Midday regressions, using synthetic pickup receipts and browser doubles."""
from datetime import datetime
import json
from unittest.mock import Mock
from zoneinfo import ZoneInfo

import pytest
import requests

import scrape_ubereats_menu as scraper
import ubereats_capture as capture
from test_menu_browser_interactions_rest import browser, page
from test_ubereats_capture import URL, run_capture, tiny_store
from test_ubereats_menu_navigation import MenuPage, catalog, traverse, CONTEXT, URL as MENU_URL

NOW = datetime(2026, 12, 16, 15, 15, tzinfo=ZoneInfo("America/Detroit"))
HOURS = json.dumps({'openingHoursSpecification': [
    {'dayOfWeek': 'Wednesday', 'opens': '15:00', 'closes': '22:00'}]})


@pytest.fixture(autouse=True)
def no_wait(monkeypatch):
    monkeypatch.setattr(capture.time, 'sleep', lambda *_: None)


@pytest.mark.parametrize('flag,tree,alternate,accepted', [
    (False, [], [], True), (None, [], [], False), (True, [], [], False),
    (0, [], [], False), (False, None, [], False), (False, [], ['other'], False)])
def test_explicit_item_flag_overrides_only_store_hint(flag, tree, alternate, accepted):
    item = {'platform_item_id':'drink', 'section_uuid':'menu', 'subsection_uuid':'beverages',
            'has_customizations':True, 'currency':'USD'}
    body = dict(CONTEXT['request_body'], menuItemUuid='drink', sectionUuid='menu', subsectionUuid='beverages')
    data = dict(uuid='drink', sectionUuid='menu', subsectionUuid='beverages', price=438,
                customizationsList=tree, customizationDetailsItems=alternate)
    if flag is not None:
        data['hasCustomizations'] = flag
    raw = {'endpoint':'getMenuItemV1', 'request_body':body,
           'response':{'http_status':200, 'body':{'status':'success', 'data':data}}}
    if accepted:
        assert capture.validate_item_response(raw, CONTEXT, item) == []
        data['uuid'] = 'wrong'
    with pytest.raises(RuntimeError):
        capture.validate_item_response(raw, CONTEXT, item)


def test_ordering_paused_only_implies_closure_during_open_hours():
    store = {'closedMessage':'Not accepting orders right now', 'metaJson':HOURS, 'isOrderable':True}
    notice = capture.ordering_notice(store, 'pickup', NOW)
    assert notice['operating_status'] == 'temporarily_closed'
    assert notice['hours_observation']['timezone'] == 'America/Detroit'
    assert 'operating_status' not in capture.ordering_notice(store, 'pickup', NOW.replace(hour=22))
    store.update(metaJson='invalid')
    assert 'operating_status' not in capture.ordering_notice(store, 'pickup', NOW)
    store.update(workingHoursTagline='Open until 10:00 PM', closedMessage='')
    assert capture.ordering_notice(store, 'pickup', NOW, banner='Not accepting orders')['operating_status'] == 'temporarily_closed'
    assert capture.ordering_notice(store, 'pickup', NOW) is None


def test_verified_menu_remains_readable_with_ordering_paused(tmp_path, monkeypatch):
    args, _ = run_capture(tmp_path, monkeypatch)
    context, raw = capture.verified_context()
    raw['response']['body']['data'].update(metaJson='{}', closedMessage='Not accepting orders',
                                          workingHoursTagline='Open until 10:00 PM')
    monkeypatch.setattr(capture, 'verified_context', lambda *a: (context, raw))
    scraper.scrape(args)
    root = tmp_path/'pickup'
    state = json.loads((root/'ubereats-harvest-state.json').read_text())
    assert state['complete']
    notice = state['last_run']['ordering_availability']
    assert notice['operating_status'] == 'temporarily_closed'
    history = json.loads((root/'ubereats-discovery-history.json').read_text())
    assert history['snapshots'][-1]['diagnostics']['ordering_availability'] == notice


@pytest.mark.parametrize('message,wrong_id,expected', [
    ('Pickup not available', False, 'pickup_unavailable'),
    ('Delivery unavailable', False, None), ('Pickup not available', True, None)])
def test_failed_switch_status_probe_is_never_price_evidence(tmp_path, monkeypatch, message, wrong_id, expected):
    args, client = run_capture(tmp_path, monkeypatch)
    query = tiny_store()
    query['queryKey'][1]['diningMode'] = query['queryKey'][2]['diningMode'] = 'DELIVERY'
    original = client.evaluate.side_effect
    def read(tab, js):
        if js == capture.MODE_STATE_JS:
            return {'url':URL, 'selected':['DELIVERY']}
        if js == capture.BOOTSTRAP_JS:
            return [query]
        return original(tab, js)
    client.evaluate.side_effect = read
    data = {'uuid':'wrong' if wrong_id else query['data']['uuid'], 'closedMessage':message,
            'workingHoursTagline':'Open until 6:30 PM'}
    post = Mock(return_value={'response':{'body':{'data':data}}})
    monkeypatch.setattr(capture, 'post_read', post)
    monkeypatch.setattr(capture, 'verified_context', Mock(side_effect=capture.ModeSelectionFailed('stuck')))
    with pytest.raises(RuntimeError, match='Pickup not available' if expected else 'stuck'):
        scraper.scrape(args)
    assert post.call_count == 1 and post.call_args.args[-1]['diningMode'] == 'PICKUP'
    state = json.loads((tmp_path/'pickup/ubereats-harvest-state.json').read_text())
    run = state['last_run']
    assert not run['menu_complete'] and not state['complete']
    notice = run.get('ordering_availability', {})
    assert notice.get('availability') == expected and 'operating_status' not in notice
    if expected:
        assert not notice['hours_observation']['conflict']
    assert run['status'] == ('ordering_unavailable' if expected else 'failed')


@pytest.mark.parametrize('path,code,retained,retry,success', [
    ('/tabs',504,None,True,True), ('/tabs',504,None,True,False),
    ('/tabs/t/navigate',504,None,False,False), ('/tabs',502,None,False,False),
    ('/tabs',504,'retained',False,False)])
def test_only_initial_egress_navigation_retries_once(tmp_path, monkeypatch, path, code, retained, retry, success):
    args, client = run_capture(tmp_path, monkeypatch)
    client.server = args.server
    response = requests.Response()
    response.status_code, response.url = code, client.server + path
    client.current_tab.return_value = retained
    client.route_verified = False
    def open_tab(*args):
        if not success or client.open_tab.call_count == 1:
            raise requests.HTTPError(response=response)
        client.route_verified = True
        return 'owned'
    client.open_tab.side_effect = open_tab
    if success:
        scraper.scrape(args)
    else:
        with pytest.raises(requests.HTTPError):
            scraper.scrape(args)
    assert client.open_tab.call_count == (2 if retry else 1)
    state = json.loads((tmp_path/'pickup/ubereats-harvest-state.json').read_text())
    assert ('initial_tab_retry' in state['last_run']) == retry


@pytest.mark.parametrize('problem', [None, 'domain', 'store', 'menu', 'mode', 'time', 'route'])
def test_menu_link_replaces_disappearing_popover_with_verified_navigation(problem):
    mid = '32bb6a90-6979-5a93-9dc1-e7ca25443fba'
    store = json.loads(json.dumps(catalog()).replace('bakery', mid))
    link = MENU_URL + '/' + mid + '?ps=1'
    class LinkedPage(MenuPage):
        def evaluate(self, tab, js):
            if js == capture.BOOTSTRAP_JS:
                key = json.loads(json.dumps(CONTEXT['query_key']))
                key[2]['deliveryTime'] = key[1]['time']
                if problem == 'time':
                    key[1]['time'] = key[2]['deliveryTime'] = {'scheduledAt':42}
                return [{'queryKey':key, 'data':{'uuid':CONTEXT['store_uuid']}}]
            state = super().evaluate(tab, js)
            if isinstance(state, dict) and state.get('selector') == mid:
                href = {'domain':link.replace('www.ubereats.com','other.example'),
                        'store':link.replace(CONTEXT['store_uuid'],mid),
                        'menu':link.replace(mid,CONTEXT['store_uuid'])}.get(problem,link)
                state.update(page=MENU_URL, href=href)
            return state
        def _post(self, path, body):
            assert problem in (None,'time','mode')
            assert path == '/tabs/tab/navigate' and body == {'url':link}
            self.open = self.bottom = False
            self.current = mid
    page = LinkedPage(store, problem)
    page.route_verified = problem != 'route'
    if problem:
        with pytest.raises(RuntimeError, match='menu link|order time|order mode'):
            traverse(page, [])
    else:
        assert len(traverse(page, [])['items']) == 314
    assert mid not in page.clicks


def test_delivery_range_notice_is_scoped_to_the_visible_store_header(page):
    client, tab = page
    client.evaluate(tab, """(() => {
        document.body.innerHTML = `
          <div role="dialog">Too far to deliver</div>
          <div id="range" hidden><i></i>Too far to deliver</div>
          <div data-testid="store-item-breakfast"><span>Too far to deliver</span></div>
          <footer>Too far to deliver</footer>`;
    })()""")
    assert not client.evaluate(tab, capture.DELIVERY_RANGE_JS)
    client.evaluate(tab, 'document.getElementById("range").hidden=false')
    assert client.evaluate(tab, capture.DELIVERY_RANGE_JS)


def test_actual_picker_and_order_notice_in_browser(page):
    from ubereats_menu_navigation import PICKER_JS
    client, tab = page
    mid = '32bb6a90-6979-5a93-9dc1-e7ca25443fba'
    menus = [{'title':'Menu', 'uuid':'original'}, {'title':'Daily Entree', 'uuid':mid}]
    link = MENU_URL + '/' + mid + '?ps=1'
    client.evaluate(tab, """(() => {
      document.body.innerHTML = `
        <p hidden><span data-testid="rich-text">Not accepting orders</span></p>
        <div data-testid="store-item-drink"><p><span data-testid="rich-text">Not accepting orders</span></p></div>
        <button data-testid="modality-option-PICKUP" aria-checked="true">Pickup</button>
        <button id="menu-switcher">Menu</button>
        <div data-baseweb="popover"><ul><li><a href="LINK">Daily Entree</a></li></ul></div>`;
    })()""".replace("LINK", link))
    state = client.evaluate(tab, capture.MODE_STATE_JS)
    assert state['ordering_banner'] is None and state['selected'] == ['PICKUP']
    client.evaluate(tab, 'document.querySelector("p[hidden]").hidden=false')
    assert client.evaluate(tab, capture.MODE_STATE_JS)['ordering_banner'] == 'Not accepting orders'
    result = client.evaluate(tab, PICKER_JS.replace('MENU_ARGS', json.dumps([menus, menus[1]])))
    assert result['href'] == link and result['current'] == 'original'


@pytest.mark.parametrize('stale,verified,expected', [(False,False,False), (True,False,True), (False,True,False)])
def test_worker_separates_availability_from_capture_failure(tmp_path, monkeypatch, stale, verified, expected):
    import orchestrate_ubereats_harvests as fleet
    from test_ubereats_harvest_orchestrator import RESOLVED, target

    args = fleet.parser().parse_args([])
    args.profile_id, args.target_json = ['profile'], json.dumps(target().__dict__)
    args.mode, args.output, args.done_file = 'pickup', tmp_path/'data', tmp_path/'done.json'
    args.pool = args.profile_map = tmp_path/'config'
    args.pool.write_text('{}')
    monkeypatch.setattr(fleet, 'resolve_profile', lambda *a: RESOLVED)
    monkeypatch.setattr(fleet, 'load_export_file', lambda *a: {})
    monkeypatch.setattr(fleet, 'close_current_tab_only', lambda *_: None)
    run = {}
    monkeypatch.setattr(fleet, 'harvest_metrics', lambda *a: {
        'successful':0, 'artifact_complete':False, 'active_batch_items':1,
        'active_batch_pending':1, 'last_run':run})
    def execute(cmd, **kw):
        run.update(run_id='old' if stale else cmd[cmd.index('--run-id')+1],
                   status='incomplete' if verified else 'ordering_unavailable',
                   menu_complete=verified, new_successful=int(verified),
                   ordering_availability={'availability':'not_accepting_orders',
                                          'operating_status':'temporarily_closed'})
        return Mock(returncode=0 if verified else 2)
    monkeypatch.setattr(fleet.subprocess, 'run', execute)
    fleet.worker(args)
    done = json.loads(args.done_file.read_text())
    assert done['unproductive'] is expected
    info = done['metrics'].get('ordering_availability')
    if stale:
        assert info is None
    else:
        assert info['operating_status'] == 'temporarily_closed'
        assert (info.get('status') == 'ordering_unavailable') == (not verified)


@pytest.mark.parametrize('banner,matched,offered,expected', [
    ('Not accepting orders', True, [], True),
    ('Currently unavailable', True, [], True),
    ('Unavailable', True, [], False),
    (None, True, [], False),
    ('Closed', True, [], False),
    ('Not accepting orders', True, ['PICKUP'], False),
    ('Not accepting orders', False, [], False),
])
def test_missing_mode_controls_require_same_store_banner(banner, matched, offered, expected):
    client = Mock(route_verified=True)
    client.evaluate.return_value = {
        'url': URL if matched else 'https://www.ubereats.com/store/other/11111111-1111-1111-1111-111111111111',
        'selected': [], 'offered': offered, 'ordering_banner': banner,
    }
    notice = capture.failed_mode_notice(client, 'tab', URL, 'pickup', NOW)
    assert bool(notice) == expected
    client.evaluate.assert_called_once_with('tab', capture.MODE_STATE_JS)
    if expected:
        assert notice['availability'] == 'not_accepting_orders' and 'operating_status' not in notice


def test_pickup_summary_without_radios_in_browser(page):
    client, tab = page
    def check(summary, other=''):
        html = f'<div>{summary}<p><span data-testid="rich-text">Pickup </span></p></div>{other}'
        client.evaluate(tab, 'document.body.innerHTML=' + json.dumps(html))
        return client.evaluate(tab, capture.MODE_STATE_JS)
    assert check('17 min')['selected'] == ['PICKUP']
    assert check('15–20 min')['pickup_summary'] == 'estimate'
    assert check('Closed')['selected'] == []
    assert check('')['selected'] == []
    assert check('12 min', '<button data-testid="modality-option-DELIVERY" aria-checked="true"></button>')['selected'] == ['DELIVERY']
    refusal = '<p><span data-testid="rich-text">Currently unavailable</span></p>'
    assert check('17 min', refusal)['selected'] == []
    assert check('17 min', '<div data-testid="store-item-1">'+refusal+'</div>')['selected'] == ['PICKUP']


@pytest.mark.parametrize('problem', [None, 'wrong_page', 'delivery_query', 'unselected', 'changed', 'time'])
def test_read_only_pickup_needs_same_branch_mode_and_time(monkeypatch, problem):
    store_id = capture.store_id_from_url(URL)
    mode = dict(mode='PICKUP', isAvailable=True, isSelected=True)
    store = dict(uuid=store_id, supportedDiningModes=[mode])
    when = {'asap': True}
    body = dict(storeUuid=store_id, diningMode='PICKUP', time=when)
    key = ['getStoreV1', body, dict(diningMode='PICKUP', deliveryTime=when)]
    ctx = dict(store_uuid=store_id, order_mode='pickup', request_body=dict(body))
    state = dict(url=URL, offered=[], selected=['PICKUP'], pickup_summary='estimate')
    if problem == 'wrong_page':
        state['url'] = URL.rsplit('/',1)[0]+'/11111111-1111-1111-1111-111111111111'
    if problem == 'delivery_query':
        key[2]['diningMode'] = 'DELIVERY'
    if problem == 'unselected':
        mode['isSelected'] = False
    if problem == 'time':
        ctx['request_body']['time'] = {'scheduled': True}
    client = Mock()
    client.evaluate.side_effect = [state, [{'queryKey':key, 'data':store}]]
    fresh = dict(store, supportedDiningModes=[] if problem == 'changed' else [mode])
    post = Mock(return_value={'response': {'body': {'data': fresh}}})
    monkeypatch.setattr(capture, 'post_read', post)
    if problem:
        with pytest.raises(RuntimeError):
            capture.read_store(client, 'tab', ctx)
        assert post.call_count == int(problem == 'changed')
    else:
        assert capture.read_store(client, 'tab', ctx)['pickup_summary'] == 'estimate'


def test_scheduled_page_can_introduce_refusal(monkeypatch):
    store_id = capture.store_id_from_url(URL)
    client = Mock(route_verified=True)
    initial = {'url': URL, 'selected': [], 'offered': []}
    query = {'queryKey': ['getStoreV1', {'storeUuid': store_id}, {}], 'data': {'uuid': store_id}}
    client.evaluate.side_effect = [initial, [query], dict(initial, ordering_banner='Not accepting orders')]
    monkeypatch.setattr(capture, 'is_closed_outside_hours', lambda *a, **kw: (True, 'outside_store_hours'))
    monkeypatch.setattr(capture, 'ubereats_next_open_window', lambda *a, **kw: {
        'date': '2026-12-30', 'start_min': 450, 'end_min': 480})
    monkeypatch.setattr(capture, 'select_mode', Mock(side_effect=capture.ModeSelectionFailed('no buttons')))
    with pytest.raises(capture.ScheduledOrderingUnavailable) as info:
        capture.scheduled_closed_fallback(client, 'tab', URL, 'pickup', Mock(), observed_at=NOW)
    assert info.value.notice['availability'] == 'not_accepting_orders'
    assert 'operating_status' not in info.value.notice


@pytest.mark.parametrize("control,evidence", [
    ('disabled', 'disabled_attribute'),
    ('aria-disabled="true"', 'disabled_attribute'),
    ('style="cursor:not-allowed"', 'not_allowed_cursor'),
    ('style="pointer-events:none"', None),
    ('', None),
])
def test_disabled_pickup_is_not_a_failed_click_or_delivery_only(page, control, evidence):
    client, tab = page
    html = ('<button data-testid="modality-option-DELIVERY" aria-checked="true">Delivery</button>'
            f'<button data-testid="modality-option-PICKUP" {control}>Pickup</button>')
    client.evaluate(tab, 'document.body.innerHTML=' + json.dumps(html))
    state = client.evaluate(tab, capture.MODE_STATE_JS)
    assert state['pickup_disabled'] == evidence
    assert ('PICKUP' in state['offered']) == (evidence is None)
    if evidence:
        mode = Mock(route_verified=True)
        mode.evaluate.return_value = dict(state, url=URL)
        result = capture.failed_mode_notice(mode, 'tab', URL, 'pickup', NOW)
        assert result['availability'] == 'pickup_disabled'
        assert result['evidence'] == evidence and 'operating_status' not in result
        mode.evaluate.assert_called_once_with('tab', capture.MODE_STATE_JS)


def test_scheduled_pickup_summary_requires_selected_mode_and_matching_time(monkeypatch):
    # Use the same DOM marker as the scheduled fallback. The presence of
    # diningMode in the URL alone does not select pickup.
    store_id = capture.store_id_from_url(URL)
    when = dict(scheduled=True, date="2026-12-30", startTime=450, endTime=480)
    query = ['getStoreV1', dict(storeUuid=store_id, diningMode='PICKUP', time=when),
             dict(diningMode='PICKUP', deliveryTime=when)]
    store = dict(uuid=store_id, supportedDiningModes=[
        dict(mode="DELIVERY", isSelected=False, isAvailable=True),
        dict(mode="PICKUP", isSelected=True, isAvailable=True)])
    page = dict(url=URL+'?diningMode=PICKUP&d=2026-12-30&st=450&et=480', pickup_summary='scheduled',
                offered=[], selected=['PICKUP'])
    client = Mock()
    client.evaluate.side_effect = [page, [dict(queryKey=query, data=store)]]
    monkeypatch.setattr(capture, 'post_read', Mock(return_value={'response': {'body': {'data':store}}}))
    ctx = dict(store_uuid=store_id, order_mode='pickup', request_body=query[1])
    assert capture.read_store(client, 'tab', ctx)['pickup_summary'] == 'scheduled'


@pytest.mark.parametrize('problem', [None, 'native', 'asap', 'other_date', 'missing_end', 'bad_minute',
                                     'conflict', 'changed_end', 'different_page', 'duplicate', 'delivery',
                                     'changed_global', 'wrong_branch', 'disabled', 'unselected', 'native_stale',
                                     'estimate', 'native_delivery'])
def test_scheduled_pickup_window_matches_url_and_both_query_times(monkeypatch, problem):
    # Ten Pins' saved URL and visible slot, with synthetic bootstrap variants.
    url = 'https://www.ubereats.com/store/ten-pins-of-trenton/a6u7KK38ULGkD-9zvwRHrA'
    store = capture.store_id_from_url(url)
    scheduled = url + '?diningMode=PICKUP&d=2026-12-31&st=930&et=960&ps=1'
    requested = dict(scheduled=True, date='2026-12-31', startTime=930, endTime=960)
    actual = dict(requested, startTime='930', endTime='960', asap=False)
    if problem in ('asap', 'native_stale'):
        actual = {'asap': True}
    elif problem == 'other_date':
        actual['date'] = '2027-01-01'
    elif problem == 'missing_end':
        del actual['endTime']
    elif problem == 'bad_minute':
        actual['startTime'] = '930.5'
    elif problem == 'conflict':
        actual['asap'] = True
    elif problem == 'changed_end':
        actual['endTime'] = 975
    global_time = dict(requested) if problem in (None, 'native') else dict(actual)
    if problem == 'changed_global':
        global_time['endTime'] = 975
    branch = capture.store_id_from_url(URL) if problem == 'wrong_branch' else store
    mode = 'DELIVERY' if problem == 'delivery' else 'PICKUP'
    open_store = tiny_store()['data']
    open_store.update(uuid=branch, supportedDiningModes=[
        dict(mode='PICKUP', isAvailable=problem != 'disabled', isSelected=problem != 'unselected')])
    if problem == 'native_delivery':
        open_store['supportedDiningModes'] = [dict(mode='DELIVERY', isAvailable=True, isSelected=True)]
    query = dict(queryKey=['getStoreV1', dict(storeUuid=branch, diningMode=mode, time=actual),
                           dict(diningMode=mode, deliveryTime=global_time)], data=open_store)
    initial = dict(queryKey=['getStoreV1', dict(storeUuid=store), {}],
                   data=dict(uuid=store, hours=[dict(dayRange='Thursday', sectionHours=[
                       dict(sectionTitle='Menu', startTime=900, endTime=1260)])]))
    client = Mock(route_verified=True)
    def evaluate(tab, js):
        if js == capture.BOOTSTRAP_JS:
            return [query if client._post.called else initial]
        assert js == capture.MODE_STATE_JS
        if not client._post.called:
            return dict(url=url)
        location = scheduled
        if problem == 'different_page':
            location = location.replace('st=930', 'st=900')
        if problem == 'duplicate':
            location += '&st=930'
        summary = None if (problem or '').startswith('native') else 'scheduled'
        return dict(url=location, offered=[], selected=['PICKUP'],
                    pickup_summary='estimate' if problem == 'estimate' else summary)
    client.evaluate.side_effect = evaluate
    post = Mock(return_value={'response': {'body': {'data': open_store}}})
    monkeypatch.setattr(capture, 'post_read', post)
    now = datetime(2026, 12, 31, 0, 8, tzinfo=ZoneInfo('America/Detroit'))
    def read():
        return capture.scheduled_closed_fallback(client, 'tab', url, 'pickup', Mock(), observed_at=now)
    if problem in (None, 'native'):
        context, _ = read()
        assert context['request_body']['time'] == requested
        post.assert_called_once_with(client, 'tab', 'getStoreV1', context['request_body'])
    else:
        with pytest.raises(RuntimeError):
            read()
        post.assert_not_called()
    client._post.assert_called_once_with('/tabs/tab/navigate', {'url': scheduled})


def test_failed_schedule_reports_time_disagreement_instead_of_original_controls(tmp_path, monkeypatch):
    args, _ = run_capture(tmp_path, monkeypatch)
    args.allow_closed_scheduled = True
    first = capture.ModeSelectionFailed('Uber Eats order mode did not settle to pickup')
    wanted = dict(scheduled=True, date='2026-12-31', startTime=930, endTime=960)
    second = capture.ScheduledPickupTimeMismatch('store query', wanted, {'asap': True})
    monkeypatch.setattr(capture, 'verified_context', Mock(side_effect=first))
    monkeypatch.setattr(capture, 'failed_mode_notice', Mock(return_value=None))
    monkeypatch.setattr(capture, 'scheduled_closed_fallback', Mock(side_effect=second))
    with pytest.raises(capture.ScheduledPickupTimeMismatch):
        scraper.scrape(args)
    notes = json.loads((tmp_path/'evidence/pickup/notes.json').read_text())
    assert notes['initial_mode_error'] == str(first)
    assert notes['error_type'] == 'ScheduledPickupTimeMismatch'
    assert notes['scheduled_pickup_time_mismatch'] == {
        'source': 'store query', 'requested': ['2026-12-31', 930, 960], 'observed': 'asap'}
    assert not notes['order_mode_verified']
    assert not (tmp_path/'pickup/menu.json').exists()
