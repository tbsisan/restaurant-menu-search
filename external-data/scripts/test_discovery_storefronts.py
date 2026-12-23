from urllib.parse import urlsplit

import pytest

import google_provider_discovery as d
from discovery_storefronts import ROUTE_PROVIDERS, storefront


# Customer-facing forms from the discovery receipts, provider probes and linked
# examples in docs/ordering-provider-formats.md. Opaque IDs are shortened where allowed.
EXAMPLES = {
    'RSM Online': 'https://toarminas.online-orders.com/detroitsandwichcompany',
    'Disoo': 'https://order.disoo.com/store/88f5fb24-2d40-4ade-8fc2-08e9c8b77578',
    'Ressto': 'https://order.ressto.co/rockys-chinese-restaurant',
    'Clover': 'https://tiliani-dearborn.cloveronline.com/menu/all',
    'Uber Eats': 'https://www.order.store/store/coronados-southwest-tacos/Xd0O9phiT0Gj63du29BKow',
    'NetWaiter': 'https://matisdeli.netwaiter.com/dearborn/order/placeorder/',
    'SnappyEats': 'https://www.snappyeats.com/Order/menudetail.aspx?restaurantID=1182',
    'Allset': 'https://allsetnow.com/restaurant/fish-station-4724/',
    'EatStreet': 'https://eatstreet.com/detroit-mi/restaurants/fish-station-south-fort-st',
    'Black & Mobile': 'https://app.blackandmobile.com/marketplace/merchants/cmhcd460u00vis60a0wttj4tx',
    'Go Halal Food': 'https://gohalalfood.com/restaurant/mi/dearborn/the-great-commoner/374b906f-7c10-4bb8-ad3a-a086d5101b46',
    'SKIP': 'https://www.skipthedishes.com/stacked-pancake-and-breakfast-house-queen',
    'Cash App': 'https://cash.app/$banginburgermore/l/CALL_CAESDUxSWDg2TTNDVjdLQzQ/pickup',
    'FromTheRestaurant': 'https://fromtherestaurant.com/la-corona-mexican-food/menu/3956-Pelham-St/',
    'Dinevate US': 'https://www.onlineorderforrestaurants.com/restaurants/cml9weet90001acbk2kqovmhl/online-order/',
    'SkyTab': 'https://olo.shift4.com/42980375f069077b965b97fda83e9f42',
    'Blizzfull': 'https://sukhothai.blizzfull.com/?orderType=take-out',
    'KwickPOS': 'https://gusus.kwickmenu.com/',
    'Paytronix': 'https://captainjays.orderexperience.net/69d9473401576bb32104b948/menu',
    'Craver': 'https://densitycafe.craverapp.com:443',
    'FoodTec Solutions': 'https://tiffanyspizzaflatrock.foodtecsolutions.com/ordering/home',
    'Aloha Online Ordering': 'https://thebroadcastbooth.alohaorderonline.com/StartOrder.aspx',
    'TakeOut7': 'https://championssportsgrill.takeout7.com',
    'Touchpoint': 'https://chickenshack.touchpoint.io/home/',
    'Per Diem': 'http://amosamis.order.tryperdiem.com/?locationId=LJARQ8ZG1W8Q7',
    'Thanx': 'https://order.thanx.com/rnrsushi?location=16249',
    'TapMango': 'https://order.tapmango.com/merchant/4760f4df-7def-406b-8bde-a974fb809f89/12834',
    'Incentivio': 'https://order.incentivio.com/c/qsrestaurants/locations/bedford',
    'CAKE': 'https://orders.cake.net/11575878',
    'GloriaFood': 'https://www.restaurantlogin.com/ordering/restaurant/menu?restaurant_uid=abc',
    'OrderingHere': 'https://www.24onlinetogo.com/ordering/restaurant/menu?restaurant_uid=abc',
    'RestaurantDirect': 'https://direct.restaurant/90710',
    'SpotHopper': 'https://tmt.spotapps.co/ordering-menu?spot_id=67470&destination=order',
}
ENTRY = dict(name='Local Cafe', street='10 Fort St', city='Trenton')
GOOGLE = 'https://www.google.com/search?q=Local+Cafe'
HOME = 'https://local-cafe.example/'


def test_all_route_families_have_examples():
    assert EXAMPLES.keys() == ROUTE_PROVIDERS


