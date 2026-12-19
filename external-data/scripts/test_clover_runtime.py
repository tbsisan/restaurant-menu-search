"""Runtime contracts: source evidence, bounded recovery and trustworthy completion."""
import copy
import json
from pathlib import Path
from unittest.mock import Mock

import pytest
import requests

import clover_capture_storage as storage
import clover_discovery as discovery
import menu_capture_control as control
import parse_clover_menu as parser
import scrape_clover_menu as clover
from clover_catalog import CatalogError, CatalogNotReady, UnsupportedCatalogError
from menu_capture_storage import CheckpointError, atomic_json
from test_clover_catalog import SOURCE, saved_snapshot
from test_clover_camoufox_client import (args, mocked_capture, offline_environment,
                                       previous_capture, PROXY, tiny_snapshot)


def stable_capture(tmp_path, monkeypatch, snapshots=None, **kwargs):
    client=Mock();client.evaluate.side_effect=snapshots
    client.evaluate.return_value=tiny_snapshot()
    document,_=clover.wait_for_catalog(client,'owned',SOURCE,output=tmp_path/'raw.json',**kwargs)
    return document,client


@pytest.fixture
def discovery_clock(monkeypatch):
    elapsed = 0
    def advance(delay):
        nonlocal elapsed
        elapsed += delay
    monkeypatch.setattr(control.time,'monotonic',lambda:elapsed)
    monkeypatch.setattr(control.time,'sleep',advance)
    return control.time.monotonic


def test_bootstrap_waits_for_first_payload_then_validates_cards(tmp_path,monkeypatch,discovery_clock):
    redirect={'url':'https://www.clover.com/online-ordering/merchant1','flight_scripts':[],'cards':[]}
    empty={**redirect,'url':SOURCE}
    ready=tiny_snapshot()
    frames=[redirect]*20+[empty]*19+[{**ready,'cards':[]}]*6+[ready]*3
    document,client=stable_capture(tmp_path,monkeypatch,frames,label='fixture-bootstrap')
    assert discovery_clock()==60.5
    proof=storage.read_json_artifact(document['completion']['artifact'])
    assert [o['status'] for o in proof['observations']]==['not_ready']*45+['validated']*3
    assert proof['observations'][39]['elapsed_ms']==58500
    assert client.evaluate.call_args_list[39].kwargs['timeout']==1.5
    assert 'timeout' not in client.evaluate.call_args_list[40].kwargs
    assert storage.capture_complete(document)
    client.click.assert_not_called()
    client.navigate.assert_not_called()


def test_bootstrap_empty_timeout_records_last_snapshot(tmp_path,monkeypatch,discovery_clock):
    empty={'url':SOURCE,'flight_scripts':[],'cards':[]}
    with pytest.raises(CatalogNotReady,match='initial_payload_timeout'):
        stable_capture(tmp_path,monkeypatch,[empty]*61,label='fixture-bootstrap')
    assert discovery_clock()==60
    progress=json.loads((tmp_path/'raw.json.discovery.json').read_text())
    assert progress['traversal']['stop_reason']=='initial_payload_timeout'
    assert len(progress['observations'])==40
    assert storage.read_json_artifact(progress['observations'][-1]['artifact'])==empty
    assert not (tmp_path/'raw.json').exists()


@pytest.mark.parametrize('kwargs,expected', [({'mode':'pickup'},15),({'timeout_s':2},2)])
def test_no_initial_extension_for_mode_validation_or_short_timeout(tmp_path,monkeypatch,discovery_clock,kwargs,expected):
    empty={'url':SOURCE,'flight_scripts':[],'cards':[]}
    with pytest.raises(CatalogNotReady,match='time_limit_reached'):
        stable_capture(tmp_path,monkeypatch,[empty]*61,label='fixture-bootstrap',**kwargs)
    assert discovery_clock()==expected


def test_empty_frames_after_first_scripts_never_restart_wait(tmp_path,monkeypatch,discovery_clock):
    empty={'url':SOURCE,'flight_scripts':[],'cards':[]}
    with pytest.raises(CatalogNotReady,match='time_limit_reached'):
        stable_capture(tmp_path,monkeypatch,[{**tiny_snapshot(),'cards':[]}]+[empty]*60,label='fixture-bootstrap')
    assert discovery_clock()==15


