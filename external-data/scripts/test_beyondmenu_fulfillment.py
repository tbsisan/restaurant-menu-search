"""Committed vs draft context, source agreement, address checks and mode paths."""
import copy
import json
import subprocess
from datetime import date,datetime,timedelta
from zoneinfo import ZoneInfo
from pathlib import Path
from unittest.mock import Mock

import pytest
import requests

import beyondmenu_fulfillment as f
from test_beyondmenu_catalog import URL


def test_visible_ordering_banner_accepts_short_notice_but_not_qualified_messages():
    # Run the actual UI expression used for both selection and catalog replay.
    script = """
        const banner = {}, visible = el => !el.hidden;
        const document = {querySelectorAll: s => s.includes('.sh-online-ordering-disabled-message')
            ? [banner] : [], body: banner};
        const check = (innerText, hidden = false) => {
            Object.assign(banner, {innerText, hidden});
            return """ + f.ORDERING_NOTICE_JS + """;
        };
        console.log(JSON.stringify([check('Not accepting orders'), check('Not accepting orders', true),
            check('This restaurant is not accepting online orders.'), check('Not accepting orders for delivery'),
            check('Sorry, this restaurant is no longer accepting orders. Try another.')]));
    """
    assert json.loads(subprocess.check_output(['node', '-e', script])) == [
        'Not accepting orders', None, 'This restaurant is not accepting online orders.', None,
        'Sorry, this restaurant is no longer accepting orders']


def public(mode='pickup',*,editing=False):
    return {'url':URL,'selected_modes':[mode],'time':{'value':'Thursday 11/12 • 11:30 AM','empty':False},
        'address':{'value':'27050 Telegraph Rd, Flat Rock, MI 48134','empty':False},
        'dialog_open':editing,'blocked':False}


def receipt(mode='pickup'):
    state=public(mode);signature=f.signature(state,mode)
    return {'mode':mode,'verified':True,'state':state,'signature':signature,'fingerprint':f.fingerprint(signature),
        'schedule':{'kind':'scheduled','date':'2026-11-12','minute':'690','timezone':'America/Detroit'}}


def cart_html(mode='pickup'):
    return f'''<div id="cph_cartCtrl_orderTypePickerCtrl_hlTakeout" data-selected="{str(mode=='pickup').lower()}"></div>
      <div id="cph_cartCtrl_orderTypePickerCtrl_hlDelivery" data-selected="{str(mode=='delivery').lower()}"></div>
      <div class="cart-ordersettings-ordertime-value"><div data-empty="false">Thursday 11/12 • 11:30 AM</div></div>
      <div class="cart-ordersettings-deliveryaddress-value"><div data-empty="false">27050 Telegraph Rd, Flat Rock, MI 48134</div></div>'''


@pytest.mark.parametrize('mode',['pickup','delivery'])
def test_source_and_committed_ui_agree(mode):
    assert f.verify_context(public(mode),receipt(mode))==f.verify_context(f.html_state(cart_html(mode),URL),receipt(mode),source=True)


@pytest.mark.parametrize('mutation',[
    lambda s:s.update(selected_modes=['delivery']),lambda s:s.update(selected_modes=['pickup','delivery']),
    lambda s:s.update(dialog_open=True),lambda s:s.update(blocked=True),
    lambda s:s['time'].update(empty=True),lambda s:s['time'].update(value='Tomorrow • 12:30 PM')])
def test_draft_missing_time_or_changed_context_cannot_be_verified(mutation):
    state=public();mutation(state)
    with pytest.raises(f.FulfillmentError):f.verify_context(state,receipt())


def test_delivery_requires_the_accepted_address_and_detects_changes():
    state=public('delivery');state['address']['empty']=True
    with pytest.raises(f.FulfillmentError):f.verify_context(state,receipt('delivery'))
    state=public('delivery');state['address']['value']='Some other address'
    with pytest.raises(f.FulfillmentError):f.verify_context(state,receipt('delivery'))


def test_mode_directories_keep_all_artifacts_separate(tmp_path):
    assert f.mode_path(tmp_path/'menu.json','pickup')==tmp_path/'pickup/menu.json'
    assert f.mode_path(tmp_path/'pickup/menu.json','pickup')==tmp_path/'pickup/menu.json'
    assert f.mode_path(tmp_path/'menu.json','delivery')==tmp_path/'delivery/menu.json'
    with pytest.raises(f.FulfillmentError):f.mode_path(tmp_path/'delivery/menu.json','pickup')


