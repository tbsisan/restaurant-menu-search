"""One-product worker with real parsers/storage and a synthetic browser.

Positive fulfillment controls are synthetic, not claimed as live Slice evidence.
The native item dialog and state-script suffix come from saved browser artifacts.
"""
import copy
from datetime import datetime, timezone
import hashlib
import json
from pathlib import Path
import shutil
import subprocess

from bs4 import BeautifulSoup
import pytest
import requests

from menu_capture_storage import atomic_json, capture_lock, read_artifact, CheckpointError, CaptureLockedError
from menu_browser_interactions import InteractionError
from slice_contract import SliceContractError
from slice_browser import (STATE_JS, OPEN, PICKUP, SAVE, EDIT, SliceBrowser, SliceBrowserError,
                           BrowserRequestError, observation, context_from_state, validate_native_item)
from slice_capture_storage import validate_capture, read
from slice_data import parse_catalog, parse_options
import scrape_slice_menu as worker

FIX = Path(__file__).parent / 'fixtures/slice-core-v3'
NEW = Path(__file__).parent / 'fixtures/slice-worker'
HTML = (FIX/'catalog-document.html').read_text()
NATIVE = (NEW/'cheese-dialog.html').read_text()
URL = 'https://slicelife.com/restaurants/mi/southgate/48195/andy-s-pizza-subs-southgate/menu'
SLUG = 'mi/southgate/48195/andy-s-pizza-subs-southgate'
PROXY = {'host': 'fixture', 'port': 8000, 'username': 'fixture', 'password': 'fixture'}


def now(): return datetime.now(timezone.utc).isoformat()


@pytest.fixture(autouse=True)
def no_wait(monkeypatch): monkeypatch.setattr('time.sleep', lambda _: None)


def args(tmp_path, *extra):
    return worker.parser().parse_args([URL, str(tmp_path/'capture.json'), '--expected-shop-id', '42848',
        '--item-id', '1000310047', '--request-delay', '0', '0', '--retry-delay', '0', '0', *extra])


class Browser:
    """Synthetic controls execute the real worker's request/state transitions."""
    def __init__(self, *, closed=False, fail=None):
        self.proxy = PROXY
        self.user_id = 'synthetic-fixture-profile'
        self.route_verified = False
        self.egress_evidence = None
        self.closed, self.fail = closed, fail
        self.preferences = self.pickup = self.committed = self.item_open = False
        self.open_calls, self.close_calls, self.session_closes = [], [], 0
        self.clicks, self.requests = [], []
        self.native_html = NATIVE

    def health(self): return True

    def open_tab(self, *values):
        self.open_calls.append(values)
        self.route_verified = True
        self.egress_evidence = {'verified': True, 'method': 'browser_ip_echo_vs_direct',
            'browser_sha256': hashlib.sha256(b'fixture-proxy').hexdigest(),
            'direct_sha256': hashlib.sha256(b'fixture-direct').hexdigest(), 'verified_at': now()}
        return 'owned-tab'

    def state(self):
        return {'url': URL, 'observed_at': now(), 'shop_id': '42848', 'web_slug': SLUG,
            'timezone': 'America/New_York', 'restaurant_name': "Andy's Pizza & Subs",
            'address': '13280 Northline Rd, Southgate, MI 48195', 'shop_open_for_pickup': not self.closed,
            'dialog_labels': ['Delivery Preferences'] if self.preferences else ['Cheese Pizza'] if self.item_open else [],
            'preferences_open': self.preferences, 'pickup_selected': self.pickup,
            'when_text': 'When ASAP' if self.pickup and not self.closed else 'When Pick a time',
            'save_ready': self.preferences and self.pickup and not self.closed,
            'initial_prompt': not self.committed, 'edit_visible': self.committed,
            'committed_text': 'Pickup • ASAP (20–30 min)' if self.committed else '',
            'cookie_accept': False, 'challenge': False}

    def click(self, tab, selector):
        self.clicks.append(selector)
        if selector in (OPEN, EDIT): self.preferences = True
        elif selector == PICKUP: self.pickup = True
        elif selector == SAVE:
            assert self.pickup and self.preferences
            self.committed, self.preferences = True, False
        elif 'Delivery Preferences' in selector and 'Close dialog' in selector: self.preferences = False
        elif selector.startswith('[data-type="menu-product-card"]'): self.item_open = True
        elif 'Cheese Pizza' in selector and 'Close dialog' in selector: self.item_open = False
        else: raise AssertionError('Unexpected native input: ' + selector)

    def evaluate(self, tab, expression, **kwargs):
        if expression == STATE_JS: return self.state()
        if expression == 'document.documentElement.outerHTML': return HTML
        if expression == 'location.href': return URL
        if expression == 'document.body.innerText': return 'Synthetic fixture menu'
        if expression.startswith('!!document.querySelector'): return self.item_open
        if expression.startswith('document.querySelector('): return self.native_html if self.item_open else ''
        assert expression.startswith('(async args =>'), expression[:80]
        params = json.JSONDecoder().raw_decode(expression[expression.rfind('})(')+3:])[0]
        self.requests.append(params)
        before = self.state()
        if self.fail:
            result = self.fail(params, self)
            if result is not None: return result
        return {'requested_url': params['url'], 'url': params['url'], 'status': 200,
            'content_type': 'application/json' if params['api'] else 'text/html',
            'retry_after': None, 'body': (FIX/'cheese-options.json').read_text() if params['api'] else HTML,
            'context_before': before, 'context_after': self.state()}

    def screenshot(self, tab): return b'synthetic-fixture-screenshot'
    def close_tab(self, tab): self.close_calls.append(tab)
    def close_session(self): self.session_closes += 1


