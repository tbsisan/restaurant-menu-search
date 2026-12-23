from copy import deepcopy
from pathlib import Path
from types import SimpleNamespace
import pytest
from dinevate_contract import *
from dinevate_data import *
from dinevate_browser import DinevateBrowser
import dinevate_lifecycle as life
from scrape_dinevate_menu import scrape, classify
from test_dinevate_contract import URL

F = Path(__file__).with_name('fixtures') / 'dinevate'


def native():
    hours = {d: {'open': '00:00', 'close': '23:59', 'isClosed': False, 'is24Hours': True}
             for d in ('monday', 'tuesday', 'wednesday', 'thursday', 'friday', 'saturday', 'sunday')}
    return {'url': URL, 'observed_at': now(), 'runtime_verified': True,
        'restaurant_id': restaurant_id(URL), 'prop_restaurant_id': restaurant_id(URL),
        'restaurant': {'id': restaurant_id(URL), 'timezone': 'America/New_York', 'hours': hours,
                       'ordering': {'pickup': {'enabled': True, 'isAvailableHoursSameAsRestaurant':True}, 'status': {'enabled': True}}},
        'fulfillment': {'type': 'PICKUP', 'timeType': 'ASAP', 'day': None, 'hour': None},
        'mode_label': 'Pickup', 'cookie': False, 'closed': False, 'dialogs': []}


class Client:
    proxy = {'host': 'proxy', 'port': '1', 'username': 'unused', 'password': 'unused'}
    route_verified = True
    egress_evidence = {'verified': True}
    def health(self): return True
    def open_tab(self, *args): return 'tab'
    def close_tab(self, *args, **kw): self.closed = True
    def close_session(self, *args, **kw): self.cleaned = True
    def screenshot(self, *args): return b'fixture-not-real-png'


class Browser(DinevateBrowser):
    def prepare(self): return self.state()
    def state(self): return native()
    def get(self, kind):
        self.requests += 1
        body = (F / ('catalog.html' if kind == 'catalog' else 'availability.json')).read_text()
        if kind == 'catalog':
            # A clearly synthetic always-open context keeps lifecycle tests
            # independent of the live restaurant's actual local closing time.
            g = document_graph(body, URL)
            g['restaurant']['hours'] = native()['restaurant']['hours']
            g['restaurant']['ordering']['pickup'].pop('availableHours', None)
            body = '<script>self.__next_f.push(' + json.dumps([1, 'a:' + json.dumps(g) + '\n']) + ')</script>'
        url = URL if kind == 'catalog' else URL.split('/restaurants/', 1)[0] + '/api/restaurants/' + restaurant_id(URL) + '/menu-availability/'
        p = {'requested_url': url, 'url': url, 'method': 'GET', 'status': 200,
             'content_type': 'text/html' if kind == 'catalog' else 'application/json',
             'body': body, 'started_at': now(), 'finished_at': now()}
        self.last_reference = self.save('source-' + kind, p)
        self.last_response = p
        return p


def args(tmp_path, **kw):
    d = dict(url=URL, output=tmp_path / 'pickup.json', user='fixture', server='http://localhost:9377',
             order_mode='pickup', pickup_at=None, run_id=None, max_age_hours=24,
             max_source_requests=8, max_request_attempts=2, request_delay=(0, 0), retry_delay=(0, 0),
             expected_restaurant_id=restaurant_id(URL), validation_control=None, force_refresh=False)
    return SimpleNamespace(**{**d, **kw})


def test_small_bulk_worker_and_manifest(tmp_path):
    a = args(tmp_path); c = Client()
    cap = scrape(a, c, browser_class=Browser)
    assert c.cleaned and c.closed and cap['status'] == 'partial'
    assert cap['completion']['inventory_products'] == 73 and cap['completion']['successful'] == 73
    assert cap['completion']['availability_only_items'] == 2
    result = life.validate_publication(cap)
    assert len(result['supported_ids']) == 73
    attempt = strict_json(Path(str(a.output) + '.attempts.json').read_text())
    assert attempt['source_requests'] == 2
    raw = strict_json(Path(attempt['capture']['path']).read_text())
    assert raw['kind'] == 'dinevate_publication_manifest' and 'items' not in raw
    assert life.read(attempt['capture']) == cap
    hist = strict_json(Path(str(a.output) + '.discovery-history.json').read_text())
    assert len(hist['inventories']) == 1
    assert all(not row['absence_supported'] for row in hist['snapshots'])


