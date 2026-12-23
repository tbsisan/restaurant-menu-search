import json
from pathlib import Path

import pytest

import google_provider_discovery as d
from compare_discovery_providers import location_evidence


ENTRY = {'id': '1', 'name': 'Tim Hortons', 'city': 'Trenton', 'street': '1816 West Rd'}
SEARCH = 'https://www.google.com/search?q=Tim+Hortons+Trenton+order+online'


def test_quoted_locations_button_matches_only_the_addressed_airport_branch():
    snap = """- heading "Locations" [level=2]
  - generic:
    - 'button "Wahlburgers 6.2 mi · 11050 W. G. Rogell Dr. #602 · (734) 247-7678 · Doesn''t accept reservations" [f6e256]':
      - heading "Wahlburgers" [level=3]
    - link "Directions" [f6e280]:
      - /url: /maps/dir//Wahlburgers,+11050+W.+G.+Rogell+Dr.+%23602,+Detroit,+MI+48242/data=x
  - generic:
    - button "Wahlburgers 7.0 mi · L.C. Smith Terminal" [f6e295]:
      - heading "Wahlburgers" [level=3]
    - link "Directions" [f6e311]:
      - /url: /maps/dir//Wahlburgers,+L.C.+Smith+Terminal,+Detroit,+MI+48242/data=y"""
    entry = dict(name='Wahlburgers', street='11050 W. G. Rogell Dr. #602', city='Detroit', phone='+17342477678')
    buttons = d.find_buttons(snap)
    assert len(buttons) == 2 and buttons[0][0].endswith("Doesn't accept reservations")
    assert d.matching_location(entry, snap).phone == '(734) 247-7678'
    assert d.matching_location(dict(entry, street='999 Other Rd'), snap) is None


def card(title, host, snippet, href='/goto?url=signed'):
    return (f'- link "{title} https://{host}" [e1]:\n    - /url: {href}\n'
            f'    - heading "{title}" [level=3]\n  - button "About this result" [e2]\n'
            f'  - text: {snippet}')


def test_grubhub_chain_results_require_matching_store(monkeypatch, tmp_path):
    entry = {'name': 'Circle K', 'city': 'Taylor', 'street': '23890 Northline Rd'}
    search = card('Circle K Delivery in Taylor, MI', 'www.grubhub.com',
                  'Find Circle K locations.', '/goto?url=signed')
    directory = ('- link "Circle K" [e1]:\n'
                 '  - /url: https://www.grubhub.com/restaurant/circle-k-16059-southfield-rd-allen-park/1\n')
    target = 'https://www.grubhub.com/restaurant/circle-k-23890-northline-rd-taylor/2'
    monkeypatch.setattr(d, 'SNAPSHOT_DIR', tmp_path)
    for include_match in (False, True):
        listing = directory + (f'- link "Circle K" [e2]:\n  - /url: {target}\n' if include_match else '')
        monkeypatch.setattr(d, 'visit_external_link',
                            lambda tab, url, diagnostics: ('https://www.grubhub.com/food/circle_k/mi-taylor', listing))
        pending = d.GoogleOrderingLinks()
        pending.organic_results(search, SEARCH, entry, matched_listings=[])
        record = d.Record(name=entry['name'], city=entry['city'], result='no_chooser')
        pending.finish(object(), entry, record)
        assert ('Grubhub' in record.platforms) == include_match


def test_powered_by_toast_with_explicit_order_link():
    snap = ('- link "Order online" [e1]:\n  - /url: https://313sliderco.com/order\n'
            '- link "Powered by Toast" [e2]:\n  - /url: https://www.toasttab.com/')
    assert d.first_party_ordering('https://313-sliderco.com/', snap) == (
        True, 'Toast', 'https://313sliderco.com/order')


def test_search_result_cannot_borrow_address_from_quoted_next_link():
    entry = {'name': 'Nami Sushi', 'city': 'Dearborn', 'street': '720 Town Center Dr'}
    snap = ('- link "NAMI SUSHI Clover https://www.clover.com" [e1]:\n'
            '  - /url: /goto?url=first\n'
            '  - heading "NAMI SUSHI" [level=3]\n'
            '- button "About this result" [e2]\n'
            '- text: 2823 Monroe St, Dearborn, MI\n'
            '- \'link "Nami Sushi: another result" [e3]\':\n'
            '  - /url: https://example.com/other\n'
            '  - heading "Nami Sushi" [level=3]\n'
            '- button "About this result" [e4]\n'
            '- text: 720 Town Center Dr, Dearborn, MI')
    assert not d.address_matched_organic_listings(entry, snap)