def test_first_payload_received_after_deadline_is_evidence_only(tmp_path,monkeypatch,discovery_clock):
    def delayed(tab,expression,timeout):
        assert timeout==60
        control.time.sleep(61)
        return tiny_snapshot()
    with pytest.raises(CatalogNotReady,match='initial_payload_timeout'):
        stable_capture(tmp_path,monkeypatch,delayed,label='fixture-bootstrap')
    progress=json.loads((tmp_path/'raw.json.discovery.json').read_text())
    assert progress['observations'][0]['elapsed_ms']==61000
    assert progress['complete'] is False


def test_changed_paid_option_resets_stability_even_when_item_count_is_identical(tmp_path,monkeypatch):
    old=tiny_snapshot();new=tiny_snapshot(catalog_change=lambda m:m['modifiers'][0].update(price=499))
    document,client=stable_capture(tmp_path,monkeypatch,[old,old,new,new,new])
    assert client.evaluate.call_count==5
    assert document['items'][0]['option_groups'][0]['options'][0]['price_cents']==499
    assert storage.capture_complete(document)


def test_removed_item_does_not_leak_from_shared_historical_union(tmp_path,monkeypatch):
    def two_items(menu):
        second=copy.deepcopy(menu['items'][0]);second.update(id='item2',name='Salad',
            itemUrl='fixture.cloveronline.com/menu/salad-item2')
        menu['items'].append(second);menu['categories']['main']['items'].append('item2')
    first=tiny_snapshot(catalog_change=two_items)
    first['cards'].append({'href':'/menu/salad-item2','name':'Salad','price':'$0.00'})
    last=tiny_snapshot()
    document,_=stable_capture(tmp_path,monkeypatch,[first,last,last,last])
    assert [item['item_id'] for item in document['items']]==['item1']
    proof=storage.read_json_artifact(document['completion']['artifact'])
    assert proof['traversal']['observed_item_count']==2
    assert proof['traversal']['current_item_count']==1
    assert storage.capture_complete(document)


def test_irrelevant_flight_state_does_not_prevent_semantic_stability(tmp_path,monkeypatch):
    snapshots=[]
    for number in range(3):
        value=tiny_snapshot()
        value['flight_scripts'].append('self.__next_f.push('+json.dumps([1,'bc:'+json.dumps({'nonce':number})+'\n'])+');')
        snapshots.append(value)
    document,client=stable_capture(tmp_path,monkeypatch,snapshots)
    assert client.evaluate.call_count==3 and storage.capture_complete(document)


@pytest.mark.parametrize('site',['alex','el-nacimiento'])
def test_saved_real_catalogs_pass_shared_static_proof_and_parser(tmp_path,site):
    snapshot=saved_snapshot(site);client=Mock();client.evaluate.return_value=snapshot
    document,_=clover.wait_for_catalog(client,'owned',snapshot['url'],output=tmp_path/'raw.json')
    assert storage.capture_complete(document,source_url=snapshot['url'])
    parsed=parser.parse_structured_capture(document)
    assert sum(len(section['items']) for section in parsed['menu_sections'])==len(document['items'])


@pytest.mark.parametrize('snapshot',[
    tiny_snapshot(catalog_change=lambda m:m['items'][0].update(priceType='VARIABLE')),
    tiny_snapshot(catalog_change=lambda m:m['modifierGroups']['size'].update(modifiers=[{'nested':True}])),
])
def test_unsupported_catalog_retained_without_proxy_retry(tmp_path,monkeypatch,snapshot):
    client=mocked_capture(monkeypatch);client.evaluate.return_value=snapshot
    output,before=previous_capture(tmp_path)
    with pytest.raises(UnsupportedCatalogError):clover.scrape(args(tmp_path))
    assert output.read_bytes()==before and client.open_tab.call_count==client.evaluate.call_count==1
    report=json.loads(Path(str(output)+'.attempts.json').read_text())
    diagnostic=report['attempts'][0]
    assert diagnostic['kind']=='unsupported_catalog' and not diagnostic['retry_planned']
    evidence=storage.read_json_artifact(diagnostic['evidence'])
    assert evidence['observations'][0]['status']=='rejected'
    assert storage.read_json_artifact(evidence['observations'][0]['artifact'])==snapshot