def test_provider_subdomains_share_identity_and_keep_both_sources():
    checkout = EXAMPLES['Disoo']
    home = dict(method='merchant_website', label='Order', link_url=checkout)
    chooser = dict(method='google_chooser', label='disoo.com', link_url='/goto?url=opaque')
    assert d.canonical_platform(chooser['link_url'], chooser['label']) == 'Disoo'
    assert d.first_party_ordering(HOME, f'- link "Order":\n  - /url: {checkout}') == (
        True, 'Disoo', checkout)
    record = d.Record('Pita To Go', 'Lincoln Park', 'pickup_chooser',
                      platforms=['disoo.com', 'order.disoo.com'], pos='order.disoo.com',
                      pos_url=checkout, provider_sources={'disoo.com': [chooser], 'order.disoo.com': [home]})
    assert record.platforms == ['Disoo'] and record.pos_url == checkout
    assert record.provider_sources == {'Disoo': [chooser, home]}
    assert d.provider_key('order.one.example.co.uk') == 'example.co.uk'
    assert d.provider_key('order.cafe.github.io') == 'cafe.github.io'
    assert d.provider_key('bakery.github.io') == 'bakery.github.io'
    assert d.provider_key('Ordering.app') == 'Ordering.app'
    assert d.ordering_platform('https://disoo.com/about') is None


@pytest.mark.parametrize('provider,url', EXAMPLES.items())
def test_merchant_checkout_and_result_card(provider, url):
    assert storefront(url) == provider
    assert d.first_party_ordering(HOME, f'- link "Order online" [e1]:\n  - /url: {url}') == (True, provider, url)
    card = (f'- link "Local Cafe https://{urlsplit(url).hostname}" [e1]:\n  - /url: {url}\n'
            '  - heading "Local Cafe" [level=3]\n- button "About this result" [e2]\n'
            '- text: Order pickup at 10 Fort St, Trenton.')
    assert d.organic_platforms(card, ENTRY['name'], city=ENTRY['city'], street=ENTRY['street']) == [provider]
    assert not d.organic_platforms(card, 'Another Restaurant', city=ENTRY['city'], street=ENTRY['street'])


@pytest.mark.parametrize('url', [
    'https://cash.app/$banginburgermore', 'https://cash.app/cash-app/local/profiles/abc/catalog',
    'https://allsetnow.com/', 'https://www.kwickmenu.com/', 'https://api.kwickmenu.com/',
    'https://matisdeli.netwaiter.com/dearborn/', 'https://cloveronline.com/', 'https://tmt.spotapps.co/job-listings?spot_id=123',
    'https://tmt.spotapps.co/ordering-menu?spot_id=123&destination=food_menu',
    'https://order.incentivio.com/c/qsrestaurants/signup', 'https://foodbooking.com/widget/js/ewm2.js',
    'https://www.snappyeats.com/support.html', 'https://orders.cake.net/', 'https://cake.net/about',
    'https://24onlinetogo.com/ordering/restaurant/menu', 'https://fake.net/?vendor=allsetnow.com',
    'https://mallory:pw@direct.restaurant/123', 'https://gusus.kwickmenu.com.evil.example/',
])
def test_nonordering_urls_are_unattributed(url):
    assert not storefront(url)


def test_touchpoint_branch_pickup_link():
    host = 'https://chickenshack.touchpoint.io'
    pickup = host + '/map/locations/cs021~ff5907d6686f7d8267d2fd7b3f134da31'
    snap = ('- link "Order Now" [e1]:\n  - /url: javascript:;\n'
            f'- link "Order Pick-up (opens in a new tab)" [e2]:\n  - /url: {pickup}')
    assert d.first_party_ordering('https://www.chickenshack.com/locations/brownstown/', snap) == (
        True, 'Touchpoint', pickup)
    assert not storefront(host + '/map/locations')
    assert not storefront(host + '/gift')


def test_hidden_payment_route_needs_checkout_path_and_branch(monkeypatch, tmp_path):
    href = '/goto?url=opaque'
    snap = (f'- link "Local Cafe https://cash.app" [e1]:\n  - /url: {href}\n'
            '  - heading "Local Cafe" [level=3]\n- button "About this result" [e2]\n- text: 10 Fort St, Trenton')
    monkeypatch.setattr(d, 'SNAPSHOT_DIR', tmp_path)
    for dest, address, expected in [
        ('https://cash.app/$localcafe', ENTRY['street'], []),
        (EXAMPLES['Cash App'], '20 Fort St', []),
        (EXAMPLES['Cash App'], ENTRY['street'], ['Cash App']),
    ]:
        monkeypatch.setattr(d, 'visit_external_link', lambda *_: (dest, f'- heading "Local Cafe"\n- text: {address}, Trenton'))
        assert not d.organic_platforms(snap, ENTRY['name'], city=ENTRY['city'], street=ENTRY['street'])
        pending = d.GoogleOrderingLinks()
        pending.panel(snap, GOOGLE, ENTRY)
        rec = d.Record(ENTRY['name'], ENTRY['city'], 'no_chooser')
        pending.finish(object(), ENTRY, rec)
        assert rec.platforms == expected