def test_grubhub_reviews_result_is_not_ordering():
    snap = card('Local Cafe Reviews - 10 Fort St, Trenton', 'www.grubhub.com › restaurant › reviews',
                '10 Fort St, Trenton, MI. Explore the menu.')
    entry = {'name': 'Local Cafe', 'city': 'Trenton', 'street': '10 Fort St'}
    assert not d.organic_provider_observations(snap, entry['name'], city=entry['city'],
                                               street=entry['street'], ordering_leads=True)


def test_store_page_zip_can_corroborate_address_when_city_is_absent():
    entry = {'name': 'Wayne Family Diner', 'street': '5006 S Wayne Rd',
             'city': 'Wayne', 'address': '5006 S Wayne Rd, Wayne, MI 48184'}
    assert d.address_with_zip_matches(entry, '- text: 5006 S Wayne Rd, MI 48184-2313')
    assert not d.address_with_zip_matches(entry, '- text: 5006 S Wayne Rd, MI 48185')
    assert not d.address_with_zip_matches(entry, '- text: 5008 S Wayne Rd, MI 48184')


@pytest.mark.parametrize('listing_street, locality, merchant_slug, accepted', [
    ('7271 Dix Avenue', 'Detroit, MI 48209', 'mi-pueblo-express', True),
    ('7271 Dix Blvd', 'Detroit, MI 48209', 'mi-pueblo-express', True),
    ('7271 Dix Avenue', 'Detroit, MI', 'mi-pueblo-express', True),
    ('7271 Dix Avenue', 'Dearborn, MI 48126', 'mi-pueblo-express', False),
    ('7271 Dix Avenue', 'Detroit, MI 48217', 'mi-pueblo-express', False),
    ('7271 Dix Avenue', 'Detroit, MI 48209', 'another-restaurant', False),
    ('7273 Dix Avenue', 'Detroit, MI 48209', 'mi-pueblo-express', False),
    ('7271 Fort Avenue', 'Detroit, MI 48209', 'mi-pueblo-express', False),
])
def test_landing_address_street_type_conflict_requires_branch_evidence(
        monkeypatch, tmp_path, listing_street, locality, merchant_slug, accepted):
    entry = {'name': 'Mi Pueblo Express', 'street': '7271 Dix Street', 'city': 'Detroit',
             'address': '7271 Dix Street, Detroit, MI 48209'}
    source = card('Mi Pueblo Express (7271 Dix Avenue) - Detroit', 'www.ubereats.com', 'Order online in Detroit.')
    landing = f'https://www.ubereats.com/store/{merchant_slug}-7271-dix-avenue/Jn-myG1xQNaHp32livmH3g'
    monkeypatch.setattr(d, 'SNAPSHOT_DIR', tmp_path)
    monkeypatch.setattr(d, 'visit_external_link', lambda tab, url, diagnostics: (
        landing, f'- text: {listing_street}, {locality}'))
    pending = d.GoogleOrderingLinks()
    pending.organic_results(source, SEARCH, entry, matched_listings=[])
    record = d.Record(name=entry['name'], city=entry['city'], result='no_chooser')
    pending.finish(object(), entry, record)
    assert ('Uber Eats' in record.platforms) == accepted
    if accepted:
        evidence, = record.provider_sources['Uber Eats']
        assert evidence['identity'] == 'landing_page_address_street_type_conflict'
        assert evidence['target_url'] == landing


def test_organic_provider_card_allows_street_type_conflict_with_corroboration():
    entry = dict(ENTRY, address='1816 West Rd, Trenton, MI 48183')
    def findings(name, address):
        snap = card(f'{name} - Order pickup', 'www.doordash.com', address)
        return d.address_matched_organic_listings(entry, snap)

    assert findings('Tim Hortons', '1816 West Ave, Trenton, MI 48183')[0]['platform'] == 'DoorDash'
    assert not findings('Tim Hortons', '1816 West Ave, Trenton, MI 48188')
    assert not findings('Another Restaurant', '1816 West Ave, Trenton, MI 48183')


@pytest.mark.parametrize('provider,host', [('Grubhub', 'grubhub.com'), ('Seamless', 'seamless.com')])
def test_removed_marketplace_organic_result_is_not_credited(provider, host):
    title = f'Tim Hortons Delivery Trenton {provider}'
    unavailable = card(title, host, f'1816 West Rd, Trenton. Not available on {provider} anymore')
    available = card(title, host, '1816 West Rd, Trenton. Order pickup online.')
    for leads in (False, True):
        assert not d.organic_provider_observations(unavailable, ENTRY['name'], city=ENTRY['city'],
                                                    street=ENTRY['street'], ordering_leads=leads)
        assert d.organic_provider_observations(available, ENTRY['name'], city=ENTRY['city'],
                                                street=ENTRY['street'], ordering_leads=leads)