def test_one_product_worker_publishes_only_validated_partial_and_cleans_owned_resources(tmp_path):
    browser = Browser()
    captured = worker.scrape(args(tmp_path), browser)
    output = worker.pickup_path(tmp_path/'capture.json')
    assert output.exists() and captured['status'] == 'partial' and captured['complete'] is False
    assert captured['order_mode'] == 'pickup' and captured['order_mode_verified'] is True
    assert captured['validation']['fulfillment_verified'] is True
    assert len(captured['result']) == 176
    assert sum(p['options_captured'] for p in captured['result']) == 1
    assert len(next(p for p in captured['result'] if p['options_captured'])['variants']) == 4
    assert captured['completion']['pending_products'] == 175 and captured['completion']['batch_complete'] is True
    assert not captured['completion']['menu_complete'] and not captured['completion']['restaurant_complete']
    assert captured['native_check'] == {'variant_id': '1000456657', 'choices_checked': 29}
    assert validate_capture(captured, run_id=captured['capture_run']['run_id'])['captured_products'] == 1
    assert [r['api'] for r in browser.requests] == [False, True]
    assert browser.clicks[:3] == [OPEN, PICKUP, SAVE]
    assert browser.close_calls == ['owned-tab'] and browser.session_closes == 1
    assert not browser.item_open and not browser.preferences
    checkpoint = json.loads(Path(str(output)+'.checkpoint.json').read_text())
    assert checkpoint['status'] == 'partial' and len(checkpoint['entries']) == 1
    assert read(checkpoint['captures'][0], captured['capture_run']['run_id']) == captured


def test_unproxied_capture_is_refused_before_browser_even_for_one_product(tmp_path):
    browser = Browser(); browser.proxy = None
    with pytest.raises(SliceContractError, match='proxy_configuration_required'):
        worker.scrape(args(tmp_path), browser)
    assert not browser.open_calls and not browser.requests


def test_old_route_flag_without_current_egress_proof_is_not_sufficient(tmp_path):
    browser = Browser()
    def unverified(*_): browser.route_verified = True; return 'owned-tab'
    browser.open_tab = unverified
    with pytest.raises(SliceContractError, match='proxy_egress_unverified'):
        worker.scrape(args(tmp_path), browser)
    assert browser.close_calls == ['owned-tab'] and not browser.requests


def test_closed_pickup_stops_without_scheduling_or_price_requests(tmp_path):
    browser = Browser(closed=True)
    with pytest.raises(SliceContractError, match='unsupported_schedule'):
        worker.scrape(args(tmp_path), browser)
    assert not browser.clicks and not browser.requests
    output = worker.pickup_path(tmp_path/'capture.json')
    assert not output.exists()
    report = json.loads(Path(str(output)+'.attempts.json').read_text())
    assert report['status'] == 'failed' and report['diagnostic']['kind'] == 'fulfillment_unverified'
    assert report['failure_evidence']['state']['sha256']