def test_multi_branch_page_only_credits_the_matching_section():
    lines = ['- heading "Locations"']
    for street, vendor in [('20 Fort St', 'Thanx'), (ENTRY['street'], 'SnappyEats')]:
        lines.extend(['- heading "Local Cafe"', f'- text: {street}, Trenton', '- link "Order Now" [e1]:',
                      '  - /url: ' + EXAMPLES[vendor]])
    snap = '\n'.join(lines)
    scoped = d.merchant_branch_content(snap, ENTRY)
    assert d.first_party_ordering(HOME, scoped)[1] == 'SnappyEats'
    assert 'order.thanx.com' not in scoped
    assert not d.merchant_branch_content(snap, {**ENTRY, 'street':'30 Fort St'})


def test_cookie_and_website_builder_footers_do_not_identify_checkout():
    snap = ('- link "Order" [e1]:\n  - /url: /order\n- link "Powered by CookieChimp" [e2]:\n'
            '  - /url: https://cookiechimp.com/\n- link "Created with Wix" [e3]:\n  - /url: https://wix.com/')
    assert d.first_party_ordering(HOME, snap) == (True, '', HOME+'order')


def test_custom_domain_widget_without_clickable_order_link_keeps_provenance(monkeypatch):
    class Tab:
        def ordering_surfaces(self, page):
            assert page == HOME
            return [{'provider': 'Wix', 'evidence': 'wix_restaurants_order_viewer'}]
    monkeypatch.setattr(d, 'visit_external_link', lambda *_: (HOME, '- heading "Online ordering"'))
    pending = d.GoogleOrderingLinks()
    assert pending.merchant_homepage(Tab(), ENTRY, HOME, 'catalog', GOOGLE) == (True, 'Wix', HOME)
    row, = pending.observations
    assert (row['platform'], row['identity'], row['source_url']) == ('Wix', 'wix_restaurants_order_viewer', HOME)


@pytest.mark.parametrize('surface', [
    {'provider':'Olo', 'evidence':'olo_menu_app'},
    {'provider':'Olo', 'evidence':'cloudflare_denial_names_olo_whitelabel', 'checkout_access':'blocked'},
])
def test_checkout_hop_preserves_source_and_does_not_visit_other_branches(monkeypatch, surface):
    calls = []
    def visit(tab, url):
        calls.append(url)
        return url, '- link "Start my order" [e1]:\n  - /url: /order' if url == HOME else '- heading "Local Cafe"'
    class Tab:
        def ordering_surfaces(self, page):
            return [] if page == HOME else [surface]
    monkeypatch.setattr(d, 'visit_external_link', visit)
    pending = d.GoogleOrderingLinks()
    assert pending.merchant_homepage(Tab(), ENTRY, HOME, 'catalog', GOOGLE) == (True, 'Olo', HOME+'order')
    assert calls == [HOME, HOME+'order']
    assert pending.observations[0]['source_url'] == HOME+'order'
    assert pending.observations[0]['identity'] == surface['evidence']
    assert pending.observations[0].get('checkout_access') == surface.get('checkout_access')


def test_checkout_locator_does_not_credit_another_branch(monkeypatch):
    locator = HOME + 'locations'
    other = 'https://order.incentivio.com/c/bellacinos/locations/springfieldmoglenstone'
    def visit(tab, url):
        if url == HOME:
            return HOME, '- link "Order online" [e1]:\n  - /url: ' + locator
        return locator, '- heading "Springfield" [level=3]\n- link "Order" [e2]:\n  - /url: ' + other
    class Tab:
        def ordering_surfaces(self, page):
            return []
    monkeypatch.setattr(d, 'visit_external_link', visit)
    pending = d.GoogleOrderingLinks()
    _, vendor, _ = pending.merchant_homepage(Tab(), ENTRY, HOME, 'catalog', GOOGLE)
    assert vendor != 'Incentivio'
    assert all(row['platform'] != 'Incentivio' for row in pending.observations)


