"""Offline multi-menu tests. Each menu replaces the previous virtualized list."""
import json
from collections import Counter
from types import SimpleNamespace

import pytest

import scrape_ubereats_menu as scraper
import ubereats_capture as capture
from ubereats_menu_navigation import traverse_menus, menu_coverage

STORE = '92411d7f-edd4-50f5-b492-62cd698c1168'
URL = 'https://www.ubereats.com/store/fixture/' + STORE
REQUEST = {'storeUuid': STORE, 'diningMode': 'PICKUP', 'time': {'asap': True}}
CONTEXT = {'order_mode': 'pickup', 'store_uuid': STORE, 'request_body': REQUEST,
           'query_key': ['getStoreV1', REQUEST, {'diningMode': 'PICKUP'}]}


def catalog():
    # Same menu boundaries as the Great Commoner pickup response.
    store = {'title': 'Fixture', 'uuid': STORE, 'currencyCode': 'USD', 'sections': [],
             'catalogSectionsMap': {}, 'shouldRenderAllItems': True, 'catalogSectionPagingInfo': {}}
    for title, sizes in [('BRUNCH', [6, 11, 13, 4, 6, 9, 24, 11, 17, 10, 15, 7]),
                         ('BAKERY', [17, 4, 17, 3, 5, 14, 9, 6, 2, 3]),
                         ('BEVERAGES', [4, 9, 15, 13, 11, 10, 25, 9, 5])]:
        mid = title.lower()
        categories = [mid + str(i) for i in range(len(sizes))]
        store['sections'].append({'title': title, 'uuid': mid, 'subtitle': '8:00 AM – 3:00 PM',
                                  'subsectionUuids': categories})
        store['catalogSectionsMap'][mid] = []
        for sid, count in zip(categories, sizes):
            items = [{'uuid': f'{sid}-{i}', 'title': f'Item {i}', 'price': 1250,
                      'sectionUuid': mid, 'subsectionUuid': sid} for i in range(count)]
            data = {'title': {'text': sid}, 'sectionUUID': mid, 'paginationEnabled': False, 'catalogItems': items}
            store['catalogSectionsMap'][mid].append({'catalogSectionUUID': sid,
                'payload': {'type': 'standardItemsPayload', 'standardItemsPayload': data}})
    return store


class MenuPage:
    proxy = {'host': 'proxy.test', 'port': 8000, 'username': 'fixture', 'password': 'fixture'}
    route_verified = True

    def __init__(self, store, failure=None):
        self.store = store
        self.current = store['sections'][0]['uuid']
        self.open = False
        self.clicks = []
        self.scrolls = []
        self.failure = failure
        self.bottom = False

    def evaluate(self, tab, js):
        if js == scraper.JSONLD_JS:
            return []
        if js == scraper.MODAL_STATE_JS:
            return None
        if js == scraper.COOKIE_NOTICE_STATE_JS:
            return {'present': False}
        if js == scraper.SCROLL_STATE_JS:
            return {'y': 100 if self.bottom else 0, 'height': 100, 'total': 200}
        if js == capture.MODE_STATE_JS:
            switched = self.current != self.store['sections'][0]['uuid']
            return {'url': URL, 'selected': ['DELIVERY' if switched and self.failure == 'mode' else 'PICKUP']}
        if js == scraper.EXTRACT_RATINGS_JS:
            cards = [{'item_id': i['uuid'], 'name': i['title'], 'section_name': p['title']['text']}
                     for row in self.store['catalogSectionsMap'][self.current]
                     for p in [row['payload']['standardItemsPayload']] for i in p['catalogItems']]
            if self.failure == 'partial' and self.current == 'bakery':
                cards.pop()
            return cards
        if '#store-desktop-vertical-menu-nav' in js:
            _, wanted = json.JSONDecoder().raw_decode(js.split('wanted] = ', 1)[1])[0]
            if wanted and (not self.open or self.failure == 'missing'):
                return {'found': False}
            return {'found': True, 'current': self.current, 'visible': not self.bottom,
                    'direction': 'up', 'amount': 100, 'selector': wanted['uuid'] if wanted else 'picker'}
        raise AssertionError(js)

    def click(self, tab, selector):
        self.clicks.append(selector)
        if selector == 'picker':
            self.open = True
        else:
            assert self.open
            self.open = False
            if self.failure != 'stuck':
                self.current = selector

    def scroll(self, tab, amount, direction='down'):
        self.scrolls.append(direction)
        self.bottom = direction == 'down'