def test_same_number_in_wrong_city_or_state_is_not_an_address_match():
    parts=f.parse_address('27050 Telegraph Road, Flat Rock, MI 48134')
    assert f.address_matches(parts,'27050 Telegraph Rd, Flat Rock, MI 48134, USA')
    assert not f.address_matches(parts,'27050 Telegraph Road, Stafford, VA 22554')
    assert not f.address_matches(parts,'127050 Telegraph Rd, Flat Rock, MI 48134')
    assert not f.address_matches(parts,{'street':'27050 Telegraph Rd','city':'Stafford','state':'VA','zip':'48134'})


def test_autocomplete_can_omit_zip_but_committed_address_cannot():
    parts=f.parse_address('27050 Telegraph Road, Flat Rock, MI 48134')
    assert f.suggestion_matches(parts,'27050 Telegraph Road, Flat Rock, MI, USA')
    assert f.suggestion_matches(parts,'27050 Telegraph Rd, Flat Rock, MI 48134, USA')
    assert not f.suggestion_matches(parts,'27050 Telegraph Road, Stafford, VA, USA')
    assert not f.suggestion_matches(parts,'27050 Telegraph Rd, Flat Rock, MI 48135, USA')
    assert not f.suggestion_matches(parts,'127050 Telegraph Road, Flat Rock, MI, USA')
    assert not f.address_matches(parts,'27050 Telegraph Road, Flat Rock, MI, USA')


def workflow(*,save_error=None,asap=False,fast_switch=False):
    tomorrow=(date.today()+timedelta(days=1)).isoformat()
    state={'public_state':public('delivery'),'draft':{'mode_id':'1','is_asap':'False','date':tomorrow,'minute':'',
      'checkout_intent':'False','address':{}},'cart_modes':['cph_cartCtrl_orderTypePickerCtrl_hlTakeout'],
      'dialog_modes':[],'cart_time':True,'asap':asap,'later':True,'dates':[],'time_selector':True,
      'times':[{'value':'','disabled':False,'text':'Pick time'},{'value':'690','disabled':False,'text':'11:30 AM'}],
      'suggestions':[],'save_ready':True,'errors':[]}
    client=Mock();saved=[]
    client.evaluate.side_effect=lambda *_:copy.deepcopy(state)
    def click(tab,selector):
        if selector.endswith('hlTakeout'):
            if fast_switch:
                state['public_state']=public('pickup');state['public_state']['time']['value']='ASAP'
            else:state['public_state']['dialog_open']=True
        elif selector.endswith('hlOrderTime'):state['public_state']['dialog_open']=True
        elif selector.endswith('hlAsap'):state['draft']['is_asap']='True'
        elif selector.endswith('btnSave'):
            if save_error and not saved:
                saved.append('preinput-error');raise save_error
            saved.append('committed');state['public_state']=public('pickup')
            if asap:state['public_state']['time']['value']='ASAP'
            else:
                day=date.fromisoformat(tomorrow)
                state['public_state']['time']['value']=day.strftime('%A %m/%d')+' • 11:30 AM'
    def press(tab,key):
        if key=='Enter':state['draft']['minute']='690'
    client.click.side_effect=click;client.press.side_effect=press
    return client,saved


def test_native_pickup_is_committed_before_receipt_is_created(tmp_path):
    client,saved=workflow()
    result=f.select_order_mode(client,'owned','pickup',URL,tmp_path/'menu.json')
    assert result['verified'] and result['mode']=='pickup' and saved==['committed']
    assert result['schedule']['minute']=='690'
    assert client.press.call_args_list[-1].args==('owned','Enter')
    assert any(c.args[1].endswith('btnSave') for c in client.click.call_args_list)


def test_preinput_geometry_conflict_can_be_rechecked_once_but_timeout_cannot(tmp_path):
    response=Mock(status_code=409);response.json.return_value={'error':'Click target moved or became disabled; retry with a fresh target'}
    client,saved=workflow(save_error=requests.HTTPError(response=response))
    assert f.select_order_mode(client,'owned','pickup',URL,tmp_path/'ok.json')['verified']
    assert saved==['preinput-error','committed']
    response=Mock(status_code=504);response.json.return_value={'error':'timeout'}
    client,saved=workflow(save_error=requests.HTTPError(response=response))
    with pytest.raises(requests.HTTPError):f.select_order_mode(client,'owned','pickup',URL,tmp_path/'failed.json')
    assert saved==['preinput-error']