def test_no_panel_can_resolve_an_opaque_restaurant_checkout(monkeypatch, tmp_path):
    monkeypatch.setattr(d, 'SNAPSHOT_DIR', tmp_path)
    snap = ('- link "Local Cafe https://allsetnow.com" [e1]:\n  - /url: /goto?url=opaque\n'
            '  - heading "Local Cafe" [level=3]\n- button "About this result" [e2]')
    monkeypatch.setattr(d, 'visit_external_link', lambda *_: (
        EXAMPLES['Allset'], '- heading "Local Cafe"\n- text: 10 Fort St, Trenton'))
    record = d.verified_organic_fallback(object(), {**ENTRY, 'id':'test'}, snap, GOOGLE, [])
    assert record.platforms == ['Allset'] and record.result == 'organic_links_only'
    assert record.provider_sources['Allset'][0]['source_url'] == GOOGLE


def test_direct_payment_card_and_bare_chooser_domain_are_distinct():
    snap = ('- link "Local Cafe Cash App" [e1]:\n  - /url: https://cash.app/$localcafe\n'
            '  - heading "Local Cafe" [level=3]\n- button "About this result" [e2]\n- text: 10 Fort St, Trenton')
    assert not d.organic_platforms(snap, ENTRY['name'], city=ENTRY['city'], street=ENTRY['street'])
    assert d.canonical_platform('/goto?url=signed', 'cake.net May offer pickup') == 'CAKE'
    assert not d.ordering_platform('https://cake.net/')


def test_merchant_page_javascript_distinguishes_ordering_assets_from_marketing():
    import json
    import subprocess
    denial = {'url': HOME+'menu/local-cafe', 'title':'Attention Required! | Cloudflare',
              'h1':'Sorry, you have been blocked', 'h2':'You are unable to access whitelabel.olo.com'}
    cases = [
        ({'resources':['https://static.parastorage.com/services/wix-stores/v1/theme.js']}, []),
        ({'resources':['https://static.parastorage.com/services/restaurants-orders-ooi/1.453.0/OnlineOrdersViewerWidgetNoCss.bundle.min.js']}, ['Wix']),
        ({'resources':['https://serve-next.olo.com/_next/static/app.js'], 'url':HOME+'menu/local-cafe'}, ['Olo']),
        ({'resources':['https://serve-next.olo.com/_next/static/app.js']}, []),
        (denial, ['Olo']),
        ({**denial, 'h2':'You are unable to access whitelabel.olo.com.example.org'}, []),
        ({**denial, 'title':'Local Cafe'}, []),
        ({**denial, 'h1':'Frequently asked questions'}, []),
        ({**denial, 'url':HOME}, []),
        ({'chunk':'"orderButton":{"mode":"redirect","url":"https://order.ressto.co/rockys-chinese-restaurant"}'}, ['Ressto']),
        ({'chunk':'"tableBooking":{"mode":"redirect","url":"https://order.ressto.co/rockys-chinese-restaurant"}'}, []),
    ]
    harness = """
    const input = JSON.parse(require('fs').readFileSync(0, 'utf8'));
    const scan = eval('(' + input.script + ')');
    const reports = input.cases.map(test => {
      global.location = new URL(test.url || 'https://local-cafe.example/');
      global.document = {links: [], title:test.title, body:{innerText:''},
        querySelector: selector => selector === 'h1' && test.h1 ? {textContent:test.h1} : null,
        querySelectorAll: selector => selector === 'h2' && test.h2 ? [{textContent:test.h2}] :
          selector === 'script:not([src])' && test.chunk ?
          [{textContent:'self.__next_f.push(' + JSON.stringify([1,test.chunk]) + ')'}] : []};
      global.performance = {getEntriesByType: () => (test.resources || []).map(name => ({name}))};
      return scan(location.href).map(hit => hit.provider);
    });
    console.log(JSON.stringify(reports));
    """
    result = subprocess.run(['node', '-e', harness], check=True, capture_output=True, text=True,
                            input=json.dumps({'script':d.ordering_surface_script(), 'cases':[case for case, _ in cases]}))
    assert json.loads(result.stdout) == [expected for _, expected in cases]


def test_merchant_native_ordering_and_external_storefront_are_both_recorded(monkeypatch):
    class Tab:
        def ordering_surfaces(self, url):
            return [{'provider':'Wix', 'evidence':'wix_restaurants_order_viewer'}]
    url = EXAMPLES['EatStreet']
    monkeypatch.setattr(d, 'visit_external_link', lambda *_: (HOME, f'- link "Order online" [e1]:\n  - /url: {url}'))
    pending = d.GoogleOrderingLinks()
    assert pending.merchant_homepage(Tab(), ENTRY, HOME, 'catalog', GOOGLE) == (True, 'EatStreet', url)
    record = d.Record(ENTRY['name'], ENTRY['city'], 'no_chooser')
    pending.finish(object(), ENTRY, record)
    assert set(record.provider_sources) == {'Wix','EatStreet'}