def test_missing_inventory_is_incomplete_and_preserves_all_observations(tmp_path,monkeypatch):
    snapshot={**tiny_snapshot(),'cards':[]};client=Mock();client.evaluate.return_value=snapshot
    with pytest.raises(CatalogNotReady):
        clover.wait_for_catalog(client,'owned',SOURCE,output=tmp_path/'raw.json',policy={'max_observations':3})
    progress=json.loads((tmp_path/'raw.json.discovery.json').read_text())
    assert progress['traversal']['stop_reason']=='observation_limit_reached'
    assert [o['status'] for o in progress['observations']]==['not_ready']*3
    assert all(storage.read_json_artifact(o['artifact'])==snapshot for o in progress['observations'])
    assert not (tmp_path/'raw.json').exists()


def test_every_observation_is_durable_before_next_browser_read(tmp_path,monkeypatch):
    client=Mock();reads=0
    def read(*a,**kwargs):
        nonlocal reads
        progress=json.loads((tmp_path/'raw.json.discovery.json').read_text())
        assert len(progress['observations'])==reads
        if reads:
            assert progress['observations'][-1]['status']=='validated'
            storage.read_json_artifact(progress['observations'][-1]['artifact'])
        reads+=1
        return tiny_snapshot()
    client.evaluate.side_effect=read
    clover.wait_for_catalog(client,'owned',SOURCE,output=tmp_path/'raw.json')
    assert reads==3


def test_failure_checkpoint_precedes_tab_recovery_and_delay(tmp_path,monkeypatch):
    client=mocked_capture(monkeypatch)
    client.open_tab.side_effect=['first','second']
    client.evaluate.side_effect=[requests.Timeout('contains '+PROXY['password']),tiny_snapshot(),tiny_snapshot(),tiny_snapshot()]
    output=tmp_path/'capture.json'
    def close(tab):
        report=json.loads(Path(str(output)+'.attempts.json').read_text())
        if tab=='first':
            failed=report['attempts'][0]
            assert failed['recovery']=='pending' and failed['retry_planned']
            assert 'retry_delay_s' in failed
            evidence=storage.read_json_artifact(failed['evidence'])
            assert evidence['traversal']['stop_reason']=='browser_error'
    client.close_tab.side_effect=close
    clover.scrape(args(tmp_path))
    report=json.loads(Path(str(output)+'.attempts.json').read_text())
    assert report['status']=='success' and len(report['attempts'])==2
    assert report['attempts'][0]['recovery']=='restored'
    assert PROXY['password'] not in json.dumps(report)
    assert storage.capture_complete(json.loads(output.read_text()))
    assert [c.args[0] for c in client.close_tab.call_args_list]==['first','second']


def test_failed_diagnostic_write_prevents_recovery_or_retry(tmp_path,monkeypatch):
    client=mocked_capture(monkeypatch);client.evaluate.side_effect=requests.Timeout('failed')
    output,before=previous_capture(tmp_path)
    original=clover.atomic_json
    def write(path,value):
        if str(path).endswith('.attempts.json'):raise OSError('disk full')
        return original(path,value)
    monkeypatch.setattr(clover,'atomic_json',write)
    draw=Mock(side_effect=AssertionError('No backoff after failed checkpoint'))
    monkeypatch.setattr(control.Pacing,'draw',draw)
    with pytest.raises(OSError,match='disk full'):clover.scrape(args(tmp_path))
    client.health.assert_not_called();client.open_tab.assert_not_called();client.evaluate.assert_not_called()
    assert output.read_bytes()==before
    client.close_tab.assert_not_called()
    draw.assert_not_called()


@pytest.mark.parametrize('content',['damaged json', json.dumps({'source_url':'https://other.cloveronline.com/menu/all','items':[]})])
def test_damaged_or_wrong_source_capture_stops_before_backend(tmp_path,monkeypatch,content):
    client=mocked_capture(monkeypatch);output=tmp_path/'capture.json';output.write_text(content)
    with pytest.raises(CheckpointError):clover.scrape(args(tmp_path))
    client.health.assert_not_called();client.open_tab.assert_not_called()
    assert output.read_text()==content