def test_unavailable_mode_stops_before_input(tmp_path):
    client,_=workflow()
    with pytest.raises(f.FulfillmentError,match='not available'):
        f.select_order_mode(client,'owned','delivery',URL,tmp_path/'menu.json')
    client.click.assert_not_called();client.press.assert_not_called()


def test_ordering_notice_stops_before_input_and_is_saved(tmp_path):
    client,_=workflow()
    state=client.evaluate.side_effect()
    state['public_state']['ordering_notice']='Not accepting online orders'
    client.evaluate.side_effect=lambda *_:state
    with pytest.raises(f.OrderingUnavailable,match='Not accepting online orders'):
        f.select_order_mode(client,'owned','pickup',URL,tmp_path/'menu.json')
    assert 'Not accepting online orders' in (tmp_path/'menu.json.fulfillment.json').read_text()
    client.click.assert_not_called()


@pytest.mark.parametrize('problem',[None,'no_notice','no_save','draft','cart','rejected'])
def test_fixed_asap_requires_explicit_editor_and_committed_cart(tmp_path,problem):
    client,saved=workflow(asap=True)
    read=client.evaluate.side_effect
    def fixed(*args):
        state=read(*args)
        if not saved:
            state.update(asap=False,later=False,fixed_asap=problem!='no_notice',
                         time_selector=False,times=[],save_ready=problem!='no_save')
            state['public_state']['selected_modes']=['pickup']
            state['public_state']['dialog_open']=True
            state['draft'].update(is_asap='False' if problem=='draft' else 'True',date='',minute='')
            if problem!='cart':state['public_state']['time']['value']='ASAP'
        elif problem=='rejected':
            state['public_state']['time']['value']='Tomorrow 10:00 AM'
        return state
    client.evaluate.side_effect=fixed
    if problem:
        with pytest.raises(f.FulfillmentError):
            f.select_order_mode(client,'owned','pickup',URL,tmp_path/'menu.json')
        assert saved==(['committed'] if problem=='rejected' else [])
    else:
        result=f.select_order_mode(client,'owned','pickup',URL,tmp_path/'menu.json')
        assert result['verified'] and result['schedule']['kind']=='asap'
        assert 'pickup_slots' not in result
        client.click.assert_called_once_with('owned','#cph_orderSettingsCtrl_btnSave')


def test_asap_receipt_does_not_mislabel_old_scheduled_fields(tmp_path):
    client,_=workflow(asap=True)
    result=f.select_order_mode(client,'owned','pickup',URL,tmp_path/'menu.json')
    assert result['schedule']['kind']=='asap'
    assert result['schedule']['date'] is result['schedule']['minute'] is None


def test_open_hours_mode_switch_is_verified_then_time_editor_opened_once(tmp_path):
    client,_=workflow(asap=True,fast_switch=True)
    result=f.select_order_mode(client,'owned','pickup',URL,tmp_path/'menu.json')
    assert result['schedule']['kind']=='asap'
    controls=[c.args[1] for c in client.click.call_args_list]
    assert controls.count('#cph_cartCtrl_orderTypePickerCtrl_hlTakeout')==1
    assert controls.count('#cph_cartCtrl_hlOrderTime')==1


def test_already_selected_mode_opens_the_time_editor(tmp_path):
    client,_=workflow();original=client.evaluate.side_effect;click=client.click.side_effect
    def read(*args):
        state=original(*args);state['public_state']['selected_modes']=['pickup'];state['cart_time']=True
        return state
    def time_click(tab,selector):
        click(tab,'#cph_cartCtrl_orderTypePickerCtrl_hlTakeout' if selector.endswith('hlOrderTime') else selector)
    client.evaluate.side_effect=read;client.click.side_effect=time_click
    assert f.select_order_mode(client,'owned','pickup',URL,tmp_path/'menu.json')['verified']
    assert client.click.call_args_list[0].args[1]=='#cph_cartCtrl_hlOrderTime'


