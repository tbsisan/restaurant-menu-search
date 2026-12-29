"""Mode, identity, inventory, option-tree and publication contracts."""
import argparse
import copy
import json
from pathlib import Path
from unittest.mock import Mock

import pytest

import ubereats_capture as cap
import scrape_ubereats_menu as uber

FIX = Path(__file__).parent/'fixtures'
URL = 'https://www.ubereats.com/store/camino-real-mexican-grill-wyandotte/QXhsSH0yVSeESCNVX6sQDQ'


def fixture(slug='camino'):
    return saved_payload('ubereats-catalog', slug)


def saved_payload(folder, name):
    if not (FIX / folder).exists():
        pytest.skip(f'Local {folder} snapshots are unavailable')
    return json.loads((FIX / folder / (name + '.json')).read_text())


@pytest.fixture(autouse=True)
def no_wait(monkeypatch):
    monkeypatch.setattr(cap.time, 'sleep', lambda _: None)


@pytest.mark.parametrize('mode', ['pickup', 'delivery'])
def test_native_mode_selection_switches_once_and_settles(mode):
    state = {'selected': ['DELIVERY' if mode == 'pickup' else 'PICKUP'], 'offered': ['DELIVERY', 'PICKUP']}
    c = Mock(); c.evaluate.side_effect = lambda tab,js: dict(state) if js==cap.MODE_STATE_JS else {'found':True,'visible':True}
    c.click.side_effect = lambda *a: state.update(selected=[mode.upper()])
    dismiss = Mock()
    assert cap.select_mode(c, 'tab', mode, dismiss)['selected'] == [mode.upper()]
    c.click.assert_called_once_with('tab', '[data-testid="modality-option-'+mode.upper()+'"]')
    assert dismiss.call_count >= 5


def test_unavailable_mode_fails_without_clicking():
    c = Mock(); c.evaluate.return_value = {'selected': ['DELIVERY'], 'offered': ['DELIVERY']}
    with pytest.raises(RuntimeError, match='did not settle'):
        cap.select_mode(c, 'tab', 'pickup', lambda *a: None)
    c.click.assert_not_called()


def test_store_uuid_is_bound_to_requested_url():
    assert cap.store_id_from_url(URL) == fixture()['data']['uuid']
    with pytest.raises(ValueError):cap.store_id_from_url('https://other.test/store/a/id')
    assert cap.mode_path('run/menu.json','pickup') != cap.mode_path('run/menu.json','delivery')


def test_bootstrap_rejects_stale_mode_and_time():
    q = fixture(); identity = q['data']['uuid']
    assert cap.bootstrap_context([q], identity, 'pickup')['request_body']['diningMode'] == 'PICKUP'
    with pytest.raises(RuntimeError, match='mismatch'):
        cap.bootstrap_context([q], identity, 'delivery')
    q['queryKey'][2]['diningMode'] = 'DELIVERY'
    with pytest.raises(RuntimeError, match='disagree'):
        cap.bootstrap_context([q], identity, 'pickup')
    q = fixture();q['queryKey'][2]['deliveryTime'] = {'asap': False, 'scheduledAt': 123}
    with pytest.raises(RuntimeError, match='times disagree'):
        cap.bootstrap_context([q], identity, 'pickup')


def test_store_response_identity_and_live_ui_mode_checked(monkeypatch):
    q = fixture();ctx = cap.bootstrap_context([q],q['data']['uuid'],'pickup')
    c = Mock();c.evaluate.return_value = {'selected':['DELIVERY']}
    post = Mock();monkeypatch.setattr(cap,'post_read',post)
    with pytest.raises(RuntimeError,match='UI order mode changed'):cap.read_store(c,'tab',ctx)
    post.assert_not_called()
    c.evaluate.return_value = {'selected':['PICKUP']}
    post.return_value = {'response':{'body':{'data':{'uuid':'wrong'}}}}
    with pytest.raises(RuntimeError,match='identity mismatch'):cap.read_store(c,'tab',ctx)


@pytest.mark.parametrize('result', [{'http_status':200,'body':{'status':'failure','data':{'message':'invalid_uuid'}}},
                                    {'http_status':200,'body':{'status':'success','data':None}},
                                    {'http_status':500,'body':{}},None])
def test_http200_is_not_proof_of_a_successful_read(result):
    c = Mock();c.evaluate.return_value = result
    with pytest.raises(RuntimeError):cap.post_read(c,'tab','getStoreV1',{})


