"""Private form-state transitions, bounded per-size capture and partial scope."""
import copy
import json
from pathlib import Path
from unittest.mock import Mock

import pytest

from beyondmenu_options import Frame, OptionsError, PANEL, PREFIX, decode_delta
from beyondmenu_options_api import CONTEXT_JS, ROOT_ITEM, SIZE_TRIGGER, TRIGGER, FormState, OptionsSession, capture_options
from menu_capture_control import Pacing
from test_beyondmenu_catalog import URL
from test_beyondmenu_options import encode,fixture_delta,modifier
from test_beyondmenu_fulfillment import public,receipt
from beyondmenu_fulfillment import FulfillmentError

PROXY={'host':'fixture-proxy','port':8000,'username':'fixture','password':'fixture'}
ITEM={'item_id':'100','name':'Fixture item','price_amount':'3.99','price_is_starting':True,'section_id':'1'}
SECOND={'item_id':'101','name':'Second item','price_amount':'2.00','price_is_starting':False,'section_id':'1'}


def context():
    return {'url':URL,'form_url':URL,'fields':[['__VIEWSTATE','initial-token'],['__EVENTVALIDATION','initial-validation'],
        [ROOT_ITEM,''],[PREFIX+'hvMenuItemID',''],[PREFIX+'hvMenuItemSizeID',''],
        [PREFIX+'oldChoice','stale'],['keep','1'],['keep','2']]+[
        ['ctl00$cph$orderSettingsCtrl$'+key,value] for key,value in
        [('hvOrderTypeID','1'),('hvIsAsap','False'),('hvLaterDate','2026-11-12'),
         ('hvLaterMinute','690'),('hvIsIntentGoToCheckout','False')]],
        'panels':{'cph_ctl00':[ROOT_ITEM],PANEL:[PREFIX+'oldChoice']}}


def fixture_client(*,wrong_size=False):
    client=Mock(proxy=PROXY,route_verified=True);calls=[];original=context()
    def evaluate(tab,expression,**kwargs):
        if CONTEXT_JS in expression:return {**original,'fulfillment_before':public(),'fulfillment_after':public()}
        start=expression.rfind('})({"url"')
        assert start>=0
        args=json.JSONDecoder().raw_decode(expression[start+3:])[0];pairs=args['fields'];fields=dict(pairs)
        calls.append(fields)
        assert [v for k,v in pairs if k=='keep']==['1','2']
        assert '__EVENTTARGET' in fields and fields['__EVENTTARGET']==''
        assert fields['__ASYNCPOST']=='true'
        if len(calls)==1:
            assert fields['__VIEWSTATE']=='initial-token'
            assert TRIGGER in fields and SIZE_TRIGGER not in fields
        else:
            assert fields['__VIEWSTATE']=='token-'+str(len(calls)-1)
            assert fields['__EVENTVALIDATION']=='validation-token-'+str(len(calls)-1)
            assert PREFIX+'oldChoice' not in fields
        if fields[ROOT_ITEM]=='100':
            selected='12' if SIZE_TRIGGER in fields and not wrong_size else '11'
            if SIZE_TRIGGER in fields:
                assert fields[PREFIX+'hvMenuItemID']=='100' and fields[PREFIX+'hvMenuItemSizeID']=='12'
                assert fields[PANEL+'_size']=='radioButton' and TRIGGER not in fields
            body=fixture_delta(selected=selected,groups=modifier(price='2.00' if selected=='12' else '1.00'),token='token-'+str(len(calls)))
        else:
            body=fixture_delta(item='101',selected='21',sizes=[('21','Regular','2.00')],title='Second item',token='token-'+str(len(calls)))
        return {'status':200,'response_url':URL,'content_type':'text/plain; charset=utf-8','body':body,
                'fulfillment_before':public(),'fulfillment_after':public()}
    client.evaluate.side_effect=evaluate
    return client,calls,original


def test_same_session_carries_new_tokens_and_captures_distinct_size_prices(tmp_path):
    client,calls,original=fixture_client();before=copy.deepcopy(original)
    session=OptionsSession(client,'owned',URL,tmp_path/'capture.json',pacing=Pacing({'options_request':0}),fulfillment=receipt())
    first=session.capture_item(ITEM);second=session.capture_item(SECOND)
    assert len(calls)==3 and original==before
    assert calls[0]['ctl00$ScriptManager1']=='ctl00$cph$ctl00|'+TRIGGER
    assert calls[1]['ctl00$ScriptManager1']=='ctl00$cph$menuItemDetailsCtrl$updatePanel|'+SIZE_TRIGGER
    root,small,large=first['option_groups']
    assert [o['price_amount'] for o in root['options']]==['3.99','5.99']
    assert root['price_basis']=='absolute_item_price'
    assert (small['size_id'],large['size_id'])==('11','12')
    assert small['options'][0]['price_cents']==100 and large['options'][0]['price_cents']==200
    assert small['parent_option_id']=='11' and large['parent_option_id']=='12'
    assert second['option_capture_status']=='confirmed_optionless'
    assert first['size_count']==2 and first['conditional_choices_explored'] is False
    for request_receipt in first['option_artifacts']:
        path=Path(request_receipt['artifact']['path'])
        assert path.exists() and path.stat().st_mode & 0o077==0
    assert 'initial-token' not in json.dumps(first)
    client.click.assert_not_called();client.scroll.assert_not_called();client.press.assert_not_called()