@pytest.mark.parametrize('wrong_zip',[False,True])
def test_delivery_requires_populated_and_saved_full_address(tmp_path,monkeypatch,wrong_zip):
    parts=f.parse_address('27050 Telegraph Road, Flat Rock, MI 48134')
    day=datetime.now(ZoneInfo('America/Detroit')).date()+timedelta(days=1)
    state={'public_state':public('delivery'),'draft':{'mode_id':'2','is_asap':'False','date':day.isoformat(),
      'minute':'','checkout_intent':'False','address':{}},'cart_modes':['cph_cartCtrl_orderTypePickerCtrl_hlDelivery'],
      'cart_time':True,'dialog_modes':[],'asap':False,'later':True,'dates':[],'time_selector':True,
      'times':[{'value':'','disabled':False},{'value':'690','disabled':False}],
      'suggestions':[],'save_ready':True,'errors':[]}
    client=Mock();client.evaluate.side_effect=lambda *_:copy.deepcopy(state)
    def type_address(*args):state['suggestions']=[{'id':'place-MI','text':'27050 Telegraph Rd, Flat Rock, MI, USA'}]
    def click(tab,selector):
        if selector.endswith('hlOrderTime'):state['public_state']['dialog_open']=True
        elif 'data-pid=' in selector:
            state['draft']['address']={**parts,'zip':'48135' if wrong_zip else '48134'};state['suggestions']=[]
        elif selector.endswith('btnSave'):
            state['public_state']['dialog_open']=False
            state['public_state']['time']['value']=day.strftime('%A %m/%d')+' • 11:30 AM'
    def press(tab,key):
        if key=='Enter':state['draft']['minute']='690'
    client._post.side_effect=type_address;client.click.side_effect=click;client.press.side_effect=press
    poll=f.poll_until
    monkeypatch.setattr(f,'poll_until',lambda read,**kw:poll(read,timeout_s=0,**kw))
    kwargs={'delivery_address':'27050 Telegraph Road, Flat Rock, MI 48134','restaurant':{}}
    if wrong_zip:
        with pytest.raises(f.FulfillmentError,match='full address'):
            f.select_order_mode(client,'owned','delivery',URL,tmp_path/'menu.json',**kwargs)
        assert not any(c.args[1].endswith('btnSave') for c in client.click.call_args_list)
    else:
        result=f.select_order_mode(client,'owned','delivery',URL,tmp_path/'menu.json',**kwargs)
        assert result['verified'] and result['signature']['delivery_address']==public('delivery')['address']['value']


@pytest.mark.parametrize('value',['Thursday 11/12 • 11:45 AM','Friday 11/13 • 11:30 AM','ASAP'])
def test_silent_schedule_rejection_cannot_verify_the_old_cart_time(value):
    with pytest.raises(f.FulfillmentError,match='time differs'):
        f.verify_schedule({'is_asap':'False','date':'2026-11-12','minute':'690'},value)


def test_same_day_and_tomorrow_display_dates_are_checked_in_market_timezone():
    today=datetime.now(ZoneInfo('America/Detroit')).date()
    draft={'is_asap':'False','date':today.isoformat(),'minute':'690'}
    f.verify_schedule(draft,'Today • 11:30 AM')
    with pytest.raises(f.FulfillmentError):f.verify_schedule(draft,'Tomorrow • 11:30 AM')
    draft['date']=(today+timedelta(days=1)).isoformat()
    f.verify_schedule(draft,'Tomorrow • 11:30 AM')


@pytest.mark.parametrize('where',['source','rendered','final'])
def test_catalog_and_final_server_document_cannot_cross_modes(tmp_path,where):
    from beyondmenu_discovery import DOCUMENT_JS,discover_catalog,verify_server_context
    from test_beyondmenu_catalog import HTML,document,snapshot
    source=HTML.replace('</body>',cart_html('delivery' if where in ('source','final') else 'pickup')+'</body>')
    doc={**document(source),'fulfillment_before':public(),'fulfillment_after':public()}
    snap={**snapshot(),'fulfillment_state':public('delivery' if where=='rendered' else 'pickup')}
    client=Mock();client.evaluate.side_effect=lambda tab,expr,**kw:doc if DOCUMENT_JS in expr else snap
    with pytest.raises(f.FulfillmentError):
        if where=='final':verify_server_context(client,'owned',receipt(),tmp_path/'menu.json')
        else:discover_catalog(client,'owned',URL,tmp_path/'menu.json',fulfillment=receipt(),settle=lambda:None)
    assert not (tmp_path/'menu.json').exists()
