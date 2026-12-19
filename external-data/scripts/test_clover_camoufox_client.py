"""Clover full-capture routing, persistence and recovery contracts; no network."""
import argparse
from contextlib import nullcontext
import copy
import json
from unittest.mock import Mock

import pytest
import requests

import camoufox_rest_client as transport
import menu_browser_interactions as interactions
from menu_capture_storage import read_artifact
import clover_capture_storage as storage
from clover_catalog import prepare_capture
import scrape_clover_menu as clover
from test_clover_catalog import SOURCE, tiny_snapshot as base_snapshot


def tiny_snapshot(*,mode='pickup',**kwargs):
    change=kwargs.pop('merchant_change',lambda m:None)
    def merchant(m):
        m['services']=[{'id':value+'-service','type':value.upper(),'enabled':True,'orderType':{'id':value+'-type'}} for value in ('pickup','delivery')]
        change(m)
    snapshot=base_snapshot(merchant_change=merchant,**kwargs)
    snapshot['fulfillment_state']={'url':SOURCE,'labels':['Order type In-store pickup' if mode=='pickup' else 'Order type Delivery'],
        'scheduled':{'orderType':mode.upper(),'date':None,'time':None},'cart_open':True,'blocking_dialogs':[],
        'rejected':False,'delivery_address':{'address1':'123 Main St','city':'Detroit','state':'MI','zip':'48201'} if mode=='delivery' else None}
    return snapshot

PROXY = {'host':'proxy.test','port':8000,'username':'fixture','password':'fixture-secret'}


@pytest.fixture(autouse=True)
def offline_environment(monkeypatch):
    for prefix in ('CAMOUFOX_PROXY_','CAMOFOX_PROXY_'):
        for suffix in ('HOST','PORT','USERNAME','PASSWORD','GEO_MODE'):
            monkeypatch.delenv(prefix+suffix,raising=False)
    for method in ('get','post','delete'):
        monkeypatch.setattr(transport.requests,method,Mock(side_effect=AssertionError('offline test')))
    monkeypatch.setattr(interactions.time,'sleep',lambda _:None)
    monkeypatch.setattr(clover,'select_order_mode',lambda *a,**kw:nullcontext())


def args(tmp_path, **changes):
    return argparse.Namespace(**dict({'server':'http://service','user':'clover-test',
        'url':SOURCE,'latitude':42.2,'longitude':-83.2,'timezone':'America/Detroit',
        'output':tmp_path/'capture.json','no_options':False},**changes))


def mocked_capture(monkeypatch):
    client=Mock(proxy=PROXY,route_verified=True)
    client.health.return_value=True;client.open_tab.return_value='owned'
    client.evaluate.return_value=tiny_snapshot()
    monkeypatch.setattr(clover,'CamoufoxRestClient',Mock(return_value=client))
    return client


@pytest.mark.parametrize('no_options',[False,True])
def test_direct_full_capture_rejected_before_backend_or_files(monkeypatch,tmp_path,no_options):
    health=Mock(side_effect=AssertionError('No backend access before policy'))
    monkeypatch.setattr(clover.CamoufoxRestClient,'health',health)
    with pytest.raises(RuntimeError,match='home/direct'):clover.scrape(args(tmp_path,no_options=no_options))
    health.assert_not_called()
    assert list(tmp_path.iterdir())==[]


def test_partial_proxy_configuration_is_rejected_without_http(tmp_path,monkeypatch):
    monkeypatch.setenv('CAMOUFOX_PROXY_HOST','proxy.test')
    with pytest.raises(ValueError,match='Incomplete'):clover.scrape(args(tmp_path))
    assert list(tmp_path.iterdir())==[]


def test_backend_failure_does_not_open_tab_or_capture_but_has_diagnostics(tmp_path,monkeypatch):
    client=mocked_capture(monkeypatch);client.health.return_value=False
    with pytest.raises(clover.BackendError):clover.scrape(args(tmp_path))
    client.open_tab.assert_not_called();assert not (tmp_path/'capture.json').exists()
    report=json.loads((tmp_path/'capture.json.attempts.json').read_text())
    assert report['status']=='not_retryable' and report['attempts'][0]['kind']=='backend_unavailable'


def test_route_must_be_verified_before_menu_read_or_output(tmp_path,monkeypatch):
    client=mocked_capture(monkeypatch);client.route_verified=False
    with pytest.raises(RuntimeError,match='egress was not verified'):clover.scrape(args(tmp_path))
    client.evaluate.assert_not_called()
    client.close_tab.assert_called_once_with('owned');client.close_session.assert_not_called()
    assert not (tmp_path/'capture.json').exists()


def test_configured_route_still_verifies_browser_egress_before_clover(monkeypatch):
    client=clover.CamoufoxRestClient('http://service','fresh',PROXY,direct_egress_resolver=lambda:'198.51.100.1')
    monkeypatch.setattr(client,'health',lambda:True)
    post=Mock(return_value={'tabId':'owned'});monkeypatch.setattr(client,'_post',post)
    def evaluate(*a,**kw):
        assert post.call_count==1
        return '203.0.113.2'
    monkeypatch.setattr(client,'evaluate',evaluate)
    assert client.open_tab(SOURCE,42,-83,'America/Detroit')=='owned'
    assert post.call_args_list[0].args[1]['url']==transport.EGRESS_URLS[0]
    assert post.call_args_list[1].args==('/tabs/owned/navigate',{'url':SOURCE})
    assert client.route_verified


