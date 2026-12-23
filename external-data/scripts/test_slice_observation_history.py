"""Slice shared observations with saved source and synthetic controls, no network."""
import copy
import json
from pathlib import Path
from unittest.mock import Mock

from bs4 import BeautifulSoup
import pytest
import requests

import scrape_slice_menu as worker
import slice_capture_storage as storage
import slice_observation_history as observations
from slice_contract import SliceContractError
from slice_data import assignment,parse_catalog
from slice_test_support import SmallBrowser,IDS,SLUG,id_mapping,remap,small_document
from test_slice_worker import URL
from test_slice_batches import args,output,target
from slice_harvest_metrics import harvest_metrics
from menu_capture_storage import atomic_json,read_artifact,CheckpointError
from menu_observation_history import read_history,inventory_for,item_presence,normalize_inventory,digest


@pytest.fixture(autouse=True)
def offline(monkeypatch):
    monkeypatch.setattr('time.sleep',lambda _:None)
    def no_network(*a,**kw):raise AssertionError('Offline tests must not use the network')
    monkeypatch.setattr(requests.Session,'request',no_network)


def capture(tmp_path,*flags,browser=None):return worker.scrape(args(tmp_path,*flags),browser or SmallBrowser())
def history(tmp_path):return read_history(observations.history_path(output(tmp_path)))


class HiddenBrowser(SmallBrowser):
    def __init__(self,**kw):
        super().__init__(**kw)
        soup=BeautifulSoup(self.html,'html.parser');script=soup.select_one('#state')
        state=assignment(script,'__SLICE_REDUX_STATE__')
        categories=state['menus']['menus'][SLUG]['value']['categories']
        hidden=copy.deepcopy(categories[0]);hidden.update(id=999222,name='Hidden lunch',isDisplayed=False)
        product=copy.deepcopy(hidden['groupedProducts'][0])
        hidden['groupedProducts']=[remap(product,id_mapping(IDS[2]))]
        categories.append(hidden)
        script.string='window.__SLICE_REDUX_STATE__='+json.dumps(state)+';'
        self.html=str(soup)


def test_repeated_capture_reuses_inventory_source_bodies_and_options(tmp_path):
    first=SmallBrowser();one=capture(tmp_path,browser=first)
    second=SmallBrowser();two=capture(tmp_path,browser=second)
    ledger=history(tmp_path)
    assert len(ledger['snapshots'])==4 and len(ledger['inventories'])==1
    assert [r['diagnostics']['phase'] for r in ledger['snapshots']]==['initial','final','initial','final']
    assert all(r['complete'] and r['absence_supported'] for r in ledger['snapshots'])
    assert sum(r['api'] for r in first.requests)==2 and sum(r['api'] for r in second.requests)==0
    assert len(list((output(tmp_path).parent/'capture-raw').glob('source-body-*.txt')))==1
    assert not observations.current(one) and observations.current(two)
    assert harvest_metrics(output(tmp_path),target())['artifact_complete']


def test_hidden_products_and_all_size_prices_remain_listings(tmp_path):
    capture(tmp_path,browser=HiddenBrowser())
    ledger=history(tmp_path);row=ledger['snapshots'][0];inventory=inventory_for(ledger,row)
    assert len(inventory['items'])==3 and item_presence(ledger,row,IDS[2])=='present'
    hidden=inventory['items'][IDS[2]]
    assert hidden['category_ids']==['999222'] and hidden['fields']['displayed_in:999222'] is False
    assert len(json.loads(hidden['fields']['variants_json']))==4
    assert hidden['fields']['stock_status']=='unknown' and not hidden['fields']['availability_verified']
    assert row['context']['category_visibility']['999222'] is False
    assert row['context']['source_order_state']['initialState'] is True


def test_disappearance_and_return_reuse_prior_inventory_and_detail_receipts(tmp_path):
    one=capture(tmp_path)
    capture(tmp_path,browser=SmallBrowser(ids=(IDS[0],)))
    browser=SmallBrowser();three=capture(tmp_path,browser=browser)
    ledger=history(tmp_path)
    assert len(ledger['inventories'])==2
    assert [item_presence(ledger,row,IDS[1]) for row in ledger['snapshots']][::2]==['present','absent','present']
    assert three['result'][1]['option_receipt']==one['result'][1]['option_receipt']
    assert not any(r['api'] for r in browser.requests)


