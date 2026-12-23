import json

import pytest

from google_maps_provider_fleet import catalog_websites
from google_maps_provider_session import d


SEARCH = 'https://www.google.com/search?q=cafe'
ENTRY = {'id': '1', 'name': 'Local Cafe', 'street': '10 Fort St', 'city': 'Trenton'}


class Tab:
    def __init__(self, routes):
        self.routes = routes
        self.loaded = []

    def load(self, url):
        self.loaded.append(url)
        self.url, self.snap = self.routes[url]

    def snapshot(self):
        return self.url, self.snap

    def current_url(self):
        return self.url


@pytest.fixture(autouse=True)
def offline(monkeypatch, tmp_path):
    monkeypatch.setattr(d, 'pause', lambda *_: None)
    monkeypatch.setattr(d, 'SNAPSHOT_DIR', tmp_path)


@pytest.mark.parametrize(('outcome', 'reason'), [
    (d.SnapshotTimeout('snapshot deadline'), 'snapshot_timeout'),
    (RuntimeError('navigation timed out'), 'browser_timeout'),
    (RuntimeError('navigation failed'), 'browser_error'),
    ((SEARCH, ''), 'remained_on_google'),
])
def test_unresolved_picker_redirect_records_reason_and_time(tmp_path, outcome, reason):
    signed = 'https://www.google.com/goto?url=opaque'
    class RedirectTab(Tab):
        def snapshot(self):
            if isinstance(outcome, Exception):
                raise outcome
            return outcome

    pending = d.GoogleOrderingLinks()
    pending.chooser([d.Link('orders.example', 'e1', signed)], SEARCH, control='Order pickup', mode='Pickup')
    pending.finish(RedirectTab({signed: (SEARCH, '')}), ENTRY, d.Record(ENTRY['name'], ENTRY['city'], 'pickup_chooser'))
    visit, = json.loads(next(tmp_path.glob('*.provider-redirects.json')).read_text())
    assert visit['landed_url'] == ''
    assert visit['failure_reason'] == reason
    assert visit['elapsed_seconds'] >= 0


def test_external_cloudflare_waits_for_verification(monkeypatch):
    home = 'https://local-cafe.example/'
    blocked = '- text: Performing security verification\n- text: Performance and Security by Cloudflare'
    class SlowTab:
        def __init__(self):
            self.responses = iter([(home, blocked), (home, blocked), (home, '- heading "Menu"')])
        def load(self, url):
            assert url == home
        def snapshot(self):
            return next(self.responses)
    monkeypatch.setattr(d.time, 'sleep', lambda _: None)
    url, snapshot = d.visit_external_link(SlowTab(), home)
    assert url == home and snapshot == '- heading "Menu"'


def test_signed_website_notice_and_relative_checkout():
    target = 'https://cafe.example/location/main/'
    signed = 'https://www.google.com/goto?url=opaque'
    notice = f'- heading "Redirect Notice"\n- link "{target}" [e1]:\n  - /url: {target}'
    site = '- link "Order online" [e2]:\n  - /url: menu?pickup=1\n- link "Powered by Owner" [e3]:\n  - /url: https://owner.com/'
    tab = Tab({signed: ('https://www.google.com/url?url=opaque', notice), target: (target, site)})
    website = d.business_website('- link "Website" [e1]:\n  - /url: /goto?url=opaque', page_url=SEARCH)
    assert d.inspect_merchant_homepage(tab, website) == (True, 'Owner', target+'menu?pickup=1')
    assert tab.loaded == [signed, target]


@pytest.mark.parametrize('field,href,vendor,dest', [
    ('Menu', '/goto?url=opaque', 'Toast', 'https://cafe.toast.site/'),
    ('Order', 'https://www.google.com/url?q=opaque', 'Clover', 'https://clover.com/online-ordering/cafe'),
])
def test_resolved_panel_link_stores_actual_branch_url(field, href, vendor, dest):
    label = 'toast.site' if vendor == 'Toast' else 'clover.com'
    snap = (f'- generic:\n  - text: "{field}:"\n  - link "{label}" [e1]:\n    - /url: {href}\n'
            '- generic:\n  - text: "Reservations:"\n  - link "toasttab.com" [e2]:\n    - /url: /goto?url=other')
    url = d.google_navigation_url(href, SEARCH)
    tab = Tab({url: (dest, '- heading "Local Cafe"')})
    links = d.GoogleOrderingLinks()
    links.panel(snap, SEARCH, ENTRY)
    rec = d.Record(name='Local Cafe', city='Trenton', result='no_chooser')
    links.finish(tab, ENTRY, rec)
    assert tab.loaded == [url]
    assert rec.pos_url == dest and rec.platforms == [vendor]
    row, = rec.provider_sources[vendor]
    assert (row['method'], row['query'], row['source_url']) == ('google_sidebar', 'cafe', SEARCH)
    assert (row['label'], row['link_url'], row['target_url']) == (label, href, dest)


