"""Structured option regression cases from real Grubhub responses plus schema failures."""
import copy
import gzip
import json
from pathlib import Path
from unittest.mock import Mock

import pytest

import grubhub_options as options
from grubhub_options_api import ApiCaptureError, capture_api_options, normalize_api_options, fetch_expression

FIXTURES=Path(__file__).with_name('fixtures')/'grubhub-options-api'


def saved(item_id):
    return json.loads(gzip.decompress((FIXTURES/f'api-menu-item-{item_id}.json.gz').read_bytes()))


def groups_for(result,name,variant):
    root=next(g for g in result['option_groups'] if g['group']=='Size')
    option=next(o for o in root['options'] if variant in o['name'])
    return [g for g in result['option_groups'] if g['group']==name and g['parent_option_id']==option['platform_option_id']]


@pytest.mark.parametrize('item_id,variant_count,free_count,defaults',[
    ('261403012593',9,1,[]),('261239486145',9,1,[]),
    ('279944096697',1,1,[]),('22846285092',8,2,['3 Cheese Blend','Parmesan Romano'])])
def test_real_payload_preserves_size_branches_and_allowances(item_id,variant_count,free_count,defaults):
    data=saved(item_id)
    result=normalize_api_options(data,item_id,'778411')
    assert result['option_tree_complete']
    assert result['scope']=='all_returned_configurations'
    assert result['item_pricing']['price']['amount']==0
    size=next(g for g in result['option_groups'] if g['group']=='Size')
    assert len(size['options'])==variant_count
    topping_groups=[g for g in result['option_groups'] if g['group']=='Toppings']
    assert len(topping_groups)==variant_count
    for g in topping_groups:
        assert g['included_choice_options']==free_count
        assert g['free_settings']=={'free_choices':free_count}
        assert [o['name'] for o in g['options'] if o['defaulted']]==defaults
    keys={g['group_key'] for g in result['option_groups']}
    assert len(keys)==len(result['option_groups'])
    assert all(g['parent_group_key'] is None or g['parent_group_key'] in keys for g in result['option_groups'])
    assert all(key in keys for g in result['option_groups'] for o in g['options'] for key in o['child_group_keys'])


def test_branch_prices_portions_and_zero_base_are_kept_separate():
    result=normalize_api_options(saved('261403012593'),'261403012593','778411')
    size=next(g for g in result['option_groups'] if g['group']=='Size')
    small=next(o for o in size['options'] if o['name'].startswith('Small (10") Original'))
    large=next(o for o in size['options'] if o['name'].startswith('Large (14") Original'))
    assert (small['price_cents'],large['price_cents'])==(1434,1964)
    for variant,cents in [('Small (10") Original',125),('Large (14") Original',175)]:
        toppings=groups_for(result,'Toppings',variant)[0]
        pepperoni=next(o for o in toppings['options'] if o['name']=='Pepperoni')
        assert pepperoni['price_cents']==cents
        assert pepperoni['price_basis']=='api_price_component'
        assert pepperoni['pricing']['delivery_price']['amount']==cents
        assert pepperoni['pricing']['pickup_price']['amount']==cents
        portion=next(g for g in result['option_groups'] if g['group_key'] in pepperoni['child_group_keys'])
        assert portion['parent_option_id']==pepperoni['platform_option_id']
        assert portion['parent_group_key']==toppings['group_key']
        assert [o['name'] for o in portion['options']]==['Whole','Left Half','Right Half']
    assert groups_for(result,'Crust Flavor','Large (14") Original')
    assert not groups_for(result,'Crust Flavor','Small (10") Original')


@pytest.mark.parametrize('mutation',[
    lambda d:d.update(id='other'),lambda d:d.update(restaurant_id='other'),
    lambda d:d.pop('choice_category_list'),lambda d:d.update(price={'amount':'0','currency':'USD'}),
    lambda d:d['choice_category_list'][0].update(choice_option_list=[]),
    lambda d:d['choice_category_list'][0]['choice_option_list'][0].pop('choice_category_list'),
])
def test_invalid_or_truncated_trees_never_count_as_complete(mutation):
    data=saved('261403012593');mutation(data)
    with pytest.raises(ValueError):normalize_api_options(data,'261403012593','778411')