@pytest.fixture(autouse=True)
def no_sleep(monkeypatch):
    monkeypatch.setattr(scraper.time, 'sleep', lambda _: None)


def traverse(page, updates, budget=80):
    return traverse_menus(page, 'tab', page.store, CONTEXT, scroll_menu=scraper.scroll_until_stable,
                          dismiss=scraper.close_known_modals, max_scrolls=budget,
                          on_progress=lambda cards, progress: updates.append((cards, progress)))


def test_all_three_menus_are_walked_and_checkpointed_once():
    store = catalog()
    page = MenuPage(store)
    updates = []
    result = traverse(page, updates)
    assert page.clicks == ['picker', 'bakery', 'picker', 'beverages']
    assert Counter(c['menu_uuid'] for c in result['items']) == {'brunch': 133, 'bakery': 80, 'beverages': 101}
    sections, checks = capture.inventory(store, 'pickup')
    assert checks['complete'] and checks['loaded_categories'] == 31
    assert menu_coverage(sections, result['items'])['complete']
    assert result['scrolls'] == len(page.scrolls) and result['progress']['navigation_scrolls'] == 2
    assert [len(items) for items, p in updates if p['phase'] == 'finished'] == [314]


@pytest.mark.parametrize('failure,message', [('missing', 'missing'), ('stuck', 'did not switch'), ('mode', 'order mode')])
def test_failed_switch_preserves_prior_menu_without_acceptance(failure, message):
    updates = []
    with pytest.raises(RuntimeError, match=message):
        traverse(MenuPage(catalog(), failure), updates)
    items, progress = updates[-1]
    assert len(items) == 133 and progress['stop_reason'] == 'menu_selection_failed'


def test_wheel_budget_includes_navigation():
    page = MenuPage(catalog())
    updates = []
    with pytest.raises(RuntimeError, match='scroll limit'):
        traverse(page, updates, budget=5)
    assert len(page.scrolls) == 5
    assert updates[-1][1]['phase'] == 'finished'
    assert updates[-1][1]['stop_reason'] == 'scroll_limit_reached'


def test_shared_item_and_category_cannot_cover_an_unseen_menu():
    sections = [{'menu_uuid': mid, 'name': 'Drinks', 'items': [{'platform_item_id': 'coffee'}]}
                for mid in ['breakfast', 'lunch']]
    card = {'menu_uuid': 'breakfast', 'item_id': 'coffee', 'section_name': 'Drinks'}
    coverage = menu_coverage(sections, [card])
    assert not coverage['complete']
    assert coverage['missing_occurrences'] == [{'menu_uuid': 'lunch', 'category': 'Drinks', 'item_id': 'coffee'}]


def test_stale_card_after_menu_switch_is_not_part_of_the_new_menu():
    sections = [{'menu_uuid': mid, 'name': 'Drinks', 'items': [{'platform_item_id': item}]}
                for mid, item in [('breakfast', 'coffee'), ('lunch', 'tea')]]
    cards = [{'menu_uuid': 'breakfast', 'item_id': 'coffee', 'section_name': 'Drinks'},
             {'menu_uuid': 'lunch', 'item_id': 'tea', 'section_name': 'Drinks'}]
    coverage = menu_coverage(sections, cards + [dict(cards[0], menu_uuid='lunch')])
    assert not coverage['complete']
    assert coverage['unexpected_item_ids'] == ['coffee']


