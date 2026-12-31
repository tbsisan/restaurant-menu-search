import argparse
import hashlib
import importlib.util
import json
import sys
from pathlib import Path

import pytest

import camoufox_rest_client as transport
import grubhub_order_mode as modes
import menu_harvest_orchestrator_core as core
import orchestrate_grubhub_harvests as fleet

SCRIPT = Path(__file__).resolve().parents[2] / '.agents/skills/grubhub-menu-scraper-v2/scripts/scrape_grubhub_menu.py'
spec = importlib.util.spec_from_file_location('grubhub_menu', SCRIPT)
gh = importlib.util.module_from_spec(spec)
spec.loader.exec_module(gh)


def run_fake(tmp_path, monkeypatch, max_scrolls=20, tabs=None, category='Tacos', badge=False):
    class Client:
        proxy={'host':'proxy.test','port':8000,'username':'fixture','password':'fixture'}
        calls = []
        def __init__(self, *a):pass
        def health(self):return True
        def open_tab(self,*a):return 'tab'
        def wait(self,*a,**kw):pass
        def dismiss_modal(self,*a):pass
        def screenshot(self,*a):return None
        def close_tab(self,*a):self.calls.append('close')
        def close_session(self):pass
        def scroll(self,tab,amount):self.calls.append('wheel')
        def evaluate(self,tab,js):
            step=self.calls.count('wheel')
            if js==gh.CATEGORY_TABS_JS:return tabs or ['Tacos']
            if js==gh.SCROLL_STATE_JS:return {'y':min(step*700,3500),'height':1000,'total':4500}
            if js==gh.EXTRACT_JS:
                # A long initial flatline must not stop before reaching late items.
                return [] if step<4 else [{'id':'1','name':'Taco','category_id':'t','category_name':category,
                                           'button_text':'Taco\nBest Seller\n$5.00+' if badge else '', 'price':'$5.00+'}]
            raise AssertionError(js)
    monkeypatch.setattr(gh,'CamoufoxRestClient',Client)
    monkeypatch.setattr(gh,'ROOT',tmp_path)
    monkeypatch.setattr(gh.time,'sleep',lambda _:None)
    gh.scrape(argparse.Namespace(url='https://www.grubhub.com/restaurant/test/1',sources_file=None,restaurant_slug='test',restaurant_name='Test',latitude=42,longitude=-83,timezone='America/Detroit',address='',server='http://service',user='test',max_stalls=3,max_scrolls=max_scrolls,no_options=True))
    path=tmp_path/'external-data/menu-scraping/test/menus/grubhub-menu-test.json'
    if not path.exists():path=next(path.parent.glob('raw/grubhub-candidate-*-menu.json'))
    return json.loads(path.read_text())


def test_late_items_wait_for_bottom_and_preserve_price(tmp_path,monkeypatch):
    result=run_fake(tmp_path,monkeypatch)
    assert result['extraction_notes']['complete']
    assert result['menu']['sections'][0]['items'][0]['price_text']=='$5.00+'
    assert result['extraction_notes']['options_captured'] is False


@pytest.mark.parametrize('branch', ['1','2'])
def test_grubhub_header_must_belong_to_branch_and_badge_is_not_a_score(tmp_path,monkeypatch,branch):
    tabs = {'tabs':['Tacos'], 'url':f'https://www.grubhub.com/restaurant/test/{branch}',
            'rating':{'ratingValue':'4.3', 'ratingCount':'1224', 'reviewCount':290}}
    menu = run_fake(tmp_path,monkeypatch,tabs=tabs,badge=True)
    store = menu['restaurant']
    if branch == '1':
        assert (store['rating'], store['rating_count'], store['review_count']) == (4.3, 1224, 290)
        assert store['rating_count_kind'] == 'exact' and store['rating_observed_at']
    else:
        assert 'rating' not in store
    item = menu['menu']['sections'][0]['items'][0]
    assert item['is_best_seller'] and 'like_percent' not in item and item['feedback_observed_at']