def test_interrupt_during_progress_publication_keeps_evidence_and_never_completes(tmp_path,monkeypatch):
    # Live SIGINT can land after an atomic frame is saved but before the
    # discovery publisher returns. Its last durable frame need not be terminal;
    # the outer interruption receipt and completion proof gate remain decisive.
    client=mocked_capture(monkeypatch)
    output,before=previous_capture(tmp_path)
    original=discovery.atomic_json
    def interrupted_write(path,value):
        result=original(path,value)
        if (value.get('traversal') or {}).get('phase')=='observed':raise KeyboardInterrupt()
        return result
    monkeypatch.setattr(discovery,'atomic_json',interrupted_write)
    with pytest.raises(KeyboardInterrupt):clover.scrape(args(tmp_path))
    assert output.read_bytes()==before and client.evaluate.call_count==1 and client.open_tab.call_count==1
    report=json.loads(Path(str(output)+'.attempts.json').read_text())
    progress=json.loads(Path(str(output)+'.discovery.json').read_text())
    assert report['status']=='interrupted' and report['error_type']=='KeyboardInterrupt'
    assert progress['complete'] is False and progress['traversal']['stop_reason'] is None
    assert progress['observations'][0]['status']=='validated'
    assert storage.read_json_artifact(progress['observations'][0]['artifact'])==tiny_snapshot()
    client.close_tab.assert_called_once_with('owned')


@pytest.mark.parametrize('error,kind,retry_count',[
    (clover.ProxyVerificationError('secret'),'proxy_verification_error',1),
    (RuntimeError('truncated result'),'browser_response_invalid',1),
    (AssertionError('programming error'),'aborted',1),
    (KeyboardInterrupt(),'interrupted',1),
])
def test_proxy_browser_and_unclassified_errors_are_separate(tmp_path,monkeypatch,error,kind,retry_count):
    client=mocked_capture(monkeypatch)
    if isinstance(error,clover.ProxyVerificationError):client.open_tab.side_effect=error
    else:client.evaluate.side_effect=error
    with pytest.raises(type(error)):clover.scrape(args(tmp_path))
    report=json.loads((tmp_path/'capture.json.attempts.json').read_text())
    if kind in ('aborted','interrupted'):assert report['status']==kind
    else:assert report['attempts'][0]['kind']==kind
    assert client.open_tab.call_count==retry_count and not (tmp_path/'capture.json').exists()


@pytest.mark.parametrize('status,retries,kind',[(429,2,'browser_transport_error'),(503,2,'browser_transport_error'),
    (403,1,'browser_access_denied'),(409,1,'profile_settings_conflict'),(400,1,'browser_transport_error')])
def test_http_failure_classification_controls_bounded_retry(tmp_path,monkeypatch,status,retries,kind):
    client=mocked_capture(monkeypatch);response=requests.Response();response.status_code=status
    client.evaluate.side_effect=requests.HTTPError('sensitive error',response=response)
    with pytest.raises(requests.HTTPError):clover.scrape(args(tmp_path))
    report=json.loads((tmp_path/'capture.json.attempts.json').read_text())
    assert client.open_tab.call_count==len(report['attempts'])==retries
    assert all(a['kind']==kind and a['http_status']==status for a in report['attempts'])


@pytest.mark.parametrize('change',[
    lambda d:d.update(complete=False),
    lambda d:d.update(schema_version=True),
    lambda d:d.update(inventory_complete=1),
    lambda d:d['completion'].update(inventory_complete=False),
    lambda d:d['completion'].update(options_complete=False),
    lambda d:d['completion'].update(scope='pickup'),
    lambda d:d['items'][0].update(price_cents=9999),
    lambda d:d['coverage'].update(unique_items=999),
    lambda d:d['fulfillment'].update(mode='delivery',verified=True),
    lambda d:d.update(source_url='https://other.cloveronline.com/menu/all'),
])
def test_completion_cannot_be_certified_by_tampered_flags_or_counts(tmp_path,monkeypatch,change):
    document,_=stable_capture(tmp_path,monkeypatch);change(document)
    assert not storage.capture_complete(document)
    atomic_json(tmp_path/'raw.json',document)
    with pytest.raises(CheckpointError):storage.read_clover_capture(tmp_path/'raw.json')