@pytest.mark.parametrize('failure', ['partial', None])
def test_only_verified_multi_menu_coverage_can_publish_inventory(tmp_path, monkeypatch, failure):
    store = catalog()
    page = MenuPage(store, failure)
    page.health = lambda: True
    page.open_tab = lambda *args: 'tab'
    page.wait = lambda *args, **kwargs: None
    page.close_tab = lambda *args: None
    monkeypatch.setattr(scraper, 'save_evidence', lambda *args: None)
    monkeypatch.setattr(scraper, 'CamoufoxRestClient', lambda *args: page)
    raw = {'response': {'body': {'data': store, 'status': 'success'}}, 'request_body': CONTEXT['request_body']}
    monkeypatch.setattr(capture, 'verified_context', lambda *args: (CONTEXT, raw))
    monkeypatch.setattr(capture, 'read_store', lambda *args: raw)
    args = SimpleNamespace(server='local', user='test', url=URL, latitude=42, longitude=-83,
                           no_options=True,
                           timezone='America/Detroit', order_mode='pickup', max_scrolls=80,
                           jsonld_output=tmp_path/'jsonld.json', ratings_output=tmp_path/'ratings.json',
                           menu_output=tmp_path/'menu.json', evidence_dir=tmp_path/'evidence')
    published = tmp_path/'pickup/menu.json'
    published.parent.mkdir()
    published.write_text('previous')
    if failure:
        with pytest.raises(RuntimeError, match='DOM/category coverage'):
            scraper.scrape(args)
    else:
        scraper.scrape(args)
    assert published.read_text() == 'previous'
    state = json.loads((tmp_path/'pickup/ubereats-harvest-state.json').read_text())
    discovery = scraper.checkpoints.read_artifact(state['latest_discovery'])
    inventory = tmp_path/'pickup/menu-inventory.json'
    if failure:
        assert not state['last_run']['menu_complete'] and 'accepted_discovery' not in state
        assert not discovery['complete'] and not inventory.exists()
        assert [row['menu_uuid'] for row in discovery['dom_coverage']['missing_occurrences']] == ['bakery']
    else:
        assert state['last_run']['menu_complete'] and discovery['complete']
        assert discovery['traversal']['progress']['observed_item_count'] == 314
        assert inventory.exists() and not state['complete']


@pytest.mark.parametrize("change", [None, "order_time", "wrong_menu", "mode", "price", "later_stall"])
def test_stall_rechecks_actual_menu_before_resuming(change, monkeypatch):
    import copy
    from menu_browser_interactions import _RELOAD_STATE_JS

    class Stuck(MenuPage):
        refreshes = 0

        def scroll(self, tab, amount, direction='down'):
            if direction == 'down' and (self.current == 'bakery' and not self.refreshes
                                         or self.current == 'beverages' and change == 'later_stall'):
                self.scrolls.append(direction)
                return
            super().scroll(tab, amount, direction)

        def evaluate(self, tab, js):
            if js == _RELOAD_STATE_JS:
                return dict(url=URL, y=0, blocked=False)
            if js == capture.MODE_STATE_JS and self.refreshes and change == 'mode':
                return dict(url=URL, selected=['DELIVERY'])
            if js == capture.BOOTSTRAP_JS:
                req = dict(REQUEST, time={'scheduled': True}) if change == 'order_time' else REQUEST
                return [dict(queryKey=['getStoreV1', req, {'diningMode':'PICKUP','deliveryTime':req['time']}],
                             data=self.store)]
            return super().evaluate(tab, js)

        def refresh(self, tab):
            self.refreshes += 1
            if change == "wrong_menu":
                self.current = "brunch"

        def wait(self, tab, timeout_ms):
            pass

    page = Stuck(catalog())
    fresh = copy.deepcopy(page.store)
    if change == "price":
        fresh['catalogSectionsMap']['bakery'][0]['payload']['standardItemsPayload']['catalogItems'][0]['price'] = 123456
    monkeypatch.setattr(capture, "read_store", lambda *a: {'response':{'body':{'data':fresh}}})
    updates = []
    if change:
        with pytest.raises(RuntimeError, match={"order_time":"order time", "wrong_menu":"active menu",
                            "mode":"order mode", "price":"inventory", "later_stall":"consuming input"}[change]):
            traverse(page, updates)
        assert updates[-1][1]["stop_reason"] != "bottom_stable"
    else:
        result = traverse(page, updates)
        assert len(result["items"]) == 314
        assert result["progress"]["menus"][1]["scroll_reload"]["scrolls"] == 3
    assert page.refreshes == 1