def test_capture_lock_covers_raw_and_final_menu_publication(tmp_path,monkeypatch):
    from menu_capture_storage import capture_lock, CaptureLockedError
    original_write = gh.atomic_json
    writes = []
    def locked_write(path, value):
        with pytest.raises(CaptureLockedError):
            with capture_lock(tmp_path / 'external-data/menu-scraping/test/menus/raw/grubhub-capture.lock'):
                pass
        writes.append(Path(path).name)
        return original_write(path, value)
    monkeypatch.setattr(gh, 'atomic_json', locked_write)
    run_fake(tmp_path,monkeypatch)
    assert 'grubhub-scroll-extracted-menu-raw.json' in writes
    assert 'grubhub-menu-test.json' in writes


def test_scroll_limit_is_incomplete(tmp_path,monkeypatch):
    result=run_fake(tmp_path,monkeypatch,max_scrolls=3)
    assert not result['extraction_notes']['complete']
    assert result['extraction_notes']['stop_reason']=='max_scrolls'


def test_missing_category_is_incomplete(tmp_path,monkeypatch):
    result=run_fake(tmp_path,monkeypatch,tabs=['Tacos','Drinks'])
    assert not result['extraction_notes']['complete']
    assert result['extraction_notes']['missing_categories']==['Drinks']


def test_category_whitespace_only_changes_coverage_comparison(tmp_path, monkeypatch):
    result = run_fake(tmp_path, monkeypatch, tabs=['Best Sellers', 'Dessert Cups'], category='Dessert  Cups')
    assert result['extraction_notes']['complete']
    assert result['extraction_notes']['missing_categories'] == []
    assert result['menu']['sections'][0]['name'] == 'Dessert  Cups'
    raw = tmp_path/'external-data/menu-scraping/test/menus/raw'
    history = json.loads((raw/'grubhub-discovery-history.json').read_text())
    snapshot = history['snapshots'][-1]
    assert snapshot['complete']
    assert 'missing_category_tabs' not in snapshot['warnings']
    assert history['inventories'][snapshot['inventory_id']]['categories']['t'] == 'Dessert  Cups'


def test_missing_category_diagnostic_preserves_original_tab():
    assert gh.missing_category_tabs(
        [' Dessert\u00a0Cups ', 'Dessert  Cup', 'Best   Sellers'],
        [{'category_name': 'Dessert\t Cups'}],
    ) == ['Dessert  Cup']


def test_order_controls_timeout_retains_readiness_evidence_in_batch(tmp_path, monkeypatch):
    class Client:
        def health(self): return True
        def open_tab(self, *args): return 'tab'
        def wait(self, *args, **kwargs): pass
        def close_tab(self, *args): pass
        def close_session(self): pass
        def evaluate(self, tab, js):
            assert js == modes.ORDER_MODE_STATE_JS
            return {'offered': [], 'document_state': 'complete', 'restaurant_id': '1',
                    'restaurant_requests': 1, 'last_request_mode': 'DELIVERY',
                    'menu_cards': 12, 'category_tabs': 3, 'dialog_visible': True,
                    'url': 'https://example.org/?private=1'}

    monkeypatch.setattr(gh.time, 'sleep', lambda _: None)
    args = argparse.Namespace(order_mode='pickup', timezone='America/Detroit', server='test',
                              incremental_target_fraction=.18, run_id='readiness-test')
    with pytest.raises(modes.OrderControlsTimeout, match='readiness timeout') as error:
        gh._scrape_locked(args, Client(), 'https://www.grubhub.com/restaurant/test/1', tmp_path, 42, -83)
    state = json.loads((tmp_path/'menus/raw/grubhub-harvest-state.json').read_text())
    run = state['last_run']
    assert run['run_id'] == args.run_id and run['status'] == 'order_controls_timeout'
    assert not run['menu_complete'] and not state['complete'] and not state['active_batch']
    assert run['diagnostics']['menu_cards'] == 12 and run['diagnostics']['restaurant_id'] == '1'
    assert run['diagnostics']['last_request_mode'] == 'DELIVERY'
    assert 'private' not in str(error.value) and 'url' not in run['diagnostics']