def test_explicit_empty_tree_is_confirmed_optionless():
    data={'id':'1','restaurant_id':'2','name':'Water','price':{'amount':100,'currency':'USD'},'choice_category_list':[]}
    result=normalize_api_options(data,'1','2')
    assert result['status']=='confirmed_optionless'
    assert result['option_groups']==[]
    assert result['option_tree_complete']


def test_zero_max_empty_choice_group_and_blank_name_are_preserved_with_review_flags():
    zero_max={'id':'1','restaurant_id':'2','name':'Chicken Fajitas','price':{'amount':1500,'currency':'USD'},
              'choice_category_list':[{'id':'g1','name':'Cheese top','min_choice_options':0,'max_choice_options':0,'choice_option_list':[]}]}
    res=normalize_api_options(zero_max,'1','2')
    assert res['status']=='captured' and res['option_tree_complete']
    assert res['option_groups'][0]['empty_zero_max_group'] is True
    assert 'empty_zero_max_choice_group' in res['review_flags']

    blank={'id':'2','restaurant_id':'2','name':'','price':{'amount':0,'currency':'USD'},'choice_category_list':[]}
    res2=normalize_api_options(blank,'2','2')
    assert res2['status']=='confirmed_optionless' and res2['option_tree_complete']
    assert 'blank_item_name' in res2['review_flags']


def test_quantity_rules_and_conditional_price_changes_are_not_discarded():
    data={'id':'1','restaurant_id':'2','name':'Wings','price':{'amount':100,'currency':'USD'},'choice_category_list':[
        {'id':'flavors','name':'Flavors','min_choice_options':1,'max_choice_options':4,
         'quantity_settings':{'minimum_units':20,'maximum_units':20},'display_settings':{'display_type':'CHOOSE_QUANTITY'},
         'free_settings':{'free_choices':4},'choice_option_list':[
             {'id':'bbq','description':'BBQ','price':{'amount':0,'currency':'USD'},'defaulted':False,
              'quantity_settings':{'maximum_units':20,'unit_increment':5},
              'price_changes':[{'opaque_future_rule':{'price':{'amount':50,'currency':'USD'}}}],
              'choice_category_list':[]}]}]}
    result=normalize_api_options(data,'1','2');group=result['option_groups'][0]
    assert (group['min_selections'],group['max_selections'],group['total_quantity'])==(1,4,20)
    assert group['options'][0]['quantity_settings']['unit_increment']==5
    assert group['options'][0]['pricing']['price_changes']==data['choice_category_list'][0]['choice_option_list'][0]['price_changes']


def test_browser_capture_saves_raw_and_never_clicks(tmp_path):
    body=gzip.decompress((FIXTURES/'api-menu-item-261403012593.json.gz').read_bytes()).decode()
    class Client:
        def evaluate(self,tab,expression):
            assert "credentials:'include'" in expression
            assert '261403012593' in expression
            return {'status':200,'restaurant_id':'778411','body':body}
        def click(self,*args):pytest.fail('Structured capture must not click')
    result=capture_api_options(Client(),'tab',{'id':'261403012593','price':'$14.34+'},tmp_path)
    assert Path(result['raw_artifact']['path']).read_text()==body
    assert options.complete_capture(result)
    Path(result['raw_artifact']['path']).write_text('{}')
    assert not options.complete_capture(result)


@pytest.mark.parametrize('reply',[{'status':403,'error':'HTTP 403'},{'status':200,'body':'<html>blocked</html>'},None])
def test_non_json_or_denied_responses_are_errors(reply):
    class Client:
        def evaluate(self,*args):return reply
    with pytest.raises(ApiCaptureError):capture_api_options(Client(),'tab',{'id':'1'})


def test_dom_fallback_keeps_failure_and_cannot_count_as_full(monkeypatch):
    def fail(*args):raise ApiCaptureError('HTTP 403')
    monkeypatch.setattr(options,'capture_api_options',fail)
    fallback={'status':'captured','method':'dom_fallback','scope':'initial_configuration','option_tree_complete':False,'option_groups':[]}
    monkeypatch.setattr(options,'capture_options_dom',lambda *args:dict(fallback))
    result=options.capture_options(object(),'tab',{'id':'1'})
    assert result['fallback_reason']=='HTTP 403'
    assert result['capture_limitations']
    assert not options.complete_capture(result)