def test_actual_closed_browser_fixture_is_not_an_asap_capture(tmp_path):
    browser = Browser()
    browser.state = lambda: json.loads((NEW/'closed-state.json').read_text())
    with pytest.raises(SliceContractError, match='unsupported_schedule'):
        worker.scrape(args(tmp_path), browser)
    assert not browser.requests and not browser.clicks


def test_pickup_draft_requiring_a_time_cannot_be_saved_as_asap(tmp_path):
    browser = Browser(); original = browser.state
    def state():
        value = original()
        value['when_text'] = 'When Pick a time'
        return value
    browser.state = state
    with pytest.raises(SliceContractError, match='unsupported_schedule'):
        worker.scrape(args(tmp_path), browser)
    assert SAVE not in browser.clicks and not browser.preferences and not browser.requests


def test_saving_a_draft_does_not_count_if_committed_control_still_says_delivery(tmp_path):
    browser = Browser(); original = browser.state
    def state():
        value = original()
        if browser.committed: value['committed_text'] = 'Delivery • ASAP (20–30 min)'
        return value
    browser.state = state
    with pytest.raises(SliceContractError, match='pickup_context_unverified'):
        worker.scrape(args(tmp_path), browser)
    assert browser.clicks.count(SAVE) == 1 and not browser.requests


def test_nonofficial_backend_never_navigates(tmp_path):
    browser = Browser(); browser.health = lambda: False
    with pytest.raises(SliceContractError, match='official_backend_unavailable'):
        worker.scrape(args(tmp_path), browser)
    assert not browser.open_calls


def test_shared_retry_is_checkpointed_before_recovery_and_only_repeats_get(tmp_path):
    output = worker.pickup_path(tmp_path/'capture.json')
    def fail(params, browser):
        if params['api']:
            attempts = sum(p['api'] for p in browser.requests)
            if attempts == 1: raise requests.Timeout('private transport details')
            work = json.loads(Path(str(output)+'.checkpoint.json').read_text())
            record = next(s for s in reversed(work['stages']) if s['phase'] == 'options_get')
            assert record['attempts'][0]['retry_planned'] is True
            assert record['attempts'][0]['retry_delay_s'] == 0
    browser = Browser(fail=fail)
    assert worker.scrape(args(tmp_path), browser)['status'] == 'partial'
    assert sum(p['api'] for p in browser.requests) == 2
    assert browser.clicks.count(PICKUP) == browser.clicks.count(SAVE) == 1
    assert 'private transport details' not in Path(str(output)+'.checkpoint.json').read_text()


@pytest.mark.parametrize('status', [403, 429])
def test_denied_and_rate_limited_responses_are_preserved_without_retry(tmp_path, status):
    def fail(params, browser):
        if params['api']:
            return {'url': params['url'], 'requested_url': params['url'], 'status': status,
                    'retry_after': '120', 'body': 'rejected response', 'context_before': browser.state(), 'context_after': browser.state()}
    browser = Browser(fail=fail)
    with pytest.raises(BrowserRequestError): worker.scrape(args(tmp_path), browser)
    assert sum(p['api'] for p in browser.requests) == 1
    output = worker.pickup_path(tmp_path/'capture.json')
    assert not output.exists()
    report = json.loads(Path(str(output)+'.attempts.json').read_text())
    ref = report['diagnostic']['artifact']
    assert read(ref, report['run_id'])['body'] == 'rejected response'
    assert report['diagnostic']['retryable'] is False


def test_changed_context_stops_recovery_without_replaying_mode_selection(tmp_path):
    def fail(params, browser):
        if params['api']:
            browser.committed = False
            raise requests.Timeout('fixture')
    browser = Browser(fail=fail)
    with pytest.raises(SliceContractError): worker.scrape(args(tmp_path), browser)
    assert sum(p['api'] for p in browser.requests) == 1
    assert browser.clicks.count(SAVE) == 1


def test_native_input_timeout_is_not_reported_as_proxy_failure_or_repeated(tmp_path):
    browser = Browser()
    def click(tab, selector):
        browser.clicks.append(selector)
        response = requests.Response(); response.status_code = 504
        raise requests.HTTPError(response=response)
    browser.click = click
    with pytest.raises(InteractionError): worker.scrape(args(tmp_path), browser)
    report = json.loads(Path(str(worker.pickup_path(tmp_path/'capture.json'))+'.attempts.json').read_text())
    assert report['diagnostic']['kind'] == 'interaction_unverified'
    assert len(browser.clicks) == 1 and not browser.requests