def test_size_prices_change_inventory_but_modifiers_and_ordering_do_not(tmp_path):
    value=capture(tmp_path);changed=copy.deepcopy(value)
    def projected(doc):return digest(normalize_inventory(*observations.project_inventory(doc)))
    changed['result'].reverse()
    for product in changed['result']:
        product['variants'].reverse()
        product['variants'][0]['option_groups']=[{'options':[{'price_cents':9999}]}]
    assert projected(value)==projected(changed)
    changed['result'][0]['variants'][0]['price_cents']+=1
    assert projected(value)!=projected(changed)


def test_native_shop_timezone_and_pickup_context_are_preserved(tmp_path):
    value=capture(tmp_path);row=history(tmp_path)['snapshots'][0]
    assert row['context']['shop_id']=='42848'
    assert row['context']['pickup_context']==value['context']
    assert row['timezone']=='America/New_York' and row['local_started_at']
    assert row['context']['pickup_context']['schedule']=={'kind':'asap'}


@pytest.mark.parametrize('failure',[KeyboardInterrupt(),requests.ConnectionError('lost')])
def test_incomplete_initial_request_cannot_establish_absence(tmp_path,failure):
    def fail(params,browser):
        if not params['api']:raise failure
    with pytest.raises(type(failure)):capture(tmp_path,browser=SmallBrowser(fail=fail))
    ledger=history(tmp_path);row=ledger['snapshots'][-1]
    assert not row['complete'] and item_presence(ledger,row,IDS[0])=='unknown'
    assert not inventory_for(ledger,row)['items']


def test_interrupted_options_preserve_discovery_and_success_across_profiles(tmp_path):
    count=[]
    def fail(params,browser):
        if params['api']:
            count.append(True)
            if len(count)>1:raise KeyboardInterrupt()
    with pytest.raises(KeyboardInterrupt):capture(tmp_path,browser=SmallBrowser(fail=fail))
    ledger=history(tmp_path);assert len(ledger['snapshots'])==1 and ledger['snapshots'][0]['complete']
    value=harvest_metrics(output(tmp_path),target());assert value['successful']==1 and not value['artifact_complete']
    browser=SmallBrowser();browser.user_id='another-profile';browser.proxy={**browser.proxy,'host':'another-route'}
    assert capture(tmp_path,browser=browser)['complete']
    assert sum(r['api'] for r in browser.requests)==1


def test_failed_final_read_preserves_details_without_current_completion(tmp_path):
    class FailedFinal(SmallBrowser):
        def evaluate(self,tab,expression,**kw):
            if expression=='document.documentElement.outerHTML':raise KeyboardInterrupt()
            return super().evaluate(tab,expression,**kw)
    with pytest.raises(KeyboardInterrupt):capture(tmp_path,browser=FailedFinal())
    ledger=history(tmp_path);assert len(ledger['snapshots'])==2 and not ledger['snapshots'][-1]['complete']
    value=harvest_metrics(output(tmp_path),target())
    assert value['successful']==2 and not value['artifact_complete']
    browser=SmallBrowser();capture(tmp_path,browser=browser)
    assert not any(r['api'] for r in browser.requests)


def test_changed_final_native_catalog_is_recorded_before_rejecting_publication(tmp_path):
    capture(tmp_path);before=output(tmp_path).read_bytes()
    class ChangedFinal(SmallBrowser):
        def evaluate(self,tab,expression,**kw):
            if expression=='document.documentElement.outerHTML':return small_document((IDS[0],))
            return super().evaluate(tab,expression,**kw)
    with pytest.raises(SliceContractError):capture(tmp_path,browser=ChangedFinal())
    assert output(tmp_path).read_bytes()==before
    ledger=history(tmp_path);row=ledger['snapshots'][-1]
    assert row['complete'] and row['diagnostics']['phase']=='final'
    assert item_presence(ledger,row,IDS[1])=='absent'
    assert not harvest_metrics(output(tmp_path),target())['artifact_complete']


def test_committed_delivery_source_is_not_attributed_to_pickup(tmp_path):
    browser=SmallBrowser();soup=BeautifulSoup(browser.html,'html.parser');script=soup.select_one('#state')
    state=assignment(script,'__SLICE_REDUX_STATE__')
    state['order']['current']['fulfilment']['options']['confirmed'].update(initialState=False,forDelivery=True)
    script.string='window.__SLICE_REDUX_STATE__='+json.dumps(state)+';';browser.html=str(soup)
    with pytest.raises(SliceContractError,match='catalog_mode_conflict'):capture(tmp_path,browser=browser)
    ledger=history(tmp_path);row=ledger['snapshots'][0]
    assert not row['complete'] and not inventory_for(ledger,row)['items']