def test_category_scoped_duplicates_are_preserved():
    a={'id':'1','name':'Taco','price':'$5','category_id':'popularItems'}
    assert gh.dedupe_key(a)!=gh.dedupe_key({**a,'category_id':'regular'})


def test_scheduling_popup_waits_for_dismissal(monkeypatch):
    monkeypatch.setattr(transport,'read_proxy_environment',lambda:None)
    monkeypatch.setattr(gh.time,'sleep',lambda _:None)
    client=gh.CamoufoxRestClient('http://service','test')
    states=iter([True,True,True,False]);calls=[]
    monkeypatch.setattr(client,'evaluate',lambda *a:next(states))
    monkeypatch.setattr(client,'click',lambda tab,selector:calls.append(selector))
    assert client.dismiss_modal('tab') is True
    assert calls==['[data-testid="close-cart-edit-modal"]']


def test_stuck_scheduling_popup_stops_capture(monkeypatch):
    monkeypatch.setattr(transport,'read_proxy_environment',lambda:None)
    monkeypatch.setattr(gh.time,'sleep',lambda _:None)
    client=gh.CamoufoxRestClient('http://service','test')
    monkeypatch.setattr(client,'evaluate',lambda *a:True)
    clicks=[]
    monkeypatch.setattr(client,'click',lambda *a:clicks.append(a))
    with pytest.raises(RuntimeError,match='Scheduling popup did not close'):
        client.dismiss_modal('tab')
    assert len(clicks)==1


def test_time_chooser_and_settings_share_a_close_button(monkeypatch):
    monkeypatch.setattr(transport,'read_proxy_environment',lambda:None)
    monkeypatch.setattr(gh.time,'sleep',lambda _:None)
    client=gh.CamoufoxRestClient('http://service','test')
    moving={'view':'schedule','geometry':[796,489,44,44]}
    schedule={'view':'schedule','geometry':[796,330,44,44]}
    settings={'view':'settings','geometry':[796,324,44,44]}
    states=iter(['loading',moving,schedule,schedule,schedule,schedule,settings,settings,False])
    events=[]
    def evaluate(*args):
        events.append(next(states))
        return events[-1]
    monkeypatch.setattr(client,'evaluate',evaluate)
    monkeypatch.setattr(client,'click',lambda tab,selector:events.append(selector))
    assert client.dismiss_modal('tab')
    close='[data-testid="close-cart-edit-modal"]'
    assert events==['loading',moving,schedule,schedule,close,schedule,schedule,settings,settings,close,False]


def test_incomplete_scheduler_never_clicks_a_moving_button(monkeypatch):
    monkeypatch.setattr(transport,'read_proxy_environment',lambda:None)
    monkeypatch.setattr(gh.time,'sleep',lambda _:None)
    client=gh.CamoufoxRestClient('http://service','test')
    monkeypatch.setattr(client,'evaluate',lambda *_:'loading')
    monkeypatch.setattr(client,'click',lambda *_:pytest.fail('scheduler is loading'))
    with pytest.raises(RuntimeError,match='did not finish loading'):
        client.dismiss_modal('tab')


def test_unknown_scheduling_state_is_not_treated_as_dismissed(monkeypatch):
    monkeypatch.setattr(transport,'read_proxy_environment',lambda:None)
    client=gh.CamoufoxRestClient('http://service','test')
    monkeypatch.setattr(client,'evaluate',lambda *a:None)
    monkeypatch.setattr(client,'click',lambda *a:pytest.fail('Unknown UI must not authorize a click'))
    with pytest.raises(RuntimeError,match='Cannot inspect'):
        client.dismiss_modal('tab')