@pytest.mark.parametrize('bad', ['delivery', 'scheduled', 'missing_flag'])
def test_committed_document_mode_conflict_stops_before_option_requests(tmp_path, bad):
    soup = BeautifulSoup(HTML, 'html.parser');script = soup.select_one('#state')
    state = json.JSONDecoder().raw_decode(script.get_text().split('window.__SLICE_REDUX_STATE__=',1)[1].lstrip())[0]
    confirmed = state['order']['current']['fulfilment']['options']['confirmed']
    confirmed.update(initialState=False, forDelivery=bad=='delivery', forLater=bad=='scheduled')
    if bad == 'missing_flag': confirmed.pop('forDelivery')
    script.string = 'window.__SLICE_REDUX_STATE__=' + json.dumps(state) + ';'
    html = str(soup)
    def fail(params, browser):
        if not params['api']:
            return {'url': params['url'], 'requested_url': params['url'], 'status':200, 'content_type':'text/html',
                    'body':html, 'context_before':browser.state(), 'context_after':browser.state()}
    browser = Browser(fail=fail)
    with pytest.raises(SliceContractError): worker.scrape(args(tmp_path), browser)
    assert not any(p['api'] for p in browser.requests)


def test_native_mismatch_does_not_publish_and_dialog_is_closed(tmp_path):
    browser = Browser(); browser.native_html = NATIVE.replace('Extra Cheese', 'A different topping')
    with pytest.raises(SliceContractError, match='native_item_not_ready_or_mismatched'):
        worker.scrape(args(tmp_path), browser)
    assert not browser.item_open and not worker.pickup_path(tmp_path/'capture.json').exists()


def test_interruption_preserves_checkpoint_and_previous_success_is_not_new_attempt_success(tmp_path):
    captured = worker.scrape(args(tmp_path), Browser())
    output = worker.pickup_path(tmp_path/'capture.json'); original = output.read_bytes()
    def interrupt(params, browser):
        if not params['api']: raise KeyboardInterrupt  # Successful options are now excluded from fresh work.
    browser = Browser(fail=interrupt)
    with pytest.raises(KeyboardInterrupt): worker.scrape(args(tmp_path), browser)
    assert output.read_bytes() == original
    report = json.loads(Path(str(output)+'.attempts.json').read_text())
    assert report['status'] == 'interrupted' and report['run_id'] != captured['capture_run']['run_id']
    assert 'capture' not in report
    work = json.loads(Path(str(output)+'.checkpoint.json').read_text())
    assert any(e.get('receipt') == captured['detail_receipt'] for e in work['entries'].values())
    assert work['stages'][-1]['status'] == 'interrupted'
    assert browser.close_calls == ['owned-tab']


@pytest.mark.parametrize('damage', ['json', 'wrong_identity', 'missing_checkpoint'])
def test_damaged_or_mismatched_work_is_not_reset_or_overwritten(tmp_path, damage):
    output = worker.pickup_path(tmp_path/'capture.json'); output.parent.mkdir(parents=True)
    path = Path(str(output)+'.checkpoint.json')
    if damage == 'json': path.write_text('{broken')
    if damage == 'wrong_identity': atomic_json(path, {'schema_version': 1, 'platform': 'other'})
    if damage == 'missing_checkpoint': atomic_json(output, {'platform': 'slice', 'source_url': URL, 'order_mode': 'pickup'})
    target = output if damage == 'missing_checkpoint' else path
    before = target.read_bytes(); browser = Browser()
    with pytest.raises(CheckpointError): worker.scrape(args(tmp_path), browser)
    assert target.read_bytes() == before and not browser.open_calls


def test_live_output_lock_prevents_second_worker_before_navigation(tmp_path):
    output = worker.pickup_path(tmp_path/'capture.json'); browser = Browser()
    with capture_lock(str(output)+'.lock'):
        with pytest.raises(CaptureLockedError): worker.scrape(args(tmp_path), browser)
    assert not browser.open_calls


def test_explicit_scheduler_profile_closes_only_owned_tab(tmp_path):
    browser = Browser()
    worker.scrape(args(tmp_path, '--user', 'scheduler-owned'), browser)
    assert browser.close_calls == ['owned-tab'] and browser.session_closes == 0