def test_same_home_egress_never_navigates_to_target(monkeypatch):
    client=clover.CamoufoxRestClient('http://service','fresh',PROXY,direct_egress_resolver=lambda:'198.51.100.1')
    monkeypatch.setattr(client,'health',lambda:True)
    post=Mock(return_value={'tabId':'owned'});monkeypatch.setattr(client,'_post',post)
    monkeypatch.setattr(client,'evaluate',lambda *a,**kw:'198.51.100.1')
    close=Mock();monkeypatch.setattr(client,'close_tab',close)
    with pytest.raises(transport.ProxyVerificationError):client.open_tab(SOURCE,42,-83,'America/Detroit')
    assert post.call_count==1 and not client.route_verified
    close.assert_called_once_with('owned')


def test_complete_catalog_and_options_require_no_item_navigation_or_clicks(tmp_path,monkeypatch):
    client=mocked_capture(monkeypatch)
    clover.scrape(args(tmp_path))
    capture=json.loads((tmp_path/'capture.json').read_text())
    assert capture['capture_method']=='clover-next-flight' and capture['proxy_verified'] is True
    assert capture['items'][0]['option_groups'][0]['options'][0]['price_cents']==449
    assert json.loads(read_artifact(capture['raw_artifact']))==tiny_snapshot()
    assert PROXY['password'] not in (tmp_path/'capture.json').read_text()
    assert client.evaluate.call_count==3
    assert all(call.args==('owned',clover.SNAPSHOT_JS) for call in client.evaluate.call_args_list)
    assert storage.capture_complete(capture,mode='pickup') and not storage.capture_complete(capture,mode='delivery')
    client.click.assert_not_called();client.navigate.assert_not_called();client.scroll.assert_not_called()
    client.close_tab.assert_called_once_with('owned');client.close_session.assert_not_called()


def test_inventory_only_omits_normalized_options_but_retains_original_catalog(tmp_path,monkeypatch):
    client=mocked_capture(monkeypatch);clover.scrape(args(tmp_path,no_options=True))
    capture=json.loads((tmp_path/'capture.json').read_text())
    assert capture['options_captured'] is False and 'option_groups' not in capture['items'][0]
    assert capture['catalog']['modifiers']
    assert capture['complete'] is False and not storage.capture_complete(capture)
    storage.validate_inventory_proof(capture)


def test_late_redirect_payload_and_cards_are_polled_without_ui_actions(monkeypatch,tmp_path):
    client=Mock()
    client.evaluate.side_effect=[{'url':'https://www.clover.com/online-ordering/merchant1','flight_scripts':[],'cards':[]},
        {**tiny_snapshot(),'cards':[]},tiny_snapshot(),tiny_snapshot(),tiny_snapshot()]
    capture,_=clover.wait_for_catalog(client,'owned',SOURCE,output=tmp_path/'raw.json')
    assert capture['inventory_complete'] and client.evaluate.call_count==5
    proof=storage.read_json_artifact(capture['completion']['artifact'])
    assert [o['status'] for o in proof['observations']]==['not_ready']*2+['validated']*3
    client.click.assert_not_called()


def test_poll_timeout_is_bounded_with_frozen_clock(monkeypatch,tmp_path):
    client=Mock();client.evaluate.return_value={'url':SOURCE,'flight_scripts':[],'cards':[]}
    monkeypatch.setattr(interactions.time,'monotonic',lambda:0)
    with pytest.raises(clover.CatalogError,match='did not become ready'):
        clover.wait_for_catalog(client,'owned',SOURCE,output=tmp_path/'raw.json',timeout_s=.5)
    assert client.evaluate.call_count==61


def previous_capture(tmp_path):
    output=tmp_path/'capture.json';snapshot=tiny_snapshot()
    clover.save_capture(output,prepare_capture(snapshot,SOURCE),snapshot)
    return output,output.read_bytes()


def test_transport_error_keeps_previous_capture_and_other_tabs(tmp_path,monkeypatch):
    client=mocked_capture(monkeypatch);client.evaluate.side_effect=requests.ConnectionError('read failed')
    output,before=previous_capture(tmp_path)
    with pytest.raises(requests.ConnectionError):clover.scrape(args(tmp_path))
    assert output.read_bytes()==before and client.open_tab.call_count==2
    assert client.close_tab.call_count==2;client.close_session.assert_not_called()


def test_invalid_schema_does_not_overwrite_previous_capture(tmp_path,monkeypatch):
    client=mocked_capture(monkeypatch)
    client.evaluate.return_value=tiny_snapshot(catalog_change=lambda m:m['modifiers'][0].update(price=None))
    output,before=previous_capture(tmp_path)
    with pytest.raises(clover.CatalogError):clover.scrape(args(tmp_path))
    assert output.read_bytes()==before
    report=json.loads((tmp_path/'capture.json.attempts.json').read_text())
    assert report['attempts'][0]['kind']=='catalog_invalid'
    proof=storage.read_json_artifact(report['attempts'][0]['evidence'])
    assert proof['observations'][0]['status']=='rejected'
    assert storage.read_json_artifact(proof['observations'][0]['artifact'])==client.evaluate.return_value
    client.close_tab.assert_called_once_with('owned')


def test_artifact_write_failure_does_not_publish_new_capture(tmp_path,monkeypatch):
    client=mocked_capture(monkeypatch)
    output,before=previous_capture(tmp_path)
    monkeypatch.setattr(storage,'atomic_write',Mock(side_effect=OSError('disk full')))
    with pytest.raises(OSError):clover.scrape(args(tmp_path))
    assert output.read_bytes()==before and client.evaluate.call_count==1
    client.close_tab.assert_called_once_with('owned')