@pytest.mark.parametrize('slug,count', [('camino',96),('papa',91)])
def test_saved_full_catalogs_have_stable_ids_and_declared_category_coverage(slug,count):
    sections, checks = cap.inventory(fixture(slug)['data'],'pickup')
    assert checks['complete'], checks
    assert checks['item_occurrences'] == count
    assert all(i['platform_item_id'] and i['order_mode']=='pickup' for s in sections for i in s['items'])
    assert not any(s['name']=='Featured items' for s in sections)
    if slug=='camino':
        flans=[i for s in sections for i in s['items'] if i['name']=='Flan']
        assert len({i['platform_item_id'] for i in flans})==2


@pytest.mark.parametrize('failure', ['category','paging','pagination_unknown','no_id','duplicate_id','empty','unknown_payload'])
def test_catalog_incompleteness_is_explicit(failure):
    d = fixture()['data'];menu=d['sections'][0];ss=d['catalogSectionsMap'][menu['uuid']];s=ss[1];p=s['payload']['standardItemsPayload']
    if failure=='category':ss.pop(1)
    elif failure=='paging':d['catalogSectionPagingInfo']['nextPageToken']='more'
    elif failure=='pagination_unknown':del p['paginationEnabled']
    elif failure=='no_id':del p['catalogItems'][0]['uuid']
    elif failure=='duplicate_id':p['catalogItems'].append(copy.deepcopy(p['catalogItems'][0]))
    elif failure=='unknown_payload':s['payload']['type']='futureWidget'
    elif failure=='empty':
        for sec in ss:sec['payload']['standardItemsPayload']['catalogItems']=[]
    _,checks=cap.inventory(d,'pickup')
    assert not checks['complete'] and checks['errors']


def test_same_names_do_not_merge_ratings_across_ids():
    sections,_=cap.inventory(fixture()['data'],'pickup')
    flans=[i for s in sections for i in s['items'] if i['name']=='Flan']
    cap.attach_ratings(sections,[{'item_id':flans[0]['platform_item_id'],'like_percent':85,'like_review_count':14}])
    assert flans[0]['like_percent']==85
    assert 'like_percent' not in flans[1]


@pytest.mark.parametrize('name,count', [('camino-corn',3),('camino-quesabirria',0),('camino-burrito-dinner',2),
                                      ('papa-create-own',254),('papa-wings-bundle',7),('papa-bowl',6)])
def test_full_returned_option_trees_preserve_hierarchy_rules_and_precision(name,count):
    raw=saved_payload('ubereats-options-api', name)['response']['body']['data']
    groups=cap.normalize_options(raw,'USD')
    assert len(groups)==count
    assert len({g['group_key'] for g in groups})==len(groups)
    by_key={g['group_key']:g for g in groups}
    for g in groups:
        if g['parent_group_key']:
            parent=by_key[g['parent_group_key']]
            o=next(o for o in parent['options'] if o['id']==g['parent_option_id'])
            assert g['group_key'] in o['child_group_keys']
    if name=='papa-create-own':
        assert raw['price']==860.4
        assert any(g.get('quantityInfo',{}).get('chargeAbove')==1 for g in groups)
        assert any(o['name']=='Left Half' for g in groups for o in g['options'])
    if name=='papa-wings-bundle':
        assert raw['price']==0
        assert sum(o['price']*o.get('defaultQuantity',0) for g in groups if not g['parent_group_key'] for o in g['options'])==1278


@pytest.mark.parametrize('change', ['no_tree','unresolved_child','missing_price','contradictory_required','no_default'])
def test_missing_or_malformed_options_cannot_look_optionless(change):
    d=saved_payload('ubereats-options-api', 'camino-corn')['response']['body']['data']
    g=d['customizationsList'][0];o=g['options'][0]
    if change=='no_tree':del d['customizationsList']
    elif change=='unresolved_child':o['childCustomizationList']=['unresolved-group-id']
    elif change=='missing_price':del o['price']
    elif change=='no_default':del o['defaultQuantity']
    else:g['options']=[]
    with pytest.raises(RuntimeError):cap.normalize_options(d,'USD')


