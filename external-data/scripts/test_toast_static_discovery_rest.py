"""Optional local static-DOM fixtures; synthetic source URLs, no target navigation."""
import json

import pytest

from test_menu_browser_interactions_rest import browser, page, install
from test_toast_shared_client_rest import client_for
from toast_test_support import inventory_snapshot
import scrape_toast_menu as toast
import toast_discovery as discovery

SOURCE = 'https://fixture.example/order/menu?diningOption=takeout'


def fixture(page, *, featured_only=False):
    client, tab = client_for(page)
    snapshot = inventory_snapshot([
        {'item_id': 'one', 'section': 'Main', 'name': 'One', 'price': '$5'},
        {'item_id': 'two', 'section': 'Main', 'name': 'Two', 'price': None},
    ], SOURCE)
    group_id = snapshot['headings'][0]['section_id']
    html = '''<head><style>body{height:8000px} a{display:block;padding:20px} #later{margin-top:4000px}</style></head>
      <body><script type="application/ld+json">__JSONLD__</script>
      <h3 id="menuGroup-__GROUP__-heading">Main</h3>
      <a data-testid="add-to-cart-one"><h3 class="headerText">One</h3><span class="price">$5</span></a>
      <div id="later"></div></body>'''.replace('__JSONLD__', snapshot['jsonld'][0]).replace('__GROUP__', group_id)
    behavior = '''setTimeout(()=>{document.querySelector('#later').innerHTML=
        '__FEATURED__<a data-testid="add-to-cart-two"><h3 class="headerText">Two</h3></a>'},__DELAY__);'''
    behavior = behavior.replace('__FEATURED__', '<h3>Featured Items</h3>' if featured_only else '').replace(
        '__DELAY__', '0' if featured_only else '1200')
    install(client, tab, html, behavior)
    # about:blank cannot adopt another origin. Override only this synthetic
    # fixture's URL field; all DOM/JSON-LD extraction runs unmodified in Firefox.
    expression = toast.DISCOVERY_SNAPSHOT_JS.replace('source_url:location.href', 'source_url:'+json.dumps(SOURCE))
    return client, tab, expression


def test_static_discovery_reads_late_offscreen_cards_without_scrolling(page, tmp_path):
    client, tab, expression = fixture(page)
    entries, proof = discovery.discover_menu(client, tab, expression, tmp_path/'menu.json', SOURCE, SOURCE)
    assert {item['item_id'] for item in entries} == {'one', 'two'}
    assert all(item['section_id'] for item in entries)
    doc = {'source_url': SOURCE, 'result': entries, 'harvest': {'discovery': proof}}
    assert discovery.verified_discovery(doc)
    progress = json.loads((tmp_path/'menu.json.discovery.json').read_text())
    trace = progress['traversal']['observation_trace']
    assert any(row['extraction']['coverage']['missing_item_ids'] == ['two'] for row in trace)
    assert progress['coverage']['unpriced_item_ids'] == ['two']
    assert client.evaluate(tab, 'fixtureEvents') == []
    assert client.evaluate(tab, 'scrollY') == 0


def test_featured_card_cannot_certify_ordinary_category_coverage(page, tmp_path):
    client, tab, expression = fixture(page, featured_only=True)
    with pytest.raises(toast.InteractionError, match='missing_category_items'):
        discovery.discover_menu(client, tab, expression, tmp_path/'menu.json', SOURCE, SOURCE,
                                policy={'min_observations': 3, 'max_observations': 5})
    assert client.evaluate(tab, 'fixtureEvents') == [] and client.evaluate(tab, 'scrollY') == 0


def test_restaurant_guid_survives_hydration_without_saving_unrelated_state(page, tmp_path):
    client, tab, expression = fixture(page)
    guid = '776d1081-7709-455a-aca9-03b5008bf140'
    state = {'ROOT_QUERY': {'restaurantV2({})': {'__ref': 'Restaurant:here'},
                            'restaurants({})': [{'guid': 'nearby'}]},
             'Restaurant:here': {'__typename': 'Restaurant', 'shortUrl': 'menu', 'guid': guid,
                                 'description': 'A } inside a string'}}
    script = 'window.__OO_STATE__ = ' + json.dumps(state) + ';window.unrelated="not for the receipt";'
    client.evaluate(tab, '''(() => {
        const s = document.createElement('script');
        s.type = 'text/plain';
        s.textContent = %s;
        document.head.append(s);
    })()''' % json.dumps(script))
    _, proof = discovery.discover_menu(client, tab, expression, tmp_path/'menu.json', SOURCE, SOURCE)
    assert proof['restaurant_guid'] == guid
    saved = (tmp_path/'menu.json.discovery.json').read_text()
    assert json.loads(saved)['snapshot']['restaurants'] == [{'guid': guid, 'short_url': 'menu'}]
    assert 'not for the receipt' not in saved and 'nearby' not in saved