@pytest.mark.parametrize('field', ['complete', 'price', 'batch_id', 'run_id'])
def test_capture_header_and_normalization_cannot_be_faked_by_saved_flags(tmp_path, field):
    capture = worker.scrape(args(tmp_path), Browser())
    changed = copy.deepcopy(capture)
    if field == 'complete': changed['complete'] = True
    if field == 'price': changed['result'][0]['price_cents'] += 1
    if field == 'batch_id': changed['detail_batch']['batch_id'] = 'old-run'
    if field == 'run_id': changed['capture_run']['run_id'] = 'another-run'
    with pytest.raises(SliceContractError): validate_capture(changed)


def test_changed_raw_artifact_never_validates(tmp_path):
    capture = worker.scrape(args(tmp_path), Browser())
    Path(capture['evidence']['catalog']['path']).write_text('damaged evidence')
    with pytest.raises(ValueError, match='hash mismatch'): validate_capture(capture)


def test_rejected_option_payload_is_linked_from_attempt_diagnostic(tmp_path):
    def fail(params, browser):
        if params['api']:
            return {'requested_url':params['url'],'url':params['url'],'status':200,'content_type':'application/json',
                    'body':'{"unexpected":"shape"}', 'context_before':browser.state(), 'context_after':browser.state()}
    with pytest.raises(SliceContractError): worker.scrape(args(tmp_path), Browser(fail=fail))
    report = json.loads(Path(str(worker.pickup_path(tmp_path/'capture.json'))+'.attempts.json').read_text())
    assert read(report['diagnostic']['artifact'], report['run_id'])['body'] == '{"unexpected":"shape"}'


def test_observation_requires_native_commit_not_highlighted_draft(tmp_path):
    browser = Browser(); browser.preferences = browser.pickup = True
    from slice_browser import context_from_state
    state = browser.state()
    with pytest.raises(SliceContractError, match='pickup_context_unverified'):
        observation(context_from_state(state), state)


def test_request_allowlist_rejects_unknown_host_before_fetch():
    browser = Browser(); browser.committed = True
    from slice_browser import context_from_state
    from menu_capture_control import Pacing
    helper = SliceBrowser(browser, 'tab', lambda *_: {}, Pacing({'request': 0}))
    helper.context = context_from_state(browser.state())
    with pytest.raises(SliceContractError, match='request_url_not_allowed'):
        helper.get('bad', 'https://evil.example/product-types?id=1', api=True)
    assert not browser.requests


def test_original_served_state_suffix_is_supported_without_executing_statements():
    soup = BeautifulSoup(HTML, 'html.parser')
    script = soup.select_one('#state')
    script.string = script.get_text().strip().removesuffix(';') + (NEW/'catalog-state-suffix.txt').read_text()
    assert parse_catalog(str(soup), URL)['inventory']['products'] == 176
    script.string = script.get_text() + 'execute_arbitrary_code();'
    with pytest.raises(SliceContractError, match='unsupported_embedded_state'): parse_catalog(str(soup), URL)


def test_browser_identity_reader_handles_real_trailing_assignments():
    node = shutil.which('node')
    if node is None: pytest.skip('Node required for isolated offline JavaScript regression')
    source = BeautifulSoup(HTML, 'html.parser').select_one('#state').get_text().strip().removesuffix(';') + (NEW/'catalog-state-suffix.txt').read_text()
    javascript = r'''const fs=require('fs'),vm=require('vm');const input=JSON.parse(fs.readFileSync(0,'utf8'));
      const document={body:{innerText:'Menu'},querySelector:s=>s==='script#state'?{textContent:input.source}:null,querySelectorAll:()=>[]};
      const result=vm.runInNewContext(input.expression,{document,location:{pathname:input.path,href:input.url},Date});
      process.stdout.write(JSON.stringify(result));'''
    completed = subprocess.run([node, '-e', javascript], input=json.dumps({'expression': STATE_JS, 'source': source,
        'path': '/restaurants/'+SLUG+'/menu', 'url': URL}), text=True, capture_output=True, check=True, timeout=10)
    state = json.loads(completed.stdout)
    assert state['shop_id'] == '42848' and state['web_slug'] == SLUG
    assert state['timezone'] == 'America/New_York'