@pytest.mark.parametrize('change',[
    lambda p:p['policy'].update(stable_frames=1),
    lambda p:p['traversal'].update(frames=999),
    lambda p:p['traversal'].update(stable_frames=999),
    lambda p:p['traversal'].update(current_item_count=True),
    lambda p:p['traversal'].update(ready=False),
    lambda p:p['traversal'].update(stop_reason='observation_limit_reached'),
    lambda p:p['observations'].pop(),
    lambda p:p['observations'][0].update(status='not_ready'),
])
def test_rehashed_but_invalid_proof_is_not_trusted(tmp_path,monkeypatch,change):
    document,_=stable_capture(tmp_path,monkeypatch)
    proof=storage.read_json_artifact(document['completion']['artifact']);change(proof)
    document['completion']['artifact']=storage.archive(tmp_path/'raw.json','forged-proof',proof)
    assert not storage.capture_complete(document)


def test_actual_stable_payloads_are_rebuilt_instead_of_trusting_signatures(tmp_path,monkeypatch):
    document,_=stable_capture(tmp_path,monkeypatch)
    proof=storage.read_json_artifact(document['completion']['artifact'])
    other=tiny_snapshot(catalog_change=lambda m:m['modifiers'][0].update(price=9999))
    proof['observations'][0]['artifact']=storage.archive(tmp_path/'raw.json','different-source-payload',other)
    document['completion']['artifact']=storage.archive(tmp_path/'raw.json','forged-proof',proof)
    assert not storage.capture_complete(document)


@pytest.mark.parametrize('reference',['raw_artifact','proof'])
def test_corrupt_hashed_evidence_blocks_completion_and_parser_output(tmp_path,monkeypatch,reference):
    document,_=stable_capture(tmp_path,monkeypatch)
    ref=document['raw_artifact'] if reference=='raw_artifact' else document['completion']['artifact']
    Path(ref['path']).write_text('{}')
    assert not storage.capture_complete(document)
    atomic_json(tmp_path/'raw.json',document)
    output=tmp_path/'parsed.json';output.write_text('previous parsed result')
    monkeypatch.setattr('sys.argv',['parse',str(tmp_path/'raw.json'),str(output)])
    with pytest.raises(CheckpointError,match='hash mismatch'):parser.main()
    assert output.read_text()=='previous parsed result'


def test_legacy_structured_capture_stays_readable_without_gaining_completion(tmp_path):
    output,_=previous_capture(tmp_path)
    document=storage.read_clover_capture(output)
    assert not storage.capture_complete(document)
    document['complete']=True;atomic_json(output,document)
    with pytest.raises(CheckpointError):storage.read_clover_capture(output)


@pytest.mark.parametrize('snapshot',[None,{'url':SOURCE,'flight_scripts':{},'cards':[]},
    {**tiny_snapshot(),'unexpected':float('nan')}])
def test_malformed_browser_payload_is_retained_and_never_retried_as_proxy_failure(tmp_path,monkeypatch,snapshot):
    client=mocked_capture(monkeypatch);client.evaluate.return_value=snapshot
    with pytest.raises(CatalogError):clover.scrape(args(tmp_path))
    report=json.loads((tmp_path/'capture.json.attempts.json').read_text())
    assert len(report['attempts'])==1 and report['attempts'][0]['kind']=='catalog_invalid'
    evidence=storage.read_json_artifact(report['attempts'][0]['evidence'])
    observation=evidence['observations'][0]
    assert observation['status']=='rejected'
    assert Path(observation['artifact']['path']).exists()


@pytest.mark.parametrize('error,code',[(UnsupportedCatalogError('nested'),4),
    (clover.ProxyVerificationError('unsafe egress'),5), (requests.Timeout('private'),2),
    (clover.BackendError('backend'),2), (CatalogNotReady('streaming'),2), (OSError('disk full'),3)])
def test_cli_distinguishes_structure_proxy_browser_and_storage_errors(tmp_path,monkeypatch,error,code,capsys):
    monkeypatch.setattr('sys.argv',['scrape',SOURCE,str(tmp_path/'raw.json')])
    monkeypatch.setattr(clover,'scrape',Mock(side_effect=error))
    with pytest.raises(SystemExit) as stopped:clover.main()
    assert stopped.value.code==code
    assert 'private' not in capsys.readouterr().err
