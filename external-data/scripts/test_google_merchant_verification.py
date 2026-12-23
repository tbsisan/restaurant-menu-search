from unittest.mock import Mock, call

import pytest

from google_maps_provider_session import DiscoverySession, d


HOME = 'https://thejaggedfork.com/'
LOCATOR = 'https://jagged-fork.curated.menu/restaurant-locator/69964ffe926819e20a30a6e7'
HEADER = f'- banner:\n  - link "Order Now" [e1]:\n    - /url: {LOCATOR}\n'
WIDGET = '''  - iframe [e3]:
    - checkbox "I'm not a robot" [e4]
    - generic: I'm not a robot
    - generic: reCAPTCHA
'''
SIGNUP = ('- generic:\n  - heading "REWARDS PROGRAM"\n  - textbox "Email *" [e2]\n'
          + WIDGET + '  - button "Submit" [e5]')


def test_public_order_link_survives_rewards_widget_in_fleet_receipt(monkeypatch):
    raw = HEADER + SIGNUP
    entry = {'name': 'The Jagged Fork', 'city': 'Dearborn Heights', 'street': '27235 Ford Rd'}
    session = object.__new__(DiscoverySession)
    session.tab, session.current = object(), entry
    session.blocked_sites, session.site_platforms = [], set()
    saved = []

    def save(stage, *, observed):
        saved.append((stage, observed))
        return observed

    session.evidence = save
    monkeypatch.setattr(d, 'visit_external_link', lambda tab, url, **kwargs: (HOME, raw))
    assert d.inspect_first_party_site(session.tab, HOME) == (True, '', LOCATOR)
    monkeypatch.setattr(d, 'inspect_first_party_site', session.inspect_first_party_site)
    record = d.Record(entry['name'], entry['city'], 'no_chooser')
    pending = d.GoogleOrderingLinks()
    session.finish_sources(entry, f'- link "Website" [e6]:\n  - /url: {HOME}',
                           'https://www.google.com/search?q=the+jagged+fork+order', record, pending)
    assert record.pos_url == LOCATOR and record.platforms == ['curated.menu']
    assert not record.pos_identified and not session.blocked_sites
    assert saved == [('first-party', (HOME, raw))]
    row, = record.provider_sources['curated.menu']
    assert (row['query'], row['method']) == ('the jagged fork order', 'merchant_website')
    assert row['source_url'] == HOME and row['link_url'] == LOCATOR and row['website_found_via'] == 'google_sidebar'


@pytest.mark.parametrize('snapshot', [
    SIGNUP,
    '- heading "Verify you are human"\n' + HEADER + SIGNUP,
    '- link "Privacy" [e1]:\n  - /url: /privacy\n' + SIGNUP,
    '- link "Menu" [e1]:\n  - /url: #\n' + SIGNUP,
])
def test_verification_screen_has_no_usable_merchant_content(snapshot):
    assert d.readable_merchant_content(HOME, snapshot) is None


def test_cloudflare_merchant_verification_is_recorded_as_blocked():
    snapshot = ('- heading "Performing security verification" [level=1]\n'
                '- text: This website uses a security service to protect against malicious bots.\n'
                '- text: Performance and Security by Cloudflare')
    assert d.is_bot_check(HOME, snapshot)
    assert d.readable_merchant_content(HOME, snapshot) is None


def test_fleet_saves_cloudflare_verification_as_incomplete_surface(monkeypatch):
    from pathlib import Path
    raw = '- text: Performing security verification\n- text: Performance and Security by Cloudflare'
    session = object.__new__(DiscoverySession)
    session.current = {'name': 'Local Cafe', 'city': 'Trenton', 'street': '10 Fort St'}
    session.job = Path('/tmp/job-123')
    session.evidence_paths = ['listing/first-party']
    session.blocked_sites = []
    session.debug_screenshot = Mock()
    session.evidence = Mock(return_value=(HOME, raw))
    monkeypatch.setattr(d, 'visit_external_link', lambda *args, **kwargs: (HOME, raw))
    assert session.inspect_first_party_site(object(), HOME) == (False, '', '')
    assert session.blocked_sites == [{'label': 'Restaurant website', 'result': 'incomplete',
                                     'reason': 'cloudflare_verification', 'requested_url': HOME,
                                     'landed_url': HOME, 'evidence': 'jobs/job-123/listing/first-party'}]


def test_named_contact_form_does_not_contribute_provider_links():
    contact = ('- form "Contact us":\n  - checkbox "I\'m not a robot"\n'
               '  - link "Order" [e3]:\n    - /url: https://toasttab.com/unrelated')
    menu = '- link "Our Menu" [e1]:\n  - /url: /menu'
    assert d.readable_merchant_content(HOME, menu + '\n' + contact) == menu
    assert d.is_bot_check('https://www.google.com/sorry/index', HEADER + SIGNUP)