@pytest.mark.parametrize('address,expected', [('10 Fort St, Trenton, MI', ['Toast']), ('20 Fort St, Trenton, MI', [])])
def test_signed_organic_order_needs_branch_evidence(address, expected):
    snap = """- 'link "Order Online | Local Cafe: Toast https://toast.app › order" [e3]':
  - /url: /goto?url=opaque
- button "About this result" [e4]"""
    links = d.GoogleOrderingLinks()
    links.panel(snap, SEARCH, ENTRY)
    tab = Tab({'https://www.google.com/goto?url=opaque': ('https://toast.app/cafe/order', address)})
    rec = d.Record(name='Local Cafe', city='Trenton', result='no_chooser')
    links.finish(tab, ENTRY, rec)
    assert rec.platforms == expected and bool(rec.pos_url) == bool(expected)
    assert list(rec.provider_sources) == expected


@pytest.mark.parametrize('path,links,expected', [
    ('/r/local-cafe', '- link "Pickup" [e1]:\n  - /url: https://toast.app/pickup', False),
    ('/r/local-cafe', '- link "Order Online" [e1]:\n  - /url: https://toast.app/r/local-cafe/order', True),
    ('/r/local-cafe/order', '', True),
])
def test_toast_local_profile_needs_branch_ordering(path, links, expected, monkeypatch):
    url = 'https://toast.app' + path
    monkeypatch.setattr(d, 'visit_external_link',
                        lambda tab, url, diagnostics: (url, '10 Fort St, Trenton, MI\n' + links))
    pending = d.GoogleOrderingLinks()
    pending.remember('Toast', url, SEARCH, verify_branch=True)
    record = d.Record(name='Local Cafe', city='Trenton', result='no_chooser')
    pending.finish(object(), ENTRY, record)
    assert ('Toast' in record.platforms) == expected


@pytest.mark.parametrize('picker,organic', [('Toast', 'Toast'), ('DoorDash', 'Caviar'), ('Grubhub', 'Seamless')])
def test_confirmed_pickup_picker_skips_organic_followup(picker, organic, monkeypatch):
    pending = d.GoogleOrderingLinks()
    pending.chooser([d.Link(picker, 'e1', 'https://example.com/picker')], SEARCH,
                    control='Order pickup', mode='Pickup')
    pending.remember(organic, 'https://example.com/organic', SEARCH, verify_branch=True)
    monkeypatch.setattr(d, 'visit_external_link', lambda *args: pytest.fail('unnecessary organic visit'))
    record = d.Record(name='Local Cafe', city='Trenton', result='pickup_chooser', platforms=[picker],
                      pos='already identified', pos_url='https://example.com/picker', pos_identified=True,
                      doordash_url='https://example.com/picker')
    pending.finish(object(), ENTRY, record)


def test_ubereats_not_accepting_orders_is_saved_as_location_status(monkeypatch, tmp_path):
    monkeypatch.setattr(d, 'SNAPSHOT_DIR', tmp_path)
    url = 'https://www.ubereats.com/store/local-cafe/123'
    monkeypatch.setattr(d, 'visit_external_link',
                        lambda tab, url, diagnostics: (url, '10 Fort St, Trenton, MI\nNot accepting orders'))
    pending = d.GoogleOrderingLinks()
    pending.remember('Uber Eats', url, SEARCH, verify_branch=True)
    pending.finish(object(), ENTRY, d.Record('Local Cafe', 'Trenton', 'no_chooser'))
    visits = json.loads(next(tmp_path.glob('*.provider-redirects.json')).read_text())
    assert visits[0]['availability'] == 'not_accepting_orders'


def test_listed_hours_support_overnight_and_unknown():
    from datetime import datetime
    hours = [{'dayOfWeek': ['Monday'], 'opens': '20:00', 'closes': '02:00'},
             {'dayOfWeek': ['Tuesday'], 'opens': '11:00', 'closes': '19:40'}]
    assert d.listed_hours_status(hours, datetime(2026, 12, 15, 1, 0)) == 'within_listed_hours'
    assert d.listed_hours_status(hours, datetime(2026, 12, 15, 12, 0)) == 'within_listed_hours'
    assert d.listed_hours_status(hours, datetime(2026, 12, 15, 3, 0)) == 'outside_listed_hours'
    assert d.listed_hours_status([], datetime(2026, 12, 15, 12, 0)) == 'unknown'