def tiny_store():
    if not (FIX / 'ubereats-catalog').exists():
        # Keep the capture workflow testable without the archived full menu.
        store_id = cap.store_id_from_url(URL)
        request = {'storeUuid':store_id, 'diningMode':'PICKUP', 'time':{'asap':True}}
        items = [{'uuid':str(i), 'title':'Item '+str(i), 'price':100+i, 'hasCustomizations':False,
                  'sectionUuid':'menu', 'subsectionUuid':'main'} for i in range(2)]
        payload = {'title':{'text':'Main'}, 'sectionUUID':'menu', 'paginationEnabled':False,
                   'catalogItems':items}
        section = {'catalogSectionUUID':'main', 'payload':{
            'type':'standardItemsPayload', 'standardItemsPayload':payload}}
        return {'queryKey':['getStoreV1', request, {'diningMode':'PICKUP', 'deliveryTime':request['time']}],
                'data':{'uuid':store_id, 'title':'Fixture', 'currencyCode':'USD',
                        'sections':[{'uuid':'menu', 'title':'Menu', 'subsectionUuids':['main']}],
                        'catalogSectionsMap':{'menu':[section]}, 'shouldRenderAllItems':True,
                        'catalogSectionPagingInfo':{}}}
    q=fixture();d=q['data'];menu=d['sections'][0];sec=d['catalogSectionsMap'][menu['uuid']][1]
    payload=sec['payload']['standardItemsPayload'];payload['catalogItems']=payload['catalogItems'][:2]
    menu['subsectionUuids']=[sec['catalogSectionUUID']]
    d['catalogSectionsMap']={menu['uuid']:[sec]}
    for i in payload['catalogItems']:i['hasCustomizations']=False
    return q


def run_capture(tmp_path,monkeypatch,*,mode='pickup',budget=0,missing=False,changing=False,empty=False,price_bump=0):
    q=tiny_store()
    if price_bump:
        next(iter(q['data']['catalogSectionsMap'].values()))[0]['payload']['standardItemsPayload']['catalogItems'][0]['price']+=price_bump
    ctx=cap.bootstrap_context([q],q['data']['uuid'],'pickup');ctx['order_mode']=mode;ctx['request_body']['diningMode']=mode.upper()
    if empty:
        for sections in q['data']['catalogSectionsMap'].values():
            for sec in sections:sec['payload']['standardItemsPayload']['catalogItems']=[]
    sections,_=cap.inventory(q['data'],mode)
    allcards=[{'item_id':i['platform_item_id'],'section_name':s['name'],'name':i['name']} for s in sections for i in s['items']]
    c=Mock();c.health.return_value=True;c.proxy={'host':'proxy.test','port':8000,'username':'fixture','password':'fixture'};c.route_verified=True;c.open_tab.return_value='tab';c.screenshot.return_value=b'png'
    step=[0]
    c.scroll.side_effect=lambda *a:step.__setitem__(0,step[0]+1)
    def evaluate(tab,js):
        if js==uber.COOKIE_NOTICE_STATE_JS:return {'present':False}
        if js==uber.MODAL_STATE_JS:return None
        if js==uber.SCROLL_STATE_JS:return {'y':min(step[0]*70,300),'height':100,'total':400,'count':1}
        if js==uber.EXTRACT_RATINGS_JS:
            # Overlapping virtual windows eventually unmount the first card.
            # Extracting only the final DOM would miss it.
            if not allcards:return []
            return allcards[:1] if step[0]==0 or missing else allcards if step[0]==1 else allcards[1:]
        if js==uber.JSONLD_JS:return []
        if js=='document.body.innerText':return 'Fixture menu'
        return {'url':URL,'title':'Fixture'}
    c.evaluate.side_effect=evaluate
    monkeypatch.setattr(uber,'CamoufoxRestClient',lambda *a:c)
    raw={'endpoint':'getStoreV1','request_body':ctx['request_body'],'response':{'http_status':200,'body':{'status':'success','data':q['data']}}}
    monkeypatch.setattr(cap,'verified_context',lambda *a:(ctx,copy.deepcopy(raw)))
    def end(*a):
        value=copy.deepcopy(raw)
        if changing:
            sec=next(iter(value['response']['body']['data']['catalogSectionsMap'].values()))[0]
            sec['payload']['standardItemsPayload']['catalogItems'][0]['price']+=1
        return value
    monkeypatch.setattr(cap,'read_store',end)
    def options(client,tab,context,item,allowed):
        body={'storeUuid':context['store_uuid'],'sectionUuid':item['section_uuid'],'subsectionUuid':item['subsection_uuid'],
              'menuItemUuid':item['platform_item_id'],'diningMode':context['order_mode'].upper(),'time':context['request_body']['time']}
        data={'price':item['price_minor_units'],'uuid':item['platform_item_id'],'sectionUuid':item['section_uuid'],
              'subsectionUuid':item['subsection_uuid'],'customizationsList':[],'hasCustomizations':False}
        return {'endpoint':'getMenuItemV1','request_body':body,'response':{'http_status':200,'body':{'status':'success','data':data}}},[]
    monkeypatch.setattr(cap,'capture_options',options)
    args=argparse.Namespace(server='http://service',user='test',url=URL,latitude=42,longitude=-83,timezone='America/Detroit',
                            order_mode=mode,max_scrolls=20,max_option_items=budget,no_options=False,
                            jsonld_output=tmp_path/'jsonld.json',ratings_output=tmp_path/'ratings.json',menu_output=tmp_path/'menu.json',evidence_dir=tmp_path/'evidence')
    return args,c