def test_failed_size_is_not_silently_defaulted_or_retried(tmp_path):
    client,calls,_=fixture_client(wrong_size=True)
    session=OptionsSession(client,'owned',URL,tmp_path/'capture.json',pacing=Pacing({'options_request':0}),fulfillment=receipt())
    with pytest.raises(OptionsError,match='size_response'):session.capture_item(ITEM)
    assert len(calls)==2
    log=json.loads((tmp_path/'capture.json.option-requests.json').read_text())
    assert log['requests'][-1]['status']=='rejected' and log['complete'] is False
    assert Path(log['requests'][-1]['artifact']['path']).exists()


@pytest.mark.parametrize('proxy,verified',[(None,True),(PROXY,False)])
def test_detail_adapter_also_requires_verified_proxy_before_context(tmp_path,proxy,verified):
    client=Mock(proxy=proxy,route_verified=verified)
    with pytest.raises(RuntimeError):OptionsSession(client,'owned',URL,tmp_path/'capture.json')
    client.evaluate.assert_not_called()


def test_context_identity_or_missing_form_tokens_cannot_be_used():
    value=context();value['fields']=[p for p in value['fields'] if p[0]!='__VIEWSTATE']
    with pytest.raises(OptionsError,match='tokens'):FormState(value,URL)
    value=context();value['form_url']=URL.replace('33250','39833')
    with pytest.raises(OptionsError,match='source'):FormState(value,URL)


def test_returned_viewstate_chunks_replace_old_chunks_and_eventvalidation():
    value=context();value['fields'] += [['__VIEWSTATE1','stale-one'],['__VIEWSTATE2','stale-two'],['__VIEWSTATEFIELDCOUNT','3']]
    state=FormState(value,URL)
    state.apply(decode_delta(fixture_delta(token='next')))
    fields=dict(state.pairs)
    assert fields['__VIEWSTATE']=='next' and fields['__EVENTVALIDATION']=='validation-next'
    assert not {'__VIEWSTATE1','__VIEWSTATE2','__VIEWSTATEFIELDCOUNT'}&fields.keys()
    state.apply(decode_delta(fixture_delta(token='new'))+[
        Frame('hiddenField','__VIEWSTATEFIELDCOUNT','2'),Frame('hiddenField','__VIEWSTATE1','new-chunk')])
    assert dict(state.pairs)['__VIEWSTATE1']=='new-chunk' and dict(state.pairs)['__VIEWSTATEFIELDCOUNT']=='2'


def test_partial_selection_preserves_pending_items_and_all_menu_scope(tmp_path):
    client,calls,_=fixture_client();output=tmp_path/'capture.json'
    base={'result':[ITEM,SECOND],'completion':{'inventory_complete':True,'options_complete':False,'fulfillment_complete':False},'complete':False}
    result=capture_options(client,'owned',base,URL,output,item_ids=['100'],pacing=Pacing({'options_request':0}),fulfillment=receipt())
    assert len(calls)==2 and result['options_captured'] is True and result['options_complete'] is False
    assert result['completion']['options_complete'] is False and result['complete'] is False
    assert result['result'][1]['option_capture_status']=='pending' and 'option_groups' not in result['result'][1]
    assert base['result'][0].get('option_groups') is None
    progress=json.loads((tmp_path/'capture.json.options.json').read_text())
    assert progress['status']=='partial' and progress['pending_item_ids']==['101']


def test_all_items_complete_options_but_not_fulfillment(tmp_path):
    client,_,_=fixture_client()
    base={'result':[ITEM,SECOND],'completion':{'inventory_complete':True,'options_complete':False,'fulfillment_complete':False},'complete':False}
    result=capture_options(client,'owned',base,URL,tmp_path/'capture.json',pacing=Pacing({'options_request':0}),fulfillment=receipt())
    assert result['options_complete'] is result['completion']['options_complete'] is True
    assert result['complete'] is result['completion']['fulfillment_complete'] is False


def test_invalid_target_never_requests_browser(tmp_path):
    client=Mock();base={'result':[ITEM]}
    with pytest.raises(OptionsError,match='not_in_inventory'):
        capture_options(client,'owned',base,URL,tmp_path/'capture.json',item_ids=['999'])
    client.evaluate.assert_not_called()


def test_failed_capture_preserves_old_main_output_and_failure_evidence(tmp_path):
    client,_,_=fixture_client(wrong_size=True);output=tmp_path/'capture.json';output.write_text(json.dumps({'schema_version':4,'result':[ITEM,SECOND],'source_url':URL,'order_mode':'pickup','order_mode_verified':True,'fulfillment':receipt()}));before=output.read_bytes()
    base={'result':[ITEM,SECOND],'completion':{},'complete':False}
    with pytest.raises(OptionsError):capture_options(client,'owned',base,URL,output,pacing=Pacing({'options_request':0}),fulfillment=receipt())
    assert output.read_bytes()==before
    assert json.loads((tmp_path/'capture.json.options.json').read_text())['status']=='failed'


