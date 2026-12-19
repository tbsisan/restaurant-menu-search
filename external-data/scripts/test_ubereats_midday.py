"""Midday regressions, using synthetic pickup receipts and browser doubles."""
import json
from unittest.mock import Mock
import pytest
import requests
import scrape_ubereats_menu as scraper
import ubereats_capture as capture
from test_ubereats_capture import run_capture
from test_ubereats_menu_navigation import MenuPage, catalog, traverse, CONTEXT, URL as MENU_URL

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