def test_complete_capture_accumulates_virtualized_ids_and_publishes_verified_prices(tmp_path,monkeypatch):
    args,c=run_capture(tmp_path,monkeypatch);uber.scrape(args)
    d=json.loads((tmp_path/'pickup/menu.json').read_text())
    assert d['extraction_notes']['complete']
    assert d['extraction_notes']['inventory_complete'] and d['extraction_notes']['options_complete']
    items=[i for s in d['menu']['sections'] for i in s['items']]
    assert len(items)==2 and all(i['order_mode']=='pickup' and i['order_mode_verified'] for i in items)
    assert all(i['ratings_link_method']=='item_id' for i in items)
    assert json.loads((tmp_path/'pickup/jsonld.json').read_text())['capture']['order_mode_verified'] is False
    c.close_tab.assert_called_once_with('tab')


@pytest.mark.parametrize('failure',['budget','missing','changing','empty'])
def test_failed_or_partial_capture_retains_accepted_menu(tmp_path,monkeypatch,failure):
    args,c=run_capture(tmp_path,monkeypatch,budget=1 if failure=='budget' else 0,
                       missing=failure=='missing',changing=failure=='changing',empty=failure=='empty')
    dest=tmp_path/'pickup/menu.json';dest.parent.mkdir();dest.write_text('accepted')
    with pytest.raises(RuntimeError):uber.scrape(args)
    assert dest.read_text()=='accepted'
    c.close_tab.assert_called_once_with('tab')
    notes=json.loads((tmp_path/'evidence/pickup/notes.json').read_text())
    assert not notes['complete']
    if failure=='budget':
        candidate=json.loads((tmp_path/'pickup/menu-candidate.json').read_text())
        assert candidate['extraction_notes']['inventory_complete']
        assert not candidate['extraction_notes']['options_complete']


def test_two_modes_cannot_overwrite_each_other(tmp_path,monkeypatch):
    for mode in ('pickup','delivery'):
        args,_=run_capture(tmp_path,monkeypatch,mode=mode);uber.scrape(args)
    for mode in ('pickup','delivery'):
        d=json.loads((tmp_path/mode/'menu.json').read_text());assert d['order_mode']==mode
        assert d['request_context']['request_body']['diningMode']==mode.upper()


def test_complete_is_false_for_inventory_only_even_with_successful_menu_coverage(tmp_path,monkeypatch):
    args,_=run_capture(tmp_path,monkeypatch);args.no_options=True;uber.scrape(args)
    assert not (tmp_path/'pickup/menu.json').exists()
    d=json.loads((tmp_path/'pickup/menu-inventory.json').read_text())
    assert d['extraction_notes']['inventory_complete']
    assert not d['extraction_notes']['complete']
    assert not d['extraction_notes']['options_complete']