def test_google_result_quoting_merchant_verification():
    url = 'https://www.google.com/search?q=Density+Desserts&start=10'
    result = ('    - link "Untitled Yummies Desserts" [e1]:\n'
              '      - /url: /goto?url=opaque\n'
              '      - heading "Untitled" [level=3]\n'
              '    - button "About this result"\n'
              '  - generic:\n'
              '    - text: "To continue, we need to verify that you are not a robot."')
    assert not d.is_bot_check(url, result)
    assert d.is_bot_check(url, result + '\n  - dialog:\n    - text: Verify you are human.')
    assert d.is_bot_check(url, '- text: Our systems have detected unusual traffic.')


def test_placeholder_order_button_does_not_hide_real_ordering_link():
    snap = '- link "Order" [e7]:\n  - /url: #\n' + HEADER + SIGNUP
    content = d.readable_merchant_content(HOME, snap)
    assert d.first_party_ordering(HOME, content) == (True, '', LOCATOR)


@pytest.mark.parametrize('catalog_matches, organic_matches', [(True, True), (False, True), (False, False)])
def test_unresolved_google_panel_checks_merchant_sites_independently(tmp_path, monkeypatch,
                                                                    catalog_matches, organic_matches):
    catalog = 'https://old-local-cafe.example/'
    organic = 'https://localcafe.example/'
    search = 'https://www.google.com/search?q=local+cafe+taylor'
    entry = {'name': 'Local Cafe', 'city': 'Taylor', 'street': '123 Main St',
             'address': '123 Main St, Taylor, MI 48180', 'website': catalog, 'id': 'cafe', 'file_key': 'cafe'}
    google = (f'- link "Local Cafe https://localcafe.example" [e1]:\n  - /url: {organic}\n'
              '  - heading "Local Cafe" [level=3]\n- button "About this result" [e2]\n'
              '- text: Read our menu and hours.')
    chow = 'https://ordering.chownow.com/order/16133/locations/22907'

    def homepage(matches, checkout):
        street = entry['street'] if matches else '125 Main St'
        return (f'- heading "Local Cafe" [level=1]\n- text: {street}, Taylor, MI 48180\n'
                f'- link "ORDER ONLINE HERE" [e3]:\n  - /url: {checkout}\n'
                '- link "ORDER PARTY TRAYS HERE" [e4]:\n'
                '  - /url: https://order.chownow.com/catering/16133/locations/22907')

    sites = {catalog: homepage(catalog_matches, chow if catalog_matches else 'https://order.toasttab.com/online/other-branch'),
             organic: homepage(organic_matches, chow)}
    visit = Mock(side_effect=lambda tab, url, **kwargs: (url, sites[url]))
    session = object.__new__(DiscoverySession)
    session.job, session.tab = tmp_path, object()
    session.search_pages = lambda *_: iter([('local cafe taylor', 1, (search, google))])

    def evidence(stage, observed):
        session.evidence_paths.append(stage)
        return observed

    session.evidence = evidence
    session.debug_screenshot = Mock()
    monkeypatch.setattr(d, 'visit_external_link', visit)
    monkeypatch.setattr(d, 'inspect_first_party_site', session.inspect_first_party_site)
    monkeypatch.setattr(d, 'SNAPSHOT_DIR', tmp_path)

    record, _ = session.investigate(entry)

    assert [args[1] for args, _ in visit.call_args_list] == ([catalog] if catalog_matches else [catalog, organic])
    if catalog_matches or organic_matches:
        assert record.result == 'merchant_website_only'
        assert record.platforms == ['ChowNow'] and record.pos_url == chow
        source, = record.provider_sources['ChowNow']
        assert source['branch_identity'] == 'merchant_website_address'
        assert source['website_found_via'] == ('catalog' if catalog_matches else 'google_organic_result')
    else:
        assert record.result == 'resolution_failed' and not record.platforms


def test_homepage_directions_corroborate_branch_with_misspelled_street():
    entry = {'name': 'Fresh Subs Dearborn', 'street': '22905 Michigan Ave', 'city': 'Dearborn',
             'address': '22905 Michigan Ave, Dearborn, MI 48124', 'point': [42.3027001, -83.2576466]}
    page = ('- link "22905 Michingan Ave Dearborn, MI 48124" [e1]:\n'
            '  - /url: https://maps.google.com/?daddr=42.3027067%2C-83.2576467')
    home = 'https://www.freshsubsdearborn.com/'
    assert d.merchant_branch_identity(entry, home, page) == 'merchant_website_directions'
    assert not d.merchant_branch_identity(entry, home, page.replace('42.3027067', '42.309'))
    assert not d.merchant_branch_identity(entry, 'https://another-sandwich-shop.example/', page)


