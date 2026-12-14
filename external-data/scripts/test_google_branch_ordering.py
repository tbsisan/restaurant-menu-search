import pytest

import google_provider_discovery as d


ENTRY = {'id': '1', 'name': 'Tim Hortons', 'city': 'Trenton', 'street': '1816 West Rd'}
SEARCH = 'https://www.google.com/search?q=Tim+Hortons+Trenton+order+online'


def card(title, host, snippet, href='/goto?url=signed'):
    return (f'- link "{title} https://{host}" [e1]:\n    - /url: {href}\n'
            f'    - heading "{title}" [level=3]\n  - button "About this result" [e2]\n'
            f'  - text: {snippet}')


def test_powered_by_toast_with_explicit_order_link():
    snap = ('- link "Order online" [e1]:\n  - /url: https://313sliderco.com/order\n'
            '- link "Powered by Toast" [e2]:\n  - /url: https://www.toasttab.com/')
    assert d.first_party_ordering('https://313-sliderco.com/', snap) == (
        True, 'Toast', 'https://313sliderco.com/order')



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
    monkeypatch.setattr(d, 'visit_external_link', lambda tab, url: (landing, description))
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


def test_optional_merchant_asset_inspection_preserves_fallback(monkeypatch):
    def failed(*args):
        raise RuntimeError('Evaluation unavailable')
    monkeypatch.setattr(d, '_request', failed)
    assert d.Tab('tab').checkout_asset_hosts('https://merchant.example') == set()