@pytest.mark.parametrize('mutation', [
    {'runtime_verified': False}, {'mode_label': 'Delivery'}, {'restaurant_id': 'foreign'},
    {'prop_restaurant_id': 'foreign'}, {'cookie': True}, {'dialogs': ['unknown']},
    {'fulfillment': {'type': 'PICKUP', 'timeType': 'SCHEDULED', 'day': 'tomorrow', 'hour': '11:00'}},
])
def test_native_facts_override_accepted_boolean(tmp_path, mutation):
    cap = scrape(args(tmp_path), Client(), browser_class=Browser)
    store = life.Store(tmp_path / 'changed.json', 'changed')
    receipt = life.read(cap['receipt']); acq = life.read(receipt['acquisition'])
    bad = life.read(acq['before']); bad['native'].update(mutation)
    acq['before'] = store.save('native-bad', bad)
    receipt['acquisition'] = store.save('acq-bad', acq)
    ref = store.save('receipt-bad', receipt)
    with pytest.raises(DinevateError):
        life.receipt(ref, cap['context'])


def test_expiry_and_damaged_original_evidence(tmp_path):
    cap = scrape(args(tmp_path), Client(), browser_class=Browser)
    stamp = life.receipt(cap['receipt'], cap['context'])['acquired_at']
    with pytest.raises(DinevateError, match='expired'):
        life.receipt(cap['receipt'], cap['context'], clock=instant(stamp) + timedelta(hours=25))
    a = life.read(life.read(cap['receipt'])['acquisition']); document = life.read(a['document'])
    wrapper = strict_json(Path(a['document']['path']).read_text())
    Path(wrapper['source_body']['path']).write_text('damaged')
    with pytest.raises(DinevateError, match='damaged'):
        life.validate_publication(cap)


def test_native_unverified_attempt_preserves_failure_and_cleanup(tmp_path):
    class Bad(Browser):
        def state(self):
            s = native(); s['fulfillment']['type'] = 'DELIVERY'; return s
    a = args(tmp_path); c = Client()
    with pytest.raises(DinevateError, match='fulfillment'):
        scrape(a, c, browser_class=Bad)
    assert c.cleaned
    attempt = strict_json(Path(str(a.output) + '.attempts.json').read_text())
    assert attempt['status'] == 'failed' and attempt['diagnostic']['kind'] == 'fulfillment_unverified'


def test_open_hours_is_conservative_at_closed_and_special_dates():
    c = {'source_url': URL, 'restaurant_id': restaurant_id(URL), 'timezone': 'America/New_York'}
    s = native(); assert native_accepted(s, c)
    s['restaurant']['hours']['specialHours'] = [{'date': 'future-unverified'}]
    assert not native_accepted(s, c)
    s = native(); s['restaurant']['ordering']['status']['enabled'] = False
    assert not native_accepted(s, c)


@pytest.mark.parametrize('front', ['location', 'cookie'])
def test_preparation_dismisses_frontmost_known_blocker(front):
    class NativeClient:
        def __init__(self): self.location = self.cookie = True; self.actions = []
        def evaluate(self, tab, js):
            s = native()
            s['restaurant']['address'] = {'street':'Street','city':'City','state':'State','zip':'Zip'}
            s.update(dialogs=(['Select a Location'] if self.location else []) + (['Cookie'] if self.cookie else []),
                     cookie=self.cookie, cookie_actionable=not self.location or front=='cookie',
                     location_buttons=[{'label':'Choose location: Street, City, State, Zip','actionable':not self.cookie or front=='location'}])
            return s
        def click(self, tab, selector):
            assert 'Save Changes' not in selector
            self.actions.append(selector)
            if 'Choose location' in selector:
                assert not self.cookie or front=='location'
                self.location = False
            else:
                assert not self.location or front=='cookie'
                self.cookie = False
    c = NativeClient(); b = DinevateBrowser(c, 'tab', URL)
    assert b.prepare()['dialogs'] == []
    assert len(c.actions) == 2
    assert ('Choose location' in c.actions[0]) == (front=='location')


def test_bulk_receipt_reuse_makes_no_new_requests_or_fake_observation_windows(tmp_path):
    a = args(tmp_path); first = scrape(a, Client(), browser_class=Browser)
    history_path = Path(str(a.output) + '.discovery-history.json')
    history = history_path.read_bytes()
    class NoFetch(Browser):
        def get(self, kind): raise AssertionError('Compatible bulk capture must reuse the complete pair')
    second = scrape(args(tmp_path, user='second-profile'), Client(), browser_class=NoFetch)
    assert second['receipt'] == first['receipt'] and second['new_successful'] == 0
    assert second['source_reused'] and second['receipt_reused']
    assert history_path.read_bytes() == history
    assert life.receipt(second['receipt'], second['context'])['acquired_at'] == life.receipt(first['receipt'], first['context'])['acquired_at']
    assert len(list((tmp_path / 'pickup-raw/bodies').glob('*'))) == 2


def test_acquired_pair_survives_interruption_before_receipt_validation(tmp_path, monkeypatch):
    original = life.receipt
    def interrupt(*args, **kw): raise KeyboardInterrupt()
    monkeypatch.setattr(life, 'receipt', interrupt)
    a = args(tmp_path)
    with pytest.raises(KeyboardInterrupt): scrape(a, Client(), browser_class=Browser)
    work = strict_json(Path(str(a.output) + '.checkpoint.json').read_text())
    assert work['acquisition'] and not work.get('receipt')
    monkeypatch.setattr(life, 'receipt', original)
    class NoFetch(Browser):
        def get(self, kind): raise AssertionError('Acquired graph and overlay should resume as one pair')
    second = scrape(a, Client(), browser_class=NoFetch)
    assert second['source_reused'] and not second['receipt_reused']
    assert life.read(second['receipt'])['acquisition'] == work['acquisition']