@pytest.mark.parametrize('host,navigation_times_out', [
    ('halftimebar.shop', False), ('sinlimitetaqueria.shop', True)])
def test_parked_website_timeout_preserves_google_result(tmp_path, monkeypatch, host, navigation_times_out):
    entry = {'id': host, 'name': 'Local Cafe', 'city': 'Taylor', 'street': '123 Main St', 'file_key': host}
    search = 'https://www.google.com/search?q=local+cafe+taylor'
    signed = 'https://www.google.com/goto?url=merchant'
    vendor = 'https://www.google.com/goto?url=provider'
    hosted = 'https://order.toasttab.com/online/local-cafe'
    panel = (f'- link "Website" [e1]:\n  - /url: {signed}\n'
             f'- link "Local Cafe Taylor Toast https://order.toasttab.com › online" [e2]:\n  - /url: {vendor}\n'
             '- button "About this result" [e3]\n- text: 123 Main St, Taylor, MI')
    session = object.__new__(DiscoverySession)
    session.job, session.tab, session.client = tmp_path, Mock(tab_id='t'), Mock()
    session.client.evaluate.return_value = ''
    session.tab.current_url.return_value = 'https://' + host
    if navigation_times_out:
        session.tab.load.side_effect = [None, RuntimeError('navigate timed out after reaching destination')]
    # The resolver refresh and the ordering-row hydration both happen on Google.
    session.tab.snapshot.side_effect = [(search, panel), (search, panel), (hosted, 'Local Cafe'),
                                        d.SnapshotTimeout('first'), d.SnapshotTimeout('second')]
    # The search/pagination path is tested separately from downstream website timeouts.
    session.search_pages = lambda *_: iter([('local cafe taylor', 1, (search, panel))])
    monkeypatch.setattr(d, 'restaurant_matches_target', lambda *_: True)
    monkeypatch.setattr(d, 'pause', lambda *_: None)
    monkeypatch.setattr(d, 'inspect_first_party_site', session.inspect_first_party_site)

    def google_evidence(_):
        assert not session.tab.load.called  # No attempt to snapshot the wedged page as a Google result.
        return search, panel

    monkeypatch.setattr(d, 'snapshot', google_evidence)
    record, surfaces = session.investigate(entry)
    assert record.result == 'no_chooser' and record.platforms == ['Toast']
    assert record.provider_sources['Toast'][0]['source_url'] == search
    assert record.pos_url == hosted
    assert 'website timed out' in record.note
    assert surfaces[0]['query'] == 'local cafe taylor' and surfaces[0]['result'] == 'captured'
    assert surfaces[1:] == [{'label': 'Restaurant website', 'result': 'incomplete', 'reason': 'snapshot_timeout',
                         'requested_url': signed, 'landed_url': 'https://' + host, 'snapshot_attempts': 2}]
    assert all((tmp_path/path/'evidence.json').exists() for path in session.evidence_paths)
    assert session.tab.load.call_args_list == [call(vendor), call(signed)]
    assert session.tab.snapshot.call_count == 5


def test_merchant_snapshot_retry_can_recover(monkeypatch):
    session = object.__new__(DiscoverySession)
    session.current = {'name': 'Local Cafe', 'street': '123 Main St', 'city': 'Taylor'}
    session.tab = Mock()
    session.tab.current_url.return_value = HOME
    session.tab.snapshot.side_effect = [d.SnapshotTimeout('first'), (HOME, HEADER)]
    session.site_platforms = set()
    session.evidence = lambda stage, observed: observed
    monkeypatch.setattr(d, 'pause', lambda *_: None)
    assert session.inspect_first_party_site(session.tab, HOME) == (True, '', LOCATOR)
    session.tab.load.assert_called_once_with(HOME)


@pytest.mark.parametrize('url,error', [('https://www.google.com/goto?url=opaque', d.SnapshotTimeout),
                                       ('https://www.google.com/sorry/index', d.BotCheckError),
                                       (HOME, d.CamofoxDown)])
def test_website_failure_keeps_google_and_transport_errors_actionable(monkeypatch, url, error):
    session = object.__new__(DiscoverySession)
    session.incomplete_websites = []
    session.tab = Mock()
    session.tab.current_url.return_value = url
    session.tab.snapshot.side_effect = d.CamofoxDown() if error is d.CamofoxDown else d.SnapshotTimeout()
    session.require_manual_check = Mock(side_effect=d.BotCheckError('verification'))
    monkeypatch.setattr(d, 'pause', lambda *_: None)
    with pytest.raises(error):
        session.inspect_first_party_site(session.tab, HOME)
    assert session.incomplete_websites == [] and session.tab.snapshot.call_count == 1