def test_known_destinations_and_challenge():
    url = '/url?q=https%3A%2F%2Ftoast.app%2Fcafe%2Forder'
    link = d.Link('Restaurant website', 'e3', url)
    rec = d.record_from_provider_links(ENTRY, [link], 'Order pickup')
    assert rec.pos == 'Toast' and rec.pos_url == 'https://toast.app/cafe/order'
    assert not d.is_google_order_redirect('https://google.com.other.example/goto?url=opaque')
    assert not d.google_navigation_url('/goto?url=opaque', 'https://other.example/')
    signed = 'https://www.google.com/goto?url=opaque'
    tab = Tab({signed: ('https://www.google.com/sorry/index', 'unusual traffic')})
    with pytest.raises(d.BotCheckError):
        d.inspect_merchant_homepage(tab, signed, 'https://cafe.example/')
    assert tab.loaded == [signed]


def test_old_job_uses_only_its_catalog_branch(tmp_path):
    catalog = tmp_path/'catalog.jsonl'
    catalog.write_text('\n'.join(json.dumps({'listing_id': n, 'name': 'Cafe', 'website': 'https://cafe.example/'+n})
                                 for n in ('north','south')))
    (tmp_path/'plan.json').write_text(json.dumps({'catalog': str(catalog)}))
    assert catalog_websites(tmp_path, [{'id': 'south'}]) == {'south': 'https://cafe.example/south'}


def test_chooser_resolves_each_url_once_and_preserves_both_controls():
    links = [d.Link('Toast Online Ordering No', 'e1', '/goto?url=vendor'),
             d.Link('DoorDash', 'e2', '/goto?url=dd')]
    rec = d.record_from_provider_links(ENTRY, links, 'Order pickup')
    pending = d.GoogleOrderingLinks()
    for control in ('Order pickup', 'Order online'):
        pending.chooser(links, SEARCH, control=control)
    tab = Tab({'https://www.google.com/goto?url=vendor': ('https://toast.app/cafe/order', ''),
               'https://www.google.com/goto?url=dd': ('https://www.doordash.com/store/cafe', '')})
    pending.finish(tab, ENTRY, rec)
    assert len(tab.loaded) == 2
    assert rec.pos_url == 'https://toast.app/cafe/order'
    assert rec.doordash_url == 'https://www.doordash.com/store/cafe'
    assert {(platform, r['control']) for platform, sources in rec.provider_sources.items() for r in sources} == {
        (platform, control) for platform in ('DoorDash', 'Toast') for control in ('Order pickup', 'Order online')}


def test_repeated_provider_has_each_verified_search_and_method():
    url = 'https://toast.app/cafe/order'
    snap = (f'- link "Local Cafe Toast" [e1]:\n  - /url: {url}\n'
            '  - heading "Local Cafe" [level=3]\n- button "About this result" [e2]')
    pending = d.GoogleOrderingLinks()
    qualified = SEARCH + '+Trenton+order&start=10'
    pending.panel(snap, SEARCH, ENTRY)
    pending.panel(snap, qualified, ENTRY)
    pending.panel(snap, qualified, ENTRY)
    viewer = 'https://www.google.com/searchviewer/example?cvd=1'
    links = [d.Link('Toast', 'e3', url)]
    pending.chooser(links, viewer, search_url=qualified, control='Order online')
    rec = d.record_from_provider_links(ENTRY, links, 'Order online')
    pending.finish(Tab({}), ENTRY, rec)
    assert list(rec.provider_sources) == rec.platforms == ['Toast']
    rows = rec.to_json()['provider_sources']['Toast']
    assert len(rows) == 3 and rec.platforms == ['Toast']
    assert {(r['query'], r['method'], r['source_url']) for r in rows} == {
        ('cafe', 'google_organic_result', SEARCH),
        ('cafe Trenton order', 'google_organic_result', qualified),
        ('cafe Trenton order', 'google_chooser', viewer)}
    assert all(r['link_url'] == url and 'target_url' not in r for r in rows)
    assert [r.get('search_url') for r in rows] == [None, None, qualified]
    assert {r['query']: r['search_page'] for r in rows} == {'cafe': 1, 'cafe Trenton order': 2}