@pytest.mark.parametrize('status,retryable',[(408,True),(429,True),(500,True),(503,True),(400,False),(403,False)])
def test_http_retry_classification_remains_grubhub_specific(status,retryable):
    client=Mock(spec=['evaluate']);client.evaluate.return_value={'status':status,'error':'HTTP error'}
    with pytest.raises(ApiCaptureError) as caught:
        capture_api_options(client,'tab',{'id':'1'})
    assert caught.value.kind=='menu_item_http_error'
    assert caught.value.retryable is retryable
    assert not caught.value.recovery_required
    assert caught.value.http_status==status


def test_transient_api_failure_does_not_open_dom_fallback(monkeypatch):
    error=ApiCaptureError('HTTP 503',kind='menu_item_http_error',retryable=True)
    monkeypatch.setattr(options,'capture_api_options',Mock(side_effect=error))
    fallback=Mock();monkeypatch.setattr(options,'capture_options_dom',fallback)
    with pytest.raises(ApiCaptureError):options.capture_options(object(),'tab',{'id':'1'})
    fallback.assert_not_called()


def test_browser_failure_requests_context_restoration():
    import requests
    client=Mock(spec=['evaluate']);client.evaluate.side_effect=requests.ConnectionError('browser lost')
    with pytest.raises(ApiCaptureError) as caught:
        capture_api_options(client,'tab',{'id':'1'})
    assert caught.value.kind=='browser_transport_error'
    assert caught.value.retryable and caught.value.recovery_required


def test_invalid_item_id_cannot_be_interpolated_into_request():
    with pytest.raises(ApiCaptureError):fetch_expression('1/../../other')


@pytest.mark.parametrize('exposes_template',[True,False])
def test_cold_page_opens_one_item_and_closes_it_even_on_timeout(tmp_path,monkeypatch,exposes_template):
    import grubhub_options_api as api
    monkeypatch.setattr(api.time,'sleep',lambda _:None)
    data={'id':'1','restaurant_id':'2','name':'Water','price':{'amount':100,'currency':'USD'},'choice_category_list':[]}
    class Client:
        open=False
        template=False
        clicks=[]
        presses=[]
        def evaluate(self,tab,js):
            if 'grubhub-seed-target' in js:return {'found':True,'visible':True,'geometry':[0]}
            if 'button.restaurant-menu-item__button' in js:return True
            if 'async()=>{' not in js:return self.open
            if not self.template:return {'needs_template':True}
            return {'status':200,'restaurant_id':'2','body':json.dumps(data),'template':'https://api-gtm.grubhub.com/restaurants/2/menu_items/1?version=4','request_context':{'version':'4'}}
        def dismiss_modal(self,*args):pass
        def click(self,tab,selector):
            self.clicks.append(selector)
            self.open=True
            self.template=exposes_template
        def press(self,tab,key):
            assert key=='Escape'
            self.presses.append('Escape');self.open=False
    client=Client()
    if exposes_template:
        result=capture_api_options(client,'tab',{'id':'1'},tmp_path)
        assert result['status']=='confirmed_optionless'
        assert client._grubhub_api_templates['2'].endswith('?version=4')
    else:
        with pytest.raises(ApiCaptureError,match='did not expose'):
            capture_api_options(client,'tab',{'id':'1'},tmp_path)
    assert len(client.clicks)==1
    assert client.presses==['Escape']
    assert not client.open


def test_cold_read_does_not_close_an_existing_dialog():
    class Client:
        def evaluate(self,tab,js):return {'needs_template':True} if 'async()=>{' in js else True
        def click(self,*args):pytest.fail('Must not disturb an existing dialog')
        def _post(self,*args):pytest.fail('Must not close an existing dialog')
    with pytest.raises(ApiCaptureError,match='existing item dialog'):
        capture_api_options(Client(),'tab',{'id':'1'})


def test_cold_open_scrolls_natively_and_is_bounded(monkeypatch):
    import grubhub_options_api as api
    monkeypatch.setattr(api.time,'sleep',lambda _:None)
    class Client:
        posts=[]
        states=iter([{'found':True,'visible':False,'geometry':[0],'direction':'down','amount':400}]*5
                    + [{'found':True,'visible':True,'geometry':[400]}]*5)
        def evaluate(self,*args):return next(self.states)
        def scroll(self,tab,amount,direction='down'):
            self.posts.append((f'/tabs/{tab}/scroll',{'direction':direction,'amount':amount}))
        def dismiss_modal(self,*args):pass
    client=Client()
    api._ensure_seed_visible(client,'tab','button')
    assert client.posts==[('/tabs/tab/scroll',{'direction':'down','amount':400})]