def test_not_taking_preorders_notice_modal_dismisses_cleanly(monkeypatch):
    monkeypatch.setattr(transport,'read_proxy_environment',lambda:None)
    monkeypatch.setattr(gh.time,'sleep',lambda _:None)
    client=gh.CamoufoxRestClient('http://service','test')
    notice={'view':'notice','geometry':[10,20,30,30]}
    states=iter(['loading',notice,notice,False])
    events=[]
    def evaluate(*args):
        events.append(next(states))
        return events[-1]
    monkeypatch.setattr(client,'evaluate',evaluate)
    monkeypatch.setattr(client,'click',lambda tab,selector:events.append(selector))
    assert client.dismiss_modal('tab')
    assert events==['loading',notice,notice,'[data-testid="close-cart-edit-modal"]',False]
    assert 'not taking preorders' in gh.SCHEDULE_MODAL_VISIBLE_JS


def test_option_budget_resumes_and_featured_copies_share_capture(tmp_path,monkeypatch):
    taco={'id':'1','name':'Taco','category_id':'t','category_name':'Tacos','price':'$5'}
    items=[taco,{**taco,'category_id':'popularItems','category_name':'Best Sellers'},
           {**taco,'id':'2','name':'Burrito'}]
    class Client:
        proxy={'host':'proxy.test','port':8000,'username':'fixture','password':'fixture'}
        def __init__(self,*args):pass
        def health(self):return True
        def open_tab(self,*args):return 'tab'
        def wait(self,*args,**kw):pass
        def dismiss_modal(self,*args):pass
        def screenshot(self,*args):return None
        def close_tab(self,*args):pass
        def close_session(self):pass
        def scroll(self,*args):pass
        def evaluate(self,tab,js):
            if js==gh.EXTRACT_JS:return [dict(i) for i in items]
            if js==gh.CATEGORY_TABS_JS:return ['Tacos']
            if js==gh.SCROLL_STATE_JS:return {'y':1000,'height':1000,'total':2000}
            raise AssertionError(js)
    captured=[]
    def capture(client,tab,item,raw_dir=None,expected_mode=None):
        captured.append(item['id'])
        path=Path(raw_dir)/(item['id']+'-api.json')
        body='{}';path.write_text(body)
        return {'status':'captured','option_groups':[{'group':'Protein','options':[],'free_settings':{'free_choices':1}}],
                'raw_artifact':{'path':str(path),'sha256':hashlib.sha256(body.encode()).hexdigest()},
                'item_pricing':{'price':{'amount':0,'currency':'USD'}},
                'request_context':{'locationMode':'PICKUP'},
                'scope':'all_returned_configurations','conditional_choices_explored':False,
                'option_tree_complete':True,'method':'menu_item_api'}
    monkeypatch.setattr(gh,'CamoufoxRestClient',Client)
    monkeypatch.setattr(gh,'capture_options',capture)
    monkeypatch.setattr(gh,'ROOT',tmp_path)
    monkeypatch.setattr(gh.time,'sleep',lambda _:None)
    args=argparse.Namespace(url='https://www.grubhub.com/restaurant/test/1',sources_file=None,restaurant_slug='test',restaurant_name='Test',latitude=42,longitude=-83,timezone='America/Detroit',address='',server='http://service',user='test',max_stalls=1,max_scrolls=5,no_options=False,max_option_items=1,no_resume=False)
    output=tmp_path/'external-data/menu-scraping/test/menus/grubhub-menu-test.json'
    gh.scrape(args)
    first=json.loads(output.read_text())
    assert captured==['1']
    assert first['extraction_notes']['menu_complete']
    assert not first['extraction_notes']['options_complete']
    assert not first['extraction_notes']['complete']
    assert first['extraction_notes']['option_items_pending']==1
    featured=first['menu']['sections'][1]['items'][0]
    assert featured['options_capture_status']=='captured'
    assert featured['options'][0]['group']=='Protein'
    assert featured['options'][0]['free_settings']=={'free_choices':1}
    assert featured['options_item_pricing']['price']['amount']==0
    assert featured['options_request_context']['locationMode']=='PICKUP'
    assert any(p.endswith('1-api.json') for p in first['raw_artifacts'])
    gh.scrape(args)
    second=json.loads(output.read_text())
    assert captured==['1','2']
    assert second['extraction_notes']['options_complete']
    assert second['extraction_notes']['complete']
    assert second['extraction_notes']['option_items_attempted_this_run']==1


