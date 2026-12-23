"""Toast contracts at the shared transport / platform-specific recovery boundary."""
import json
from unittest.mock import Mock

import pytest
import requests

import camoufox_rest_client as transport
import toast_options_api as options
from test_toast_menu_harvest import toast
from test_toast_options_api import fixture, snapshot


@pytest.fixture(autouse=True)
def isolated_environment(monkeypatch):
    for prefix in ('CAMOUFOX_PROXY_', 'CAMOFOX_PROXY_'):
        for suffix in ('HOST','PORT','USERNAME','PASSWORD','GEO_MODE'):
            monkeypatch.delenv(prefix+suffix,raising=False)


def test_shared_click_success_does_not_look_like_a_missing_toast_item(monkeypatch):
    from test_toast_shared_interactions import DialogClient
    page=DialogClient()
    client=toast.CamoufoxRestClient('http://service','profile')
    def native(path,body):
        page.click('tab',body['selector'])
        return {}
    post=Mock(side_effect=native);monkeypatch.setattr(client,'_post',post)
    monkeypatch.setattr(client,'evaluate',page.evaluate)
    result=toast.capture_item_modal(client,'tab','item','Main')
    assert result['modal_capture_status']=='captured'
    assert post.call_count==2
    assert all(call.args[0]=='/tabs/tab/click' for call in post.call_args_list)
    assert not page.dialog_open


def test_click_transport_failure_reaches_toast_recovery_instead_of_missing_item(monkeypatch):
    from test_toast_shared_interactions import DialogClient
    page=DialogClient()
    client=toast.CamoufoxRestClient('http://service','profile')
    monkeypatch.setattr(client,'_post',Mock(side_effect=requests.ConnectionError('browser lost')))
    monkeypatch.setattr(client,'evaluate',page.evaluate)
    waiting=Mock();monkeypatch.setattr(client,'wait_for_expression',waiting)
    with pytest.raises(requests.ConnectionError):toast.capture_item_modal(client,'tab','item','Main')
    waiting.assert_not_called()


@pytest.mark.parametrize('failure',[requests.ConnectionError('unreachable'),ValueError('bad response')])
def test_unavailable_tab_inventory_does_not_reopen_or_close_any_profile_tab(failure):
    client=Mock();client.current_tab.side_effect=failure
    assert toast.recover_tab(client,'https://example.test/order',42,-83,'America/Detroit') is None
    client.open_tab.assert_not_called();client.close_tab.assert_not_called()


def test_toast_consumes_stringified_api_data_through_the_shared_evaluator(tmp_path,monkeypatch):
    response=fixture('hot-bread');details=response['body'][0]['data']['menuItemDetails']
    client=toast.CamoufoxRestClient('http://service','profile')
    post=Mock(side_effect=[{'result':json.dumps(snapshot(response))}, {'result':json.dumps(response)}])
    monkeypatch.setattr(client,'_post',post)
    result=toast.capture_item_options(client,'tab',{'item_id':details['guid'],'section':'Main'},tmp_path)
    assert result['modal_capture_status']=='captured' and result['option_capture_method']==options.METHOD
    assert result['option_groups'][0]['pricing_mode']=='REPLACES_PRICE'
    assert post.call_args_list[0].kwargs=={'timeout':90}
    assert post.call_args_list[1].kwargs=={'timeout':45}


def test_truncated_api_response_cannot_be_accepted_as_a_valid_toast_receipt(tmp_path,monkeypatch):
    response=fixture('hot-bread');details=response['body'][0]['data']['menuItemDetails']
    client=toast.CamoufoxRestClient('http://service','profile')
    monkeypatch.setattr(client,'_post',Mock(side_effect=[{'result':snapshot(response)}, {'result':response,'truncated':True}]))
    write=Mock();monkeypatch.setattr(options,'atomic_write',write)
    with pytest.raises(RuntimeError,match='truncated'):
        toast.capture_item_options(client,'tab',{'item_id':details['guid'],'section':'Main'},tmp_path)
    write.assert_not_called()


def test_partial_proxy_configuration_is_reported_before_any_browser_contact(monkeypatch):
    monkeypatch.setenv('CAMOUFOX_PROXY_HOST','proxy.test')
    post=Mock();get=Mock();monkeypatch.setattr(transport.requests,'post',post);monkeypatch.setattr(transport.requests,'get',get)
    with pytest.raises(SystemExit) as error:toast.scrape(Mock(server='http://service',user='profile'))
    assert error.value.code==2
    post.assert_not_called();get.assert_not_called()


def test_failed_target_navigation_closes_owned_tab_and_clears_route_verification(monkeypatch):
    client=toast.CamoufoxRestClient('http://service','profile',
        {'host':'proxy.test','port':8000,'username':'fixture','password':'fixture'},
        direct_egress_resolver=lambda:'198.51.100.1')
    monkeypatch.setattr(client,'health',lambda:True)
    monkeypatch.setattr(client,'evaluate',lambda *a,**kw:'203.0.113.2')
    monkeypatch.setattr(client,'_post',Mock(side_effect=[{'tabId':'owned'},requests.ConnectionError('navigation failed')]))
    close=Mock();session=Mock();monkeypatch.setattr(client,'close_tab',close);monkeypatch.setattr(client,'close_session',session)
    with pytest.raises(requests.ConnectionError):client.open_tab('https://example.test/order',42,-83,'America/Detroit')
    close.assert_called_once_with('owned');session.assert_not_called();assert not client.route_verified


def test_changed_backend_is_rejected_at_toast_open_before_egress_or_navigation(monkeypatch):
    client=toast.CamoufoxRestClient('http://service','profile')
    monkeypatch.setattr(client,'health',lambda:False)
    post=Mock();monkeypatch.setattr(client,'_post',post)
    with pytest.raises(RuntimeError,match='official-camoufox'):
        client.open_tab('https://example.test/order',42,-83,'America/Detroit')
    post.assert_not_called()


def test_preserved_scalar_string_false_is_not_a_ready_toast_dialog(monkeypatch):
    client=toast.CamoufoxRestClient('http://service','profile')
    monkeypatch.setattr(client,'evaluate',Mock(side_effect=['false',True]))
    pause=Mock();monkeypatch.setattr(toast.time,'sleep',pause)
    assert client.wait_for_expression('tab','Boolean(document.querySelector("[role=dialog]"))')
    pause.assert_called_once_with(.25)


def test_invalid_proxy_geo_mode_is_reported_before_browser_contact(monkeypatch):
    for key,value in {'HOST':'proxy.test','PORT':'8000','USERNAME':'fixture','PASSWORD':'fixture','GEO_MODE':'invalid'}.items():
        monkeypatch.setenv('CAMOUFOX_PROXY_'+key,value)
    post=Mock();get=Mock();monkeypatch.setattr(transport.requests,'post',post);monkeypatch.setattr(transport.requests,'get',get)
    with pytest.raises(SystemExit) as error:toast.scrape(Mock(server='http://service',user='profile'))
    assert error.value.code==2
    post.assert_not_called();get.assert_not_called()