def test_real_camino_protein_and_paid_cheese():
    data=saved('23089111590');r=normalize_api_options(data,data['id'],data['restaurant_id'])
    protein=next(g for g in r['option_groups'] if g['group']=='Choose a protein')
    cheese=next(g for g in r['option_groups'] if g['group']=='Would you like to add cheese on top?')
    assert len(protein['options'])==9
    assert cheese['options'][0]['price_cents']==125
    assert not cheese['required']


def test_real_wingstop_quantity_rules_and_nested_alternatives():
    data=saved('305578775312');r=normalize_api_options(data,data['id'],data['restaurant_id'])
    flavors=next(g for g in r['option_groups'] if g['group']=='Choose Flavors')
    dips=next(g for g in r['option_groups'] if g['group']=='Choose 2 Dips')
    assert (flavors['min_selections'],flavors['max_selections'],flavors['total_quantity'])==(1,4,20)
    assert dips['total_quantity']==2
    assert any(g['group']=='Fry Seasoning Options' and g['parent_option_id'] for g in r['option_groups'])
    assert len(r['option_groups'])==57


def test_repeated_platform_ids_in_distinct_tree_positions_are_not_merged():
    data=saved('261403012593')
    root=data['choice_category_list'][0]
    root['choice_option_list']=[root['choice_option_list'][0],copy.deepcopy(root['choice_option_list'][0])]
    r=normalize_api_options(data,data['id'],data['restaurant_id'])
    keys=[g['group_key'] for g in r['option_groups']]
    assert len(keys)==len(set(keys))


def run_request_js(resources,templates=None,mode=None,since=0):
    """Execute the actual request builder offline with fetch intercepted in Node."""
    import subprocess
    runner=r'''
    const fs=require('fs'),vm=require('vm'),x=JSON.parse(fs.readFileSync(0,'utf8')),calls=[];
    const context={location:{hostname:'www.grubhub.com',pathname:'/restaurant/example/2'},URL,
      performance:{getEntriesByType:()=>x.resources.map(e=>typeof e==='string'?{name:e,startTime:0}:e)},
      AbortController,setTimeout,clearTimeout,
      fetch:async(url,settings)=>{calls.push({url,credentials:settings.credentials});return {ok:true,status:200,text:async()=>'{}'};}};
    vm.runInNewContext(x.expression,context).then(result=>process.stdout.write(JSON.stringify({result,calls})));
    '''
    result=subprocess.run(['node','-e',runner],input=json.dumps({'expression':fetch_expression('1',templates,mode,since),'resources':resources}),text=True,capture_output=True,check=True,timeout=10)
    return json.loads(result.stdout)


def test_request_builder_reuses_pickup_context_and_caches_without_changing_flags():
    from urllib.parse import urlsplit,parse_qs
    template='https://api-gtm.grubhub.com/restaurants/2/menu_items/99?version=4&locationMode=PICKUP&time=123&orderType=standard&location=POINT'
    response=run_request_js([template])
    url=response['calls'][0]['url']
    assert urlsplit(url).path=='/restaurants/2/menu_items/1'
    assert parse_qs(urlsplit(url).query)==parse_qs(urlsplit(template).query)
    assert response['calls'][0]['credentials']=='include'
    assert response['result']['request_context']['locationMode']=='PICKUP'
    # Survive resource-timing buffer eviction with the same validated context.
    assert run_request_js([] ,{'2':template})['calls'][0]['url']==url


def test_request_builder_requires_an_observed_version_and_correct_restaurant():
    response=run_request_js(['https://api-gtm.grubhub.com/restaurants/2/menu_items/99',
                             'https://api-gtm.grubhub.com/restaurants/3/menu_items/99?version=4'])
    assert response['calls']==[]
    assert response['result']['needs_template']