def test_incremental_batch_survives_interruption_and_preserves_accepted_menu(tmp_path,monkeypatch):
    from grubhub_options import complete_capture
    url='https://www.grubhub.com/restaurant/test/1'
    items=[{'id':str(i),'name':f'Item {i}','category_id':'t','category_name':'Tacos','price':'$5'} for i in range(3)]
    class Client:
        proxy={'host':'proxy.test','port':8000,'username':'fixture','password':'fixture'}
        def __init__(self,*args):pass
        def health(self):return True
        def open_tab(self,*args):return 'tab'
        def wait(self,*args,**kwargs):pass
        def dismiss_modal(self,*args):pass
        def screenshot(self,*args):return None
        def close_tab(self,*args):pass
        def close_session(self):pass
        def scroll(self,*args):pass
        def evaluate(self,tab,js):
            if js==gh.EXTRACT_JS:return [dict(i) for i in items]
            if js==gh.CATEGORY_TABS_JS:return ['Tacos']
            if js==gh.SCROLL_STATE_JS:return {'y':1000,'height':1000,'total':2000}
            return False
    output=tmp_path/'capture';raw=output/'menus/raw';state_path=raw/'grubhub-harvest-state.json'
    calls=[];interrupt=[True]
    def capture(client,tab,item,raw_dir=None,expected_mode=None):
        state=json.loads((Path(raw_dir)/'grubhub-harvest-state.json').read_text())
        assert item['id'] in state['harvest']['selection']['active_batch_item_ids']
        assert expected_mode==args.order_mode
        if interrupt[0] and len(calls)==1:raise KeyboardInterrupt()
        calls.append(item['id'])
        return {'status':'captured','option_tree_complete':True,'scope':'all_returned_configurations','method':'menu_item_api','option_groups':[], 'request_context':{'locationMode':expected_mode.upper()}}
    monkeypatch.setattr(gh,'ROOT',tmp_path)
    monkeypatch.setattr(gh,'CamoufoxRestClient',Client)
    monkeypatch.setattr(gh,'capture_options',capture)
    monkeypatch.setattr(gh,'select_order_mode',lambda *args:None)
    monkeypatch.setattr(gh.time,'sleep',lambda _:None)
    args=argparse.Namespace(url=url,sources_file=None,restaurant_slug='test',restaurant_name='Test',latitude=42,longitude=-83,timezone='America/Detroit',address='',server='service',user='first-proxy',max_stalls=1,max_scrolls=5,no_options=False,max_option_items=0,no_resume=False,output_dir=output,incremental_mean_per_section=100,random_seed=4,run_id='first',order_mode='delivery',pacing='fast')
    with pytest.raises(KeyboardInterrupt):gh.scrape(args)
    first=json.loads(state_path.read_text());batch_id=first['active_batch']['batch_id']
    assert first['last_run']['new_successful']==1
    interrupt[0]=False;args.user='second-proxy';args.run_id='second';args.incremental_mean_per_section=.00001
    gh.scrape(args)
    final=json.loads(state_path.read_text())
    assert final['active_batch']['batch_id']==batch_id
    assert final['last_run']['new_successful']==2
    assert len(set(calls))==3
    assert final['complete']
    menu=output/'menus/grubhub-menu-test.json';accepted=menu.read_bytes()
    args.max_scrolls=1;args.max_stalls=2;args.run_id='partial'
    gh.scrape(args)
    assert menu.read_bytes()==accepted
    state=json.loads(state_path.read_text())
    assert not state['complete']
    assert not state['last_run']['menu_complete']
    assert state['accepted_discovery']['complete']

    # The same source/item keys in pickup must not reuse delivery's checkpoints.
    args.order_mode='pickup';args.run_id='pickup';args.max_scrolls=5;args.incremental_mean_per_section=100
    gh.scrape(args)
    pickup=output/'pickup/menus'
    pickup_state=json.loads((pickup/'raw/grubhub-harvest-state.json').read_text())
    assert pickup_state['order_mode']=='pickup'
    assert pickup_state['complete']
    assert pickup_state['last_run']['new_successful']==3
    assert len(calls)==6
    assert menu.read_bytes()==accepted
    pickup_menu=json.loads((pickup/'grubhub-menu-test.json').read_text())
    assert pickup_menu['extraction_notes']['order_mode']=='pickup'
    assert pickup_menu['extraction_notes']['order_mode_verified']