def test_locations_search_retains_branch_organic_sources_live_and_on_replay(tmp_path, monkeypatch):
    entry = dict(id='einstein', name='Einstein Bagels', street='5700 Mercury Drive', city='Dearborn', phone='3132719788')
    snap = (Path(__file__).parent/'fixtures/google-provider-discovery/einstein-locations.txt').read_text()
    snap = snap.replace('- link "Order" [f2e245]', '- link "Unavailable" [f2e245]')
    snap += '\n' + card('Einstein Bagels - 5700 Mercury Dr', 'grubhub.com', 'Pickup in Dearborn (313) 271-9788.')
    snap += '\n' + card('Einstein Bagels - 999 Other Rd', 'doordash.com', 'Pickup in Dearborn (313) 271-9788.', '/goto?url=other')
    snap += '\n' + card('Einstein Bagels - 5700 Mercury Dr', 'ubereats.com', 'Pickup in Dearborn (313) 555-0101.', '/goto?url=third')
    url = 'https://www.google.com/search?q=Einstein+Bagels+order'
    class Tab:
        def snapshot(self):
            return url, snap
    monkeypatch.setattr(d, 'SNAPSHOT_DIR', tmp_path)
    live = d.investigate(Tab(), entry, cached=(url, snap))
    assert live.platforms == ['Grubhub']
    assert live.provider_sources['Grubhub'][0]['identity'] == 'organic_result_street_phone'
    assert live.provider_sources['Grubhub'][0]['query'] == 'Einstein Bagels order'
    folder = tmp_path/'1-google-panel'
    folder.mkdir()
    (folder/'snapshot.txt').write_text(snap)
    (folder/'evidence.json').write_text(json.dumps({'listing_id': entry['id'], 'url': url}))
    receipt = {'listing': entry, 'surfaces': [{'label': 'Locations Order'}], 'evidence': [folder.name],
               'record': {'result': 'no_chooser', 'providers': [], 'platforms': []}}
    evidence, _, _ = location_evidence(receipt, tmp_path, {'Grubhub', 'DoorDash', 'Uber Eats'})
    assert evidence['provider'] == set(live.platforms)
    assert receipt['record']['platforms'] == []


def test_branch_heading_identifies_chain_and_survives_chooser_merge():
    snap = card('Locations / MI / Trenton / 1816 West Road', 'locations.timhortons.com',
                'Order Pickup Order Delivery')
    listings = d.address_matched_organic_listings(ENTRY, snap)
    assert [(r['platform'], r['identity']) for r in listings] == [('timhortons.com', 'organic_branch_location')]
    pending = d.GoogleOrderingLinks()
    pending.panel(snap, SEARCH, ENTRY)
    rec = d.Record(ENTRY['name'], ENTRY['city'], 'pickup_chooser', platforms=['DoorDash'])
    pending.finish(object(), ENTRY, rec)
    assert rec.platforms == ['DoorDash', 'timhortons.com']
    assert rec.provider_sources['timhortons.com'][0]['method'] == 'google_organic_result'


@pytest.mark.parametrize('title,host,body,href', [
    ('21930 Allen Rd - Woodhaven', 'locations.timhortons.com', 'Order pickup. Nearby: 1816 West Rd, Trenton', '/goto?url=a'),
    ('Tim Hortons in Trenton', 'locations.timhortons.com', 'Order pickup at 1816 West Rd, Trenton', '/goto?url=a'),
    ('1816 West Rd - Trenton', 'locations.timhortons.com', 'Opening hours. Missing: order online', '/goto?url=a'),
    ('1816 West Rd - Trenton', 'test-pages-locations.timhortons.com', 'Order pickup', '/goto?url=a'),
    ('1816 West Rd - Trenton', 'locations.timhortons.com', 'Order pickup', 'https://locations.timhortons.com/mi/woodhaven/21930-allen-rd'),
])
def test_neighbor_directory_and_missing_search_terms_do_not_identify_branch(title, host, body, href):
    snap = card(title, host, body, href)
    assert d.organic_platforms(snap, ENTRY['name'], city=ENTRY['city'], street=ENTRY['street']) == []


