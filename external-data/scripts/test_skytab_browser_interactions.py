"""Pickup modal contracts; no external navigation or real order submission."""
from unittest.mock import Mock
import copy
import pytest
from menu_browser_interactions import InteractionError
import skytab_browser_interactions as sky

ID='4b7508de0db9b29690631f58f12071df'
URL='https://olo.shift4.com/'+ID

def state(**kw):
    return {'url':URL+'/order-settings','dialog_open':True,'takeout_available':True,
            'selected_takeout':True,'asap_selected':True,'start_ready':True,'commit_text':'START ORDER',
            'committed_modes':[],'committed_time':None,'cart_visible':True,**kw}

def committed():return state(url=URL,dialog_open=False,committed_modes=['Takeout'],committed_time='ASAP about 30 minutes')

@pytest.fixture(autouse=True)
def no_wait(monkeypatch):monkeypatch.setattr('menu_browser_interactions.time.sleep',lambda _:None)

@pytest.mark.parametrize('label,action',[('START ORDER','start_order'),('UPDATE ORDER','update_order')])
def test_native_submit_once_and_wait_for_committed_mode(label,action):
    before=state(commit_text=label);pending=committed();pending['url']=URL+'/order-settings'
    c=Mock();c.evaluate.side_effect=[before,pending,committed()]
    result=sky.prepare_pickup(c,'tab',ID)
    assert result['ui_verified'] and result['actions']==[action]
    c.click.assert_called_once_with('tab',sky.DIALOG+' button:has-text("'+label+'")')
    assert result['catalog_context_verified'] is False

def test_delivery_highlight_is_changed_through_native_takeout_control():
    c=Mock();c.evaluate.side_effect=[state(selected_takeout=False),state(),committed()]
    result=sky.prepare_pickup(c,'tab',ID)
    assert result['actions']==['select_takeout','start_order'] and c.click.call_count==2
    assert c.click.call_args_list[0].args==('tab',sky.DIALOG+' button[aria-label="Takeout"]')

def test_already_committed_pickup_needs_no_click():
    c=Mock();c.evaluate.return_value=committed()
    assert sky.prepare_pickup(c,'tab',ID)['actions']==[];c.click.assert_not_called()

@pytest.mark.parametrize('change',[{'asap_selected':False},{'start_ready':False},{'takeout_available':False},{'commit_text':'Checkout'}])
def test_unsupported_context_never_submits(change):
    c=Mock();c.evaluate.return_value=state(**change)
    with pytest.raises(InteractionError):sky.prepare_pickup(c,'tab',ID)
    c.click.assert_not_called()

def test_stuck_modal_gets_one_click_without_input_replay():
    c=Mock();c.evaluate.return_value=state()
    with pytest.raises(InteractionError,match='did not commit'):sky.prepare_pickup(c,'tab',ID)
    assert c.click.call_count==1

@pytest.mark.parametrize('url',[URL.replace(ID,'other'),'https://other.example/'+ID])
def test_changed_restaurant_stops_before_input(url):
    c=Mock();c.evaluate.return_value=state(url=url)
    with pytest.raises(InteractionError,match='restaurant changed'):sky.prepare_pickup(c,'tab',ID)
    c.click.assert_not_called()



def test_unmounted_settings_route_uses_known_native_editor_once():
    from menu_browser_interactions import PollResult
    c=Mock();pending=committed();pending.update(url=URL+'/order-settings',dialog_open=False,edit_ready=True)
    c.evaluate.return_value=pending
    from unittest.mock import patch
    with patch.object(sky,'poll_until',side_effect=[PollResult(pending,False,41,10),PollResult(state(commit_text='UPDATE ORDER'),True,1,0),PollResult(committed(),True,1,0)]):
        result=sky.prepare_pickup(c,'tab',ID)
    assert result['actions']==['open_order_settings','update_order']
    assert c.click.call_count==2



def test_document_replacement_read_is_retried_without_replaying_input():
    import requests
    response=Mock(status_code=502);failure=requests.HTTPError(response=response)
    c=Mock();c.evaluate.side_effect=[failure,state(),committed()]
    assert sky.prepare_pickup(c,'tab',ID)['actions']==['start_order']
    assert c.click.call_count==1