def test_newer_failed_backend_attempt_keeps_old_output_and_details(tmp_path):
    capture(tmp_path);before=output(tmp_path).read_bytes();browser=SmallBrowser();browser.health=lambda:False
    with pytest.raises(SliceContractError,match='backend_unavailable'):capture(tmp_path,browser=browser)
    assert output(tmp_path).read_bytes()==before
    value=harvest_metrics(output(tmp_path),target())
    assert value['successful']==2 and not value['runtime_verified'] and not value['artifact_complete']


def test_cleanup_failure_revokes_success_but_retains_observations_and_receipts(tmp_path):
    browser=SmallBrowser()
    def fail(tab):raise requests.Timeout('cleanup lost')
    browser.close_tab=fail
    with pytest.raises(requests.Timeout):capture(tmp_path,browser=browser)
    assert len(history(tmp_path)['snapshots'])==2 and output(tmp_path).exists()
    value=harvest_metrics(output(tmp_path),target())
    assert value['successful']==2 and not value['runtime_verified'] and value['latest_attempt']['diagnostic']['phase']=='cleanup'


def test_missing_or_corrupt_modern_history_stops_before_backend(tmp_path):
    capture(tmp_path);path=observations.history_path(output(tmp_path));path.unlink()
    browser=SmallBrowser();browser.health=Mock()
    with pytest.raises(CheckpointError,match='history_missing'):capture(tmp_path,browser=browser)
    path.write_text('{broken')
    with pytest.raises(CheckpointError):capture(tmp_path,browser=browser)
    assert path.read_text()=='{broken';browser.health.assert_not_called();assert not browser.open_calls


def test_legacy_immutable_references_are_undated_and_not_duplicated(tmp_path):
    out=output(tmp_path)
    first=storage.artifact(out,'legacy-inventory',{'kind':'old-evidence'},'legacy')
    second=storage.artifact(out,'legacy-capture',{'kind':'old-capture'},'legacy')
    work={'inventory':first,'captures':[second]}
    before={str(p):p.read_bytes() for p in out.parent.rglob('*') if p.is_file()}
    ledger=observations.prepare_history(out,URL,work)
    assert not ledger['snapshots'] and ledger['undated_legacy_artifacts']==[first,second]
    assert all(Path(p).read_bytes()==content for p,content in before.items())


@pytest.mark.parametrize('field',['history_path','observation_id','inventory_id'])
def test_forged_final_observation_cannot_certify_capture(tmp_path,field):
    main=capture(tmp_path);main['discovery_observations']['final'][field]='changed'
    storage.seal(main,output(tmp_path))
    with pytest.raises((ValueError,OSError)):storage.validate_capture(main)


def test_source_body_reuse_is_lossless_and_preserves_damage(tmp_path):
    out=output(tmp_path);packet={'body':'café fixture','context_before':{}}
    ref=storage.artifact(out,'catalog-response',packet,'one')
    assert storage.read(ref,'one')==packet
    raw=json.loads(read_artifact(ref));body=raw['body_artifacts']['body'];Path(body['path']).write_text('damaged')
    with pytest.raises(ValueError,match='hash mismatch'):storage.read(ref,'one')
    second=storage.artifact(out,'catalog-response',packet,'two')
    assert storage.read(second,'two')==packet and storage.read(ref,'one')==packet
    assert any(p.read_bytes()==b'damaged' for p in Path(body['path']).parent.glob('*.damaged-*'))


def test_malformed_source_order_state_records_uncertainty_without_masking_error(tmp_path):
    browser=SmallBrowser();soup=BeautifulSoup(browser.html,'html.parser');script=soup.select_one('#state')
    state=assignment(script,'__SLICE_REDUX_STATE__');state['order']['current']=None
    script.string='window.__SLICE_REDUX_STATE__='+json.dumps(state)+';';browser.html=str(soup)
    with pytest.raises(SliceContractError,match='invalid_catalog_order_state'):capture(tmp_path,browser=browser)
    ledger=history(tmp_path);row=ledger['snapshots'][0]
    assert not row['complete'] and not inventory_for(ledger,row)['items']
    assert row['context']['source_order_state'] is None