def test_observed_asap_controls_and_one_size_dialog_are_validated():
    state = json.loads((NEW/'asap-state.json').read_text())
    scope = context_from_state(state)
    assert observation(scope, state)['selected_mode'] == 'pickup'
    product = json.loads((NEW/'joe-product.json').read_text())
    detailed = parse_options((NEW/'joe-options.json').read_bytes(), product, '24773')
    assert validate_native_item({'html': (NEW/'joe-dialog.html').read_text(), 'product_id': product['item_id'],
        'context_before': state, 'context_after': state}, detailed, scope) == {
        'variant_id': '1000419321', 'choices_checked': 13}
    cart = BeautifulSoup((NEW/'pickup-controls.html').read_text(), 'html.parser')
    assert cart.select_one('button[aria-label="Edit delivery/pickup information"]').get_text() == 'Edit'
    assert cart.select_one('[data-name="pickup-title-name"]').get_text() == 'Pickup'
    assert cart.select_one('[data-name="pickup-date-time"]').get_text() == 'ASAP'


def test_browser_reader_uses_save_text_content_and_committed_cart_not_edit_text():
    node = shutil.which('node')
    if node is None: pytest.skip('Node required for isolated offline JavaScript regression')
    source = BeautifulSoup(HTML, 'html.parser').select_one('#state').get_text()
    javascript = r'''const fs=require('fs'),vm=require('vm');const input=JSON.parse(fs.readFileSync(0,'utf8'));
      const visible={getBoundingClientRect:()=>({height:20})};
      const cart={innerText:'Pickup\nASAP\nEdit'};
      const edit={...visible,innerText:'Edit',closest:s=>s==='[data-name="cart.deliveryInfo.address.pickup"]'?cart:null};
      const save={...visible,innerText:'SAVE',textContent:'Save',disabled:false,getAttribute:()=>null};
      const modal={...visible,querySelector:s=>s==='[data-name="select_Pickup"]'?{getAttribute:()=> 'true'}:
        s==='[data-name="when-info"]'?{innerText:'ASAP (15 - 30 min)'}:null,querySelectorAll:()=>[save]};
      const document={body:{innerText:'Menu'},querySelector:s=>s==='script#state'?{textContent:input.source}:
        s==='[role="dialog"][aria-label="Delivery Preferences"]'?modal:
        s==='button[aria-label="Edit delivery/pickup information"]'?edit:null,querySelectorAll:()=>[]};
      const result=vm.runInNewContext(input.expression,{document,getComputedStyle:()=>({visibility:'visible'}),
        location:{pathname:input.path,href:input.url},Date});process.stdout.write(JSON.stringify(result));'''
    completed = subprocess.run([node, '-e', javascript], input=json.dumps({'source': source, 'expression': STATE_JS,
        'path': '/restaurants/'+SLUG+'/menu', 'url': URL}), text=True, capture_output=True, check=True, timeout=10)
    state = json.loads(completed.stdout)
    assert state['save_ready'] is True and state['committed_text'] == 'Pickup\nASAP\nEdit'


def test_item_window_that_opens_after_ten_seconds_is_accepted(monkeypatch):
    import json, types
    import menu_browser_interactions as interactions
    import slice_browser
    clock = [0.]
    monkeypatch.setattr(interactions, 'time', types.SimpleNamespace(
        monotonic=lambda: clock[0], sleep=lambda s: clock.__setitem__(0, clock[0] + s)))
    monkeypatch.setattr(slice_browser, 'validate_native_dialog', lambda html, product: None)
    monkeypatch.setattr(slice_browser, 'dismiss_blockers', lambda *a, **k: None)
    def window_opening_at(seconds):
        client = types.SimpleNamespace(evaluate=lambda tab, js:
            clock[0] >= seconds if js.startswith('!!') else '<div role="dialog"></div>')
        return types.SimpleNamespace(client=client, tab='tab', checked_state=lambda: {},
            click=lambda selector: None, save=lambda label, packet: 'saved')
    product = {'name': 'Test item', 'item_id': '1'}
    packet, reference = slice_browser.SliceBrowser.native_item(window_opening_at(14), product)
    assert packet['product_id'] == '1' and reference == 'saved'
    clock[0] = 0.
    with pytest.raises(slice_browser.SliceBrowserError, match='native_item_did_not_open'):
        slice_browser.SliceBrowser.native_item(window_opening_at(45), product)