@pytest.mark.parametrize('same_store', [True, False])
def test_delivery_only_blocks_only_verified_pickup_work(tmp_path, monkeypatch, same_store):
    target = fleet.GrubhubTarget('Test', 'Detroit', 'test', 'https://www.grubhub.com/restaurant/test/1', 42, -83)
    args = fleet.parser().parse_args([])
    args.mode = 'pickup'
    args.target_json = json.dumps(target.__dict__)
    args.profile_id = ['test-profile']
    args.output = str(tmp_path / 'output')
    args.done_file = str(tmp_path / 'done.json')
    args.mean_per_section = 1
    args.pool = args.profile_map = tmp_path / 'pool'
    args.pool.write_text('{}')
    monkeypatch.setattr(fleet, 'load_export_file', lambda _: {})
    monkeypatch.setattr(fleet, 'resolve_profile', lambda *_: {
        'CAMOFOX_PROXY_HOST': 'proxy.test', 'CAMOFOX_PROXY_PORT': '8000',
        'CAMOFOX_PROXY_USERNAME': 'fixture', 'CAMOFOX_PROXY_PASSWORD': 'fixture'})
    monkeypatch.setattr(fleet, 'close_current_tab_only', lambda *_: None)
    monkeypatch.setattr(gh.time, 'sleep', lambda _: None)

    class Client:
        proxy = {'host': 'proxy.test', 'port': 8000, 'username': 'fixture', 'password': 'fixture'}
        def __init__(self, *_): pass
        def health(self): return True
        def open_tab(self, *_): return 'tab'
        def wait(self, *args, **kwargs): pass
        def close_tab(self, *_): pass
        def close_session(self): pass
        def evaluate(self, tab, expression):
            if expression == modes.ORDER_MODE_STATE_JS:
                # The page matches at selection. The redirect case changes
                # branch between that observation and final URL verification.
                return {'restaurant_id': '1', 'delivery_only': True, 'offered': [], 'last_request_mode': 'PICKUP'}
            assert expression == 'location.href'
            return target.ordering_url if same_store else 'https://www.grubhub.com/restaurant/other/2'

    def run(command, **kwargs):
        monkeypatch.setattr(sys, 'argv', command[1:])
        with pytest.raises(SystemExit) as stopped:
            gh.main()
        return argparse.Namespace(returncode=stopped.value.code)

    monkeypatch.setattr(gh, 'CamoufoxRestClient', Client)
    monkeypatch.setattr(fleet.subprocess, 'run', run)
    assert fleet.worker(args) == 2
    state = core.default_state()
    state['jobs']['job'] = {'target_key': target.key, 'mode': 'pickup', 'profile_id': 'test-profile',
                            'done_file': args.done_file}
    core.reap_jobs(state, ema_alpha=.25, max_unproductive_attempts=2)
    if same_store:
        assert not state['paused_profiles']
        assert set(state['blocked_work']) == {'1|pickup'}
        assert state['blocked_work']['1|pickup']['reason'] == 'delivery_only'
    else:
        assert not state['blocked_work']
        assert not state['paused_profiles']
        assert state['unproductive_attempts'] == {'1|pickup': 1}