def test_unverified_mode_cannot_read_or_post_options(tmp_path):
    client=Mock(proxy=PROXY,route_verified=True)
    with pytest.raises(FulfillmentError):OptionsSession(client,'owned',URL,tmp_path/'capture.json')
    client.evaluate.assert_not_called()


def test_private_form_mode_drift_stops_before_a_post(tmp_path):
    client,calls,_=fixture_client()
    session=OptionsSession(client,'owned',URL,tmp_path/'capture.json',fulfillment=receipt())
    session.form.pairs.append(('ctl00$cph$orderSettingsCtrl$hvOrderTypeID','2'))
    with pytest.raises(FulfillmentError):session.capture_item(ITEM)
    assert not calls


def test_changed_response_context_is_rejected_with_evidence(tmp_path):
    client,_,_=fixture_client();evaluate=client.evaluate.side_effect
    def changed(tab,expr,**kw):
        value=evaluate(tab,expr,**kw)
        if CONTEXT_JS not in expr:value['fulfillment_after']=public('delivery')
        return value
    client.evaluate.side_effect=changed
    session=OptionsSession(client,'owned',URL,tmp_path/'capture.json',fulfillment=receipt(),pacing=Pacing({'options_request':0}))
    with pytest.raises(FulfillmentError):session.capture_item(ITEM)
    log=json.loads((tmp_path/'capture.json.option-requests.json').read_text())
    assert log['requests'][-1]['status']=='rejected' and not log['complete']
    assert log['requests'][-1]['order_mode']=='pickup'
    assert log['requests'][-1]['fulfillment_fingerprint']==receipt()['fingerprint']


def test_delta_cannot_change_private_form_mode(tmp_path):
    client,_,_=fixture_client();evaluate=client.evaluate.side_effect
    def changed(tab,expr,**kw):
        value=evaluate(tab,expr,**kw)
        if CONTEXT_JS not in expr:
            value['body']+=encode([Frame('hiddenField','ctl00$cph$orderSettingsCtrl$hvOrderTypeID','2')])
        return value
    client.evaluate.side_effect=changed
    session=OptionsSession(client,'owned',URL,tmp_path/'capture.json',fulfillment=receipt(),pacing=Pacing({'options_request':0}))
    with pytest.raises(FulfillmentError):session.capture_item(ITEM)
    log=json.loads((tmp_path/'capture.json.option-requests.json').read_text())
    assert log['requests'][-1]['status']=='rejected'


def test_delivery_option_form_must_keep_the_accepted_zip(tmp_path):
    from beyondmenu_fulfillment import parse_address
    expected=receipt('delivery')
    expected['delivery_address']={'parts':parse_address(public('delivery')['address']['value'])}
    data=context();data['fields']=[p for p in data['fields'] if not p[0].endswith('$hvOrderTypeID')]
    data['fields'].append(['ctl00$cph$orderSettingsCtrl$hvOrderTypeID','2'])
    for key,suffix in [('street','tbStreetAddress'),('city','tbCity'),('state','ddState$dropDownList'),('zip','tbZipcode')]:
        data['fields'].append(['ctl00$cph$orderSettingsCtrl$addressCtrl$'+suffix,expected['delivery_address']['parts'][key]])
    client=Mock(proxy=PROXY,route_verified=True)
    client.evaluate.return_value={**data,'fulfillment_before':public('delivery'),'fulfillment_after':public('delivery')}
    session=OptionsSession(client,'owned',URL,tmp_path/'capture.json',fulfillment=expected)
    session.form.pairs.append(('ctl00$cph$orderSettingsCtrl$addressCtrl$tbZipcode','48135'))
    with pytest.raises(FulfillmentError,match='address'):session.capture_item(ITEM)
    assert client.evaluate.call_count==1


def test_http_rate_limit_retains_header_artifact_and_original_cause(tmp_path):
    from beyondmenu_capture_control import BrowserRequestError,classify
    client,calls,_=fixture_client();original=client.evaluate.side_effect
    def limited(tab,expression,**kwargs):
        value=original(tab,expression,**kwargs)
        if CONTEXT_JS not in expression:
            value.update(status=429,body='',retry_after='120',fulfillment_after=None)
        return value
    client.evaluate.side_effect=limited
    output=tmp_path/'limited.json'
    session=OptionsSession(client,'owned',URL,output,pacing=Pacing({'options_request':0}),fulfillment=receipt())
    with pytest.raises(BrowserRequestError) as caught:session.capture_item(ITEM)
    assert classify(caught.value,'detail')['kind']=='browser_rate_limited'
    assert caught.value.retry_after=='120' and len(calls)==1
    assert Path(caught.value.artifact['path']).exists()
    log=json.loads(Path(str(output)+'.option-requests.json').read_text())
    assert log['requests'][-1]['retry_after']=='120' and log['requests'][-1]['status']=='rejected'