@pytest.mark.parametrize('no_options', [True, False])
def test_store_and_card_feedback_survive_menu_publication(tmp_path, monkeypatch, no_options):
    args, client = run_capture(tmp_path, monkeypatch)
    args.no_options = no_options
    original = cap.verified_context
    def rated_store(*params):
        ctx, receipt = original(*params)
        receipt['response']['body']['data']['rating'] = {'ratingValue': 4.2, 'reviewCount': '4,000+'}
        return ctx, receipt
    monkeypatch.setattr(cap, 'verified_context', rated_store)
    read = client.evaluate.side_effect
    def rated_cards(tab, js):
        rows = read(tab, js)
        if js == uber.EXTRACT_RATINGS_JS:
            return [dict(row, like_percent=84, like_review_count=1558, like_review_count_text='1,558',
                         is_popular=True, featured_rank=2) for row in rows]
        return rows
    client.evaluate.side_effect = rated_cards
    uber.scrape(args)
    path = 'menu-inventory.json' if no_options else 'menu.json'
    menu = json.loads((tmp_path/'pickup'/path).read_text())
    store = menu['restaurant']
    assert (store['rating'], store['rating_count'], store['rating_count_text']) == (4.2, 4000, '4,000+')
    assert store['rating_count_kind'] == 'lower_bound' and store['rating_observed_at']
    item = menu['menu']['sections'][0]['items'][0]
    assert (item['like_percent'], item['like_review_count'], item['like_review_count_text']) == (84, 1558, '1,558')
    assert item['featured_rank'] == 2 and item['is_popular']
    assert item['feedback_source'] == 'ubereats.menu_card' and item['feedback_observed_at']


def test_item_response_canonical_context_must_belong_to_same_known_id(monkeypatch):
    raw=saved_payload('ubereats-options-api', 'camino-corn')
    body=raw['request'];data=raw['response']['body']['data']
    item={'platform_item_id':body['menuItemUuid'],'section_uuid':body['sectionUuid'],'subsection_uuid':body['subsectionUuid'],'currency':'USD','has_customizations':True}
    ctx={'store_uuid':body['storeUuid'],'order_mode':'pickup','request_body':{'time':{'asap':True}}}
    monkeypatch.setattr(cap,'post_read',lambda *a:{'endpoint':'getMenuItemV1','request_body':copy.deepcopy(raw['request']),'response':copy.deepcopy(raw['response'])})
    with pytest.raises(RuntimeError,match='identity/context mismatch'):cap.capture_options(Mock(),'tab',ctx,item)
    allowed={(data['sectionUuid'],data['subsectionUuid'])}
    result,groups=cap.capture_options(Mock(),'tab',ctx,item,allowed)
    assert len(groups)==3


def test_missing_explicit_mode_stops_before_browser_creation(tmp_path,monkeypatch):
    create=Mock();monkeypatch.setattr(uber,'CamoufoxRestClient',create)
    with pytest.raises(ValueError,match='order-mode'):
        uber.scrape(argparse.Namespace(order_mode=None))
    create.assert_not_called()


def test_modifier_money_units_and_stable_platform_ids_are_explicit():
    raw=saved_payload('ubereats-options-api', 'camino-burrito-dinner')['response']['body']['data']
    groups=cap.normalize_options(raw,'USD')
    cheese=next(o for g in groups for o in g['options'] if o['name']=='Cheese on Top')
    assert cheese['price_cents']==cheese['price_minor_units']==199
    assert cheese['price_unit']=='minor_units' and cheese['currency']=='USD'
    assert cheese['platform_option_id']==cheese['uuid']
    assert all(g['platform_group_id']==g['uuid'] for g in groups)


@pytest.mark.parametrize('no_options,budget', [(False,0),(True,0),(False,2)])
def test_full_menu_traversal_never_uses_direct_home_route(tmp_path,monkeypatch,no_options,budget):
    c=Mock();c.proxy=None
    monkeypatch.setattr(uber,'CamoufoxRestClient',lambda *a:c)
    args=argparse.Namespace(order_mode='pickup',max_scrolls=80,max_option_items=budget,
                            no_options=no_options,server='http://service',user='test')
    with pytest.raises(RuntimeError,match='home/direct captures are disabled'):
        uber.scrape(args)
    c.health.assert_not_called()
    c.open_tab.assert_not_called()
    assert list(tmp_path.iterdir())==[]


def test_configured_but_unverified_proxy_cannot_start_capture(tmp_path,monkeypatch):
    args,c=run_capture(tmp_path,monkeypatch);c.route_verified=False
    verify=Mock();monkeypatch.setattr(cap,'verified_context',verify)
    with pytest.raises(RuntimeError,match='egress was not verified'):
        uber.scrape(args)
    verify.assert_not_called()
    c.wait.assert_not_called()
    c.close_tab.assert_called_once_with('tab')