def test_viewport_honors_firefox_scroll_max_y_only_when_unlocked_and_dialog_free():
    # Unlocked, dialog-free page where documentElement.scrollHeight exceeds window.scrollMaxY + innerHeight
    vp = gh.viewport_from_scroll_state({
        'y': 13934, 'height': 946, 'total': 17090,
        'max_y': 13934, 'body_overflow': 'visible', 'dialogs': 0,
    })
    assert vp.total == 13934 + 946

    # Modal-locked or dialog-open page must NEVER shrink total to fake at_bottom
    locked = gh.viewport_from_scroll_state({
        'y': 500, 'height': 946, 'total': 17090,
        'max_y': 500, 'body_overflow': 'hidden', 'dialogs': 0,
    })
    assert locked.total == 17090

    with_dialog = gh.viewport_from_scroll_state({
        'y': 500, 'height': 946, 'total': 17090,
        'max_y': 500, 'body_overflow': 'visible', 'dialogs': 1,
    })
    assert with_dialog.total == 17090


def test_stationary_wheel_scroll_uses_native_pagedown_fallback_when_unlocked(tmp_path, monkeypatch):
    class StuckWheelClient:
        proxy = {'host': 'proxy.test', 'port': 8000, 'username': 'fixture', 'password': 'fixture'}
        def __init__(self, *a):
            self.y = 0
            self.presses = []
            self.stalled_once = False
            self.inputs = []
        def health(self): return True
        def open_tab(self, *a): return 'tab'
        def wait(self, *a, **kw): pass
        def dismiss_modal(self, *a): pass
        def screenshot(self, *a): return None
        def close_tab(self, *a): pass
        def close_session(self): pass
        def scroll(self, tab, amount, direction='down'):
            self.inputs.append("wheel_" + direction)
            if self.y < 1000:
                self.y = min(1000, self.y + amount)
            elif not self.stalled_once:
                self.stalled_once = True
            else:
                self.y = min(3000, self.y + amount)
        def press(self, tab, key):
            self.presses.append(key)
            self.inputs.append("page_down")
            if key == 'PageDown':
                self.y = min(3000, self.y + 1000)
        def evaluate(self, tab, js):
            if js == gh.CATEGORY_TABS_JS: return ['Tacos']
            if js == gh.SCROLL_STATE_JS:
                return {'y': self.y, 'height': 1000, 'total': 4000,
                        'max_y': 3000, 'body_overflow': 'visible', 'dialogs': 0}
            if js == gh.EXTRACT_JS:
                items = [{'id': '1', 'name': 'Taco', 'category_id': 't', 'category_name': 'Tacos', 'price': '$5.00'}]
                if self.y == 2000:
                    items.append({**items[0], 'id': '2', 'name': 'Only visible between scrolls'})
                return items
            raise AssertionError(js)

    created = []
    def factory(*a):
        c = StuckWheelClient(*a)
        created.append(c)
        return c

    monkeypatch.setattr(gh, 'CamoufoxRestClient', factory)
    monkeypatch.setattr(gh, 'ROOT', tmp_path)
    monkeypatch.setattr(gh.time, 'sleep', lambda _: None)
    gh.scrape(argparse.Namespace(
        url='https://www.grubhub.com/restaurant/test/1', sources_file=None,
        restaurant_slug='test', restaurant_name='Test', latitude=42, longitude=-83,
        timezone='America/Detroit', address='', server='http://service', user='test',
        max_stalls=3, max_scrolls=20, no_options=True,
    ))
    out = json.loads((tmp_path / 'external-data/menu-scraping/test/menus/grubhub-menu-test.json').read_text())
    assert out['extraction_notes']['complete'] is True
    assert created[0].presses == ['PageDown']
    trace = out['extraction_notes']['traversal']['scroll_trace']
    assert [r['extraction']['scroll_input'] for r in trace] == ['none', *created[0].inputs]
    assert out['extraction_notes']['item_count'] == 2