@pytest.mark.parametrize('href', ['/goto?url=signed', 'https://www.bringmethat.com/t/mi/trenton/48183/tim-hortons'])
@pytest.mark.parametrize('landing,description,found', [
    ('https://www.bringmethat.com/t/mi/trenton/48183/tim-hortons', '1816 West Road, Trenton, MI', True),
    ('https://www.bringmethat.com/t/mi/trenton/48183/tim-hortons', '20 Main St, Trenton. Nearby restaurants: 1816 West Rd, Trenton', False),
    ('https://www.bringmethat.com/locations/trenton', '1816 West Rd, Trenton', False),
    ('https://www.bringmethat.com/t/mi/trenton/48183/local-pizza', '1816 West Rd, Trenton', False),
])
def test_branchless_provider_lead_requires_matching_storefront(monkeypatch, tmp_path, href, landing, description, found):
    monkeypatch.setattr(d, 'SNAPSHOT_DIR', tmp_path)
    monkeypatch.setattr(d, 'visit_external_link', lambda tab, url, diagnostics: (landing, description))
    snap = card('Tim Hortons Delivery - Trenton', 'www.bringmethat.com', 'Order online in Trenton.', href)
    assert not d.organic_platforms(snap, ENTRY['name'], city=ENTRY['city'], street=ENTRY['street'])
    pending = d.GoogleOrderingLinks()
    pending.panel(snap, SEARCH, ENTRY)
    rec = d.Record(ENTRY['name'], ENTRY['city'], 'no_chooser')
    pending.finish(object(), ENTRY, rec)
    assert rec.platforms == (['BringMeThat'] if found else [])
    if found:
        evidence, = rec.provider_sources['BringMeThat']
        assert evidence.get('target_url', evidence['link_url']) == landing


def test_order_destination_identifies_vendor_before_unrelated_pos_footer():
    site = ('- link "Gift cards" [e1]:\n  - /url: https://toasttab.com/gifts/a\n'
            '- link "Order online" [e2]:\n  - /url: https://app.upserve.com/s/restaurant')
    assert d.first_party_ordering('https://restaurant.example', site) == (
        True, 'Upserve', 'https://app.upserve.com/s/restaurant')


def test_hosted_checkout_needs_merchant_and_vendor_evidence(monkeypatch):
    class Tab:
        def checkout_asset_hosts(self, url):
            return {'toast.fides-cdn.ethyca.com'}
    pending = d.GoogleOrderingLinks()
    tab = Tab()
    def visit(tab, url):
        return url, '- heading "Order online"'
    monkeypatch.setattr(d, 'visit_external_link', visit)
    assert pending.checkout_provider(tab, 'https://cafe.example', 'https://order.cafe.example') == ('', '')
    pending.chooser([d.Link('Toast', 'e1', 'https://toast.app/r/cafe')], SEARCH)
    assert pending.checkout_provider(tab, 'https://cafe.example', 'https://order.cafe.example')[0] == 'Toast'
    assert pending.checkout_provider(tab, 'https://cafe.example', 'https://order.another.example') == ('', '')


def test_merchant_and_checkout_assets_keep_one_channel():
    pending = d.GoogleOrderingLinks()
    pending.chooser([d.Link('Del Taco Ordering Channel', 'e1', '/goto?url=signed')], SEARCH)
    assert pending.checkout_provider(object(), 'https://locations.deltaco.com', 'https://order.deltaco.com/menu/123') == (
        'Del Taco Ordering Channel', 'named_merchant_checkout')
    assert pending.checkout_provider(object(), 'https://another.example', 'https://order.deltaco.com/menu/123') == ('', '')

    class Tab:
        def checkout_asset_hosts(self, url):
            return {'checkout.menufy.com'}
    assert pending.checkout_provider(Tab(), 'https://merchant.example', 'https://merchant.example/order') == (
        'Menufy', 'checkout.menufy.com')


def test_generic_upserve_link_does_not_identify_the_merchants_ordering_channel():
    snap = ('- link "Learn more" [e1]:\n  - /url: https://app.upserve.com/\n'
            '- link "Order" [e2]:\n  - /url: https://merchant.example/order')
    assert d.first_party_ordering('https://merchant.example',snap) == (True,'','https://merchant.example/order')


def test_branch_order_button_wins_over_page_shortcut_and_chain_navigation():
    landing = 'https://www.jetspizza.com/stores/mi045/'
    site = ('- link "Start Your Order" [e1]:\n  - /url: "#OrderNow"\n'
            '- link "Order Online from 29855 Ford Rd Garden City MI (store MI-045)" [e2]:\n'
            '  - /url: https://order.jetspizza.com/mi045')
    assert d.first_party_ordering(landing, site) == (True, '', 'https://order.jetspizza.com/mi045')
    texas = ('- link "ORDER TO-GO" [e1]:\n  - /url: /order\n'
             '- link "Order To-Go" [e2]:\n  - /url: /location/76-taylormi/detail/action/start-order')
    assert d.first_party_ordering('https://brand.example', texas)[2].endswith('/76-taylormi/detail/action/start-order')


def test_optional_merchant_asset_inspection_preserves_fallback(monkeypatch):
    def failed(*args):
        raise RuntimeError('Evaluation unavailable')
    monkeypatch.setattr(d, '_request', failed)
    assert d.Tab('tab').checkout_asset_hosts('https://merchant.example') == set()