def test_flat_receipt_loads_and_round_trips_in_grouped_format():
    from dataclasses import asdict
    flat = dict(platform='Toast', method='google_sidebar', query='cafe', source_url=SEARCH,
                search_url=SEARCH, link_url='/goto?url=opaque', label='toast.app')
    dest = 'https://toast.app/cafe/order'
    record = d.Record('Cafe', 'Trenton', 'no_chooser', platforms=['Toast'],
                      provider_observations=[flat, {**flat, 'target_url': dest}, flat])
    saved = asdict(record)  # Fleet receipt writer
    assert 'provider_observations' not in saved
    source, = saved['provider_sources']['Toast']
    assert source['target_url'] == dest and source['link_url'] == flat['link_url']
    assert 'platform' not in source and 'search_url' not in source
    assert d.Record(**saved) == d.Record(**record.to_json()) == record


def test_delivery_only_dialog_is_skipped_even_with_pickup_button_in_background():
    snap = ('- button "Pickup" [e1]\n- dialog "Order delivery" [e2]:\n'
            '  - link "DoorDash" [e3]:\n    - /url: https://doordash.com/store/cafe')
    tab = Tab({})
    tab.url, tab.snap = SEARCH, snap
    assert d.find_order_button('- button "Order delivery" [e4]') is None
    assert d.read_pickup_providers(tab)[2] == []


def test_partial_homepage_name_and_catalog_precedence():
    snap = ('- link "Reviews" [e1]:\n  - /url: https://www.yelp.com/jagged\n'
            '- link "The Jagged Fork" [e2]:\n  - /url: https://jagged.example/home')
    website = lambda catalog: d.business_website_candidate(snap, 'The Jagged Fork', page_url=SEARCH,
                                                           catalog_website=catalog)
    assert website('') == ('https://jagged.example/home', 'search_result_hostname')
    assert website('https://tjf.example') == ('https://tjf.example', 'catalog')


def test_foreign_landing_never_becomes_a_toast_store_url():
    pending = d.GoogleOrderingLinks()
    pending.remember('Toast', '/goto?url=vendor', SEARCH)
    tab = Tab({'https://www.google.com/goto?url=vendor': ('https://other.example/checkout', '')})
    rec = d.Record('Local Cafe', 'Trenton', 'no_chooser')
    pending.finish(tab, ENTRY, rec)
    assert rec.platforms == ['Toast'] and not rec.pos_url


def test_direct_reservations_and_other_branches_are_excluded():
    snap = ('- generic:\n  - text: "Reservations:"\n  - link "clover.com" [e1]:\n'
            '    - /url: https://www.clover.com/online-ordering/former-tenant')
    assert d.organic_platforms(snap, ENTRY['name']) == []
    pending = d.GoogleOrderingLinks()
    pending.panel(snap, SEARCH, ENTRY)
    assert pending.targets == {}


def test_expired_google_link_reuses_catalog_homepage():
    signed = 'https://www.google.com/goto?url=expired'
    home = 'https://cafe.example/'
    snap = '- link "Order online" [e1]:\n  - /url: https://order.toasttab.com/online/cafe'
    tab = Tab({signed: ('https://www.google.com/search', 'Expired link'), home: (home, snap)})
    assert d.inspect_merchant_homepage(tab, signed, home) == (True, 'Toast', 'https://order.toasttab.com/online/cafe')
    assert tab.loaded == [signed, home]


def test_existing_uber_visit_records_hours_conflict_without_classifying_closure(monkeypatch, tmp_path):
    url = 'https://www.ubereats.com/store/local-cafe/123'
    monkeypatch.setattr(d, 'visit_external_link',
                        lambda *args: (url, '10 Fort St, Trenton, MI\nNot accepting orders'))
    class WithHours:
        def restaurant_hours(self):
            return [{'dayOfWeek':['Monday','Tuesday','Wednesday','Thursday','Friday','Saturday','Sunday'],
                     'opens':'00:00','closes':'24:00'}]
    pending = d.GoogleOrderingLinks()
    pending.remember('Uber Eats', url, SEARCH, verify_branch=True)
    record = d.Record('Local Cafe', 'Trenton', 'no_chooser')
    pending.finish(WithHours(), ENTRY, record)
    visit, = json.loads(next(tmp_path.glob('*.provider-redirects.json')).read_text())
    assert 'operating_status' not in visit
    assert visit['availability'] == 'not_accepting_orders'
    assert visit['hours_observation']['conflict']
    assert record.result != 'temporarily_closed'