def test_unmounted_seed_uses_native_category_navigation(tmp_path,monkeypatch):
    import grubhub_options_api as api
    monkeypatch.setattr(api.time,'sleep',lambda _:None)
    payload={'id':'1','restaurant_id':'2','name':'Water','price':{'amount':100,'currency':'USD'},'choice_category_list':[]}
    class Client:
        open=False
        template=False
        mounted=False
        clicks=[]
        def evaluate(self,tab,js):
            if 'async()=>{' in js:
                if not self.template:return {'needs_template':True}
                return {'status':200,'restaurant_id':'2','body':json.dumps(payload),'request_context':{'locationMode':'DELIVERY'}}
            if 'grubhub-seed-target' in js:return {'found':True,'visible':True,'geometry':[0]}
            if 'button.restaurant-menu-item__button' in js:return self.mounted
            if 'li[role=tab]' in js:return ['Drinks']
            return self.open
        def dismiss_modal(self,*args):pass
        def click(self,tab,selector):
            self.clicks.append(selector)
            if selector.startswith('li'):self.mounted=True
            else:self.open=True;self.template=True
        def press(self,tab,key):
            assert key=='Escape';self.open=False
    client=Client()
    r=capture_api_options(client,'tab',{'id':'1','category_name':'Drinks'},tmp_path)
    assert r['option_tree_complete']
    assert len(client.clicks)==2
    assert client.clicks[0].startswith('li')
    assert not client.open


def test_wrong_fulfillment_mode_cannot_become_a_success_or_dom_fallback(monkeypatch):
    monkeypatch.setattr(options,'capture_api_options',lambda *args:{'request_context':{'locationMode':'PICKUP'}})
    monkeypatch.setattr(options,'capture_options_dom',lambda *args:pytest.fail('Mode mismatch must fail closed'))
    with pytest.raises(RuntimeError,match='mode does not match'):
        options.capture_options(object(),'tab',{'id':'1'},expected_mode='delivery')


def test_mode_switch_cannot_reuse_cached_or_observed_other_mode_requests():
    delivery='https://api-gtm.grubhub.com/restaurants/2/menu_items/99?version=4&locationMode=DELIVERY'
    pickup=delivery.replace('DELIVERY','PICKUP')
    # Existing delivery history and the client cache both become ineligible.
    response=run_request_js([delivery],{'2':delivery},mode='pickup')
    assert response['calls']==[]
    assert response['result']['needs_template']
    # Once pickup's real request appears, only its context is reused.
    response=run_request_js([delivery,pickup],{'2':delivery},mode='pickup')
    assert response['result']['request_context']['locationMode']=='PICKUP'


def test_new_mode_generation_excludes_older_requests_even_when_the_mode_matches():
    old='https://api-gtm.grubhub.com/restaurants/2/menu_items/99?version=4&locationMode=DELIVERY&time=1'
    new=old.replace('time=1','time=2')
    response=run_request_js([{'name':old,'startTime':50}],mode='delivery',since=100)
    assert response['calls']==[]
    assert response['result']['needs_template']
    response=run_request_js([{'name':old,'startTime':50},{'name':new,'startTime':120}],mode='delivery',since=100)
    assert response['result']['request_context']['time']=='2'


def test_warmup_click_504_falls_back_to_verified_restaurant_api_url(tmp_path, monkeypatch):
    import requests
    import grubhub_options_api as api
    monkeypatch.setattr(api.time, 'sleep', lambda _: None)
    payload = {'id': '1', 'restaurant_id': '2', 'name': 'Water', 'price': {'amount': 100, 'currency': 'USD'}, 'choice_category_list': []}
    rest_url = 'https://api-gtm.grubhub.com/restaurants/2?version=4&locationMode=PICKUP&hideUnavailableMenuItems=false'
    class Client:
        _grubhub_order_mode = 'pickup'
        _grubhub_restaurant_api_url = rest_url
        def evaluate(self, tab, js):
            if 'async()=>{' in js:
                if 'includeUnavail=true' in js and rest_url in js:
                    return {
                        'status': 200,
                        'restaurant_id': '2',
                        'body': json.dumps(payload),
                        'template': 'https://api-gtm.grubhub.com/restaurants/2/menu_items/1?version=4&locationMode=PICKUP',
                        'request_context': {'locationMode': 'PICKUP', 'version': '4'},
                    }
                return {'needs_template': True}
            if 'button.restaurant-menu-item__button' in js:
                return False
            if 'li[role=tab]' in js:
                return ['Drinks']
            return False
        def dismiss_modal(self, *args):
            pass
        def click(self, tab, selector):
            resp = requests.Response()
            resp.status_code = 504
            raise requests.HTTPError('504 Gateway Timeout', response=resp)
    client = Client()
    result = capture_api_options(client, 'tab', {'id': '1', 'category_name': 'Drinks'}, tmp_path)
    assert result['status'] == 'confirmed_optionless'
    assert client._grubhub_api_templates['2'].endswith('locationMode=PICKUP')