def test_short_original_policy_cannot_be_extended_by_a_larger_reader_cap(tmp_path):
    cap = scrape(args(tmp_path, max_age_hours=1/60), Client(), browser_class=Browser)
    acquired = life.receipt(cap['receipt'], cap['context'])['acquired_at']
    with pytest.raises(DinevateError, match='expired'):
        life.receipt(cap['receipt'], cap['context'], age=24, clock=instant(acquired) + timedelta(seconds=61))


@pytest.mark.parametrize('location', [True, False])
def test_pointer_timeout_fallback_activates_only_exact_native_button(location):
    import requests
    label = 'Choose location: Street, City, State, Zip'
    class NativeClient:
        def __init__(self): self.keys = []; self.focused = False
        def _post(self, path, body):
            assert body['timeout'] == 5000
            r = requests.Response(); r.status_code = 504
            raise requests.HTTPError(response=r)
        def evaluate(self, tab, js):
            if js == __import__('dinevate_browser').STATE:
                s = native(); s.update(cookie=not location, dialogs=['Select a Location'] if location else ['Cookie'])
                return s
            return {'tag': 'BUTTON', 'label': label if self.focused and location else None,
                    'text': 'Necessary only' if self.focused and not location else 'Unrelated button'}
        def press(self, tab, key): self.keys.append(key); self.focused = True
    c = NativeClient(); b = DinevateBrowser(c, 'tab', URL); b.pacing.sleep = lambda _: 0
    b.click_blocker('tab', 'button[aria-label=' + json.dumps(label) + ']' if location else 'button:text-is("Necessary only")')
    assert c.keys == ['Tab', 'Enter']


def test_uncertain_pointer_success_is_inspected_without_duplicate_activation():
    import requests
    class NativeClient:
        def _post(self, *a, **kw):
            r = requests.Response(); r.status_code = 504
            raise requests.HTTPError(response=r)
        def evaluate(self, tab, js): return native()
        def press(self, *a): raise AssertionError('Already absent blocker must not be activated again')
    b = DinevateBrowser(NativeClient(), 'tab', URL)
    b.click_blocker('tab', 'button:text-is("Necessary only")')


def test_expired_newer_prices_cannot_resurrect_an_older_bulk_snapshot(tmp_path, monkeypatch):
    class PriceBrowser(Browser):
        price = 100
        def get(self, kind):
            p = super().get(kind)
            if kind == 'catalog':
                g = document_graph(p['body'], URL)
                g['menus'][0]['sections'][0]['items'][0]['price'] = self.price / 100
                p['body'] = '<script>self.__next_f.push(' + json.dumps([1, 'a:' + json.dumps(g) + '\n']) + ')</script>'
                self.last_reference = self.save('changed-source', p)
            return p
    old = scrape(args(tmp_path), Client(), browser_class=PriceBrowser)
    PriceBrowser.price = 200
    recent = scrape(args(tmp_path, force_refresh=True, max_age_hours=1/60), Client(), browser_class=PriceBrowser)
    import dinevate_contract
    real_datetime = dinevate_contract.datetime
    class Later(real_datetime):
        @classmethod
        def now(cls, tz=None): return real_datetime.now(tz) + timedelta(seconds=61)
    monkeypatch.setattr(dinevate_contract, 'datetime', Later)
    current = scrape(args(tmp_path), Client(), browser_class=PriceBrowser)
    assert current['items'][0]['price_cents'] == 200
    assert current['receipt'] not in (old['receipt'], recent['receipt'])
    attempt = strict_json(Path(str(tmp_path / 'pickup.json') + '.attempts.json').read_text())
    assert attempt['source_requests'] == 2


def test_labelled_maintenance_preserves_fresh_old_capture_and_target_failure(tmp_path):
    a = args(tmp_path); cap = scrape(a, Client(), browser_class=Browser)
    original = a.output.read_bytes()
    control = tmp_path / 'control.json'
    control.write_text(json.dumps({'schema_version':1,'scope':'dinevate_bounded_lifecycle','maintenance_once':True}))
    with pytest.raises(DinevateError, match='maintenance'):
        scrape(args(tmp_path, validation_control=control, force_refresh=True), Client(), browser_class=Browser)
    assert a.output.read_bytes() == original
    attempt = strict_json(Path(str(a.output) + '.attempts.json').read_text())
    assert attempt['diagnostic']['kind'] == 'unsupported_source'
    assert life.validate_publication(cap)
    event = strict_json(control.read_text())['events'][0]
    assert event['kind'] == 'labelled_maintenance_clone'
    assert life.read(event['original'])['status'] == 200
