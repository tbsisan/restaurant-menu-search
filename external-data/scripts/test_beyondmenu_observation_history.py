"""Observation integration, using real source/detail parsers and no network."""
import argparse
import copy
import json
from pathlib import Path
from unittest.mock import Mock

import pytest
import requests

import beyondmenu_observation_history as observations
import beyondmenu_capture_storage as storage
import beyondmenu_discovery as discovery
import scrape_beyondmenu_menu as scraper
import orchestrate_beyondmenu_harvests as fleet
from beyondmenu_catalog import parse_catalog, validate_rendered, CatalogNotReady, CatalogError
from beyondmenu_fulfillment import FulfillmentError
from beyondmenu_options_api import CONTEXT_JS,ROOT_ITEM
from menu_capture_storage import atomic_json,CheckpointError
from menu_observation_history import read_history,inventory_for,item_presence
from test_beyondmenu_catalog import URL,HTML,document,snapshot
from test_beyondmenu_fulfillment import receipt,cart_html
from test_beyondmenu_harvest_orchestrator import install,TARGET


@pytest.fixture(autouse=True)
def offline(monkeypatch):
    monkeypatch.setattr('time.sleep',lambda _:None)
    def no_network(*a,**kw):raise AssertionError('Offline fixtures must not use the network')
    monkeypatch.setattr(requests.Session,'request',no_network)


def args(tmp_path,**changes):
    values=dict(server='fixture',user='profile',url=URL,output=tmp_path/'pickup/menu.json',latitude=42.2,
        longitude=-83.2,timezone='America/Detroit',order_mode='pickup',options_delay=(0,0),run_id='fixture')
    values.update(changes);return argparse.Namespace(**values)


def collect(output,*,html=None,frames=None,context=None):
    html=html or HTML.replace('</body>',cart_html()+'</body>')
    context=context or storage.dated_context(receipt())
    frames=frames or [snapshot()]*3
    frames=[{**f,'fulfillment_state':context['state']} if isinstance(f,dict) else f for f in frames]
    client=Mock();client.evaluate.side_effect=[{**document(html),'fulfillment_before':context['state'],
        'fulfillment_after':context['state']},*frames]
    work=storage.read_work(output,URL,context['mode'])
    observations.prepare_history(output,URL,context['mode'],work)
    return discovery.discover_catalog(client,'offline',URL,output,fulfillment=context,settle=lambda:None,
        policy={'max_observations':3},on_observation=observations.observer(output,URL,context['mode'],
        'America/Detroit',run_id='fixture',label='initial'))


def history(output):return read_history(observations.history_path(output))


def test_repeated_workers_reuse_inventory_and_compact_archives_roundtrip(tmp_path,monkeypatch):
    client=install(monkeypatch)
    for run_id in ('first','second'):
        scraper.scrape(args(tmp_path,run_id=run_id))
    output=args(tmp_path).output;doc=json.loads(output.read_text());ledger=history(output)
    assert len(ledger['snapshots'])==2 and len(ledger['inventories'])==1
    assert all(row['complete'] and row['absence_supported'] for row in ledger['snapshots'])
    assert len(client.posts)==3  # Native option receipts were reused.
    work=storage.read_work(output,URL,'pickup')
    assert observations.read_capture(work['last_capture'])==doc
    index=storage.json_artifact(work['last_capture'])
    assert 'result' not in index['metadata'] and 'option_groups' not in json.dumps(index)
    assert fleet.harvest_metrics(output,TARGET)['artifact_complete']


def test_hidden_listings_are_present_with_explicit_visibility(tmp_path):
    output=tmp_path/'menu.json';collect(output)
    ledger=history(output);row=ledger['snapshots'][0];inventory=inventory_for(ledger,row)
    assert item_presence(ledger,row,'50898981')=='present'
    assert inventory['items']['50898981']['fields']['displayed_in:4880872'] is False
    assert row['context']['category_visibility']=={'4880871':True,'4880872':False}
    changed=snapshot();changed['items'][1]['is_displayed']=True;changed['sections'][1]['is_displayed']=True
    collect(output,frames=[changed]*3)
    assert len(history(output)['inventories'])==2


def test_disappearance_and_return_reuses_original_inventory(tmp_path):
    from bs4 import BeautifulSoup
    output=tmp_path/'menu.json';collect(output)
    soup=BeautifulSoup(HTML,'html.parser')
    soup.select_one('.menu-groupitem-wrapper[data-group-id="4880872"]').decompose()
    soup.select_one('.menu-group-link[data-group-id="4880872"]').decompose()
    rendered=snapshot()
    for key in ('items','sections','navigation'):rendered[key]=rendered[key][:1]
    collect(output,html=str(soup).replace('</body>',cart_html()+'</body>'),frames=[rendered]*3)
    collect(output)
    ledger=history(output)
    assert len(ledger['inventories'])==2
    assert [item_presence(ledger,row,'50898981') for row in ledger['snapshots']]==['present','absent','present']
    assert ledger['snapshots'][0]['inventory_id']==ledger['snapshots'][2]['inventory_id']


def test_option_tree_changes_do_not_version_listing_inventory(tmp_path,monkeypatch):
    from menu_observation_history import normalize_inventory,digest
    install(monkeypatch);options=args(tmp_path);scraper.scrape(options)
    document=json.loads(options.output.read_text());changed=copy.deepcopy(document)
    changed['result'][0]['option_groups'][0]['options'][0]['price_cents']=999
    def projected(doc):
        items,categories,_=observations.project_inventory(doc)
        return digest(normalize_inventory(items,categories))
    assert projected(document)==projected(changed)


def test_final_source_comparison_ignores_reordering_but_detects_listing_changes():
    catalog=parse_catalog(HTML,URL,URL);capture=validate_rendered(catalog,snapshot(),URL)
    capture['result'].reverse();capture['sections'].reverse()
    assert observations.source_matches(catalog,capture)
    capture['result'][0]['price']='$1.00'
    assert not observations.source_matches(catalog,capture)


def test_multiple_memberships_keep_mixed_visibility_and_flag_conflicting_prices(tmp_path):
    html=HTML.replace('50898981','50898980');rendered=snapshot();rendered['items'][1]['item_id']='50898980'
    output=tmp_path/'menu.json';collect(output,html=html.replace('</body>',cart_html()+'</body>'),frames=[rendered]*3)
    ledger=history(output);row=ledger['snapshots'][0];item=inventory_for(ledger,row)['items']['50898980']
    assert item['category_ids']==['4880871','4880872']
    assert item['fields']['displayed_in:4880871'] is True and item['fields']['displayed_in:4880872'] is False
    assert 'conflicting_item_fields' in row['warnings'] and not row['absence_supported']


def test_partial_dom_preserves_bound_source_without_claiming_display_or_absence(tmp_path):
    partial=snapshot();partial['items'].pop();output=tmp_path/'menu.json'
    with pytest.raises(CatalogNotReady):collect(output,frames=[partial]*3)
    ledger=history(output);row=ledger['snapshots'][0]
    assert item_presence(ledger,row,'50898981')=='present' and item_presence(ledger,row,'missing')=='unknown'
    assert not row['complete'] and 'display_visibility_unverified' in row['warnings']
    assert inventory_for(ledger,row)['items']['50898981']['fields']['displayed_in:4880872'] is None


@pytest.mark.parametrize('failure',[KeyboardInterrupt(),requests.ConnectionError('lost')])
def test_interruption_or_browser_loss_preserves_positive_discovery(tmp_path,failure):
    output=tmp_path/'menu.json'
    with pytest.raises(type(failure)):collect(output,frames=[snapshot(),failure])
    ledger=history(output);row=ledger['snapshots'][0]
    assert not row['complete'] and item_presence(ledger,row,'50898980')=='present'


def test_sigint_inside_durable_progress_write_keeps_history(tmp_path,monkeypatch):
    write=discovery.atomic_json
    def interrupt(path,value):
        result=write(path,value)
        if (value.get('traversal') or {}).get('phase')=='observed':raise KeyboardInterrupt()
        return result
    monkeypatch.setattr(discovery,'atomic_json',interrupt);output=tmp_path/'menu.json'
    with pytest.raises(KeyboardInterrupt):collect(output)
    ledger=history(output);row=ledger['snapshots'][0]
    assert row['stop_reason']=='interrupted' and item_presence(ledger,row,'50898980')=='present'


def test_wrong_mode_and_foreign_source_do_not_attribute_prices(tmp_path):
    output=tmp_path/'mode.json'
    with pytest.raises(FulfillmentError):collect(output,html=HTML.replace('</body>',cart_html('delivery')+'</body>'))
    ledger=history(output);row=ledger['snapshots'][0]
    assert not inventory_for(ledger,row)['items'] and row['context']['observed_mode']=='delivery'
    output=tmp_path/'foreign.json'
    with pytest.raises(CatalogError):collect(output,html=HTML.replace('/33250/','/99999/'))
    assert not inventory_for(history(output),history(output)['snapshots'][0])['items']


def test_pickup_delivery_separation_and_exact_schedule_context(tmp_path,monkeypatch):
    for mode in ('pickup','delivery'):
        install(monkeypatch,mode=mode);scraper.scrape(args(tmp_path,order_mode=mode,output=tmp_path/mode/'menu.json'))
    pickup=history(tmp_path/'pickup/menu.json');delivery=history(tmp_path/'delivery/menu.json')
    assert pickup['scope']['order_mode']=='pickup' and delivery['scope']['order_mode']=='delivery'
    context=delivery['snapshots'][0]['context']
    assert context['schedule']==receipt('delivery')['schedule'] and context['delivery_address_sha256']
    assert context['order_time']==receipt('delivery')['signature']['order_time']


def test_failed_refresh_retains_successful_details_but_invalidates_current_completion(tmp_path,monkeypatch):
    client=install(monkeypatch);options=args(tmp_path);scraper.scrape(options);before=options.output.read_bytes()
    client.health.return_value=False
    with pytest.raises(scraper.BackendError):scraper.scrape(args(tmp_path,run_id='failed'))
    assert options.output.read_bytes()==before
    metrics=fleet.harvest_metrics(options.output,TARGET)
    assert not metrics['artifact_complete'] and not metrics['catalog_complete'] and metrics['successful']==2


def test_interrupted_option_capture_retains_observation_and_resumes_success(tmp_path,monkeypatch):
    client=install(monkeypatch);evaluate=client.evaluate.side_effect
    def interrupted(tab,expr,**kw):
        start=expr.rfind('})({"url"')
        if start>=0:
            fields=dict(json.JSONDecoder().raw_decode(expr[start+3:])[0]['fields'])
            if fields.get(ROOT_ITEM)=='101':raise KeyboardInterrupt()
        return evaluate(tab,expr,**kw)
    client.evaluate.side_effect=interrupted;options=args(tmp_path)
    with pytest.raises(KeyboardInterrupt):scraper.scrape(options)
    metrics=fleet.harvest_metrics(options.output,TARGET)
    assert metrics['successful']==1 and metrics['catalog_complete'] and not metrics['artifact_complete']
    assert history(options.output)['snapshots'][0]['complete']
    client=install(monkeypatch);scraper.scrape(args(tmp_path,run_id='resumed'))
    assert client.posts==['101'] and fleet.harvest_metrics(options.output,TARGET)['artifact_complete']


def test_recovery_records_fresh_discovery_and_rebinds_completion(tmp_path,monkeypatch):
    client=install(monkeypatch);evaluate=client.evaluate.side_effect;failed=[]
    def timeout_once(tab,expr,**kw):
        start=expr.rfind('})({"url"')
        if start>=0:
            fields=dict(json.JSONDecoder().raw_decode(expr[start+3:])[0]['fields'])
            if fields.get(ROOT_ITEM)=='101' and not failed:
                failed.append(True);raise requests.Timeout('transient')
        return evaluate(tab,expr,**kw)
    client.evaluate.side_effect=timeout_once;options=args(tmp_path);scraper.scrape(options)
    ledger=history(options.output)
    assert [r['diagnostics']['phase'] for r in ledger['snapshots']]==['initial','recovery']
    assert len(ledger['inventories'])==1 and fleet.harvest_metrics(options.output,TARGET)['artifact_complete']
    doc=json.loads(options.output.read_text())
    assert doc['observation']['observation_id']==ledger['snapshots'][-1]['observation_id']


def test_changed_final_source_is_recorded_as_uncertain_and_rejects_publication(tmp_path,monkeypatch):
    client=install(monkeypatch);evaluate=client.evaluate.side_effect;documents=[]
    def changed(tab,expr,**kw):
        result=evaluate(tab,expr,**kw)
        if discovery.DOCUMENT_JS in expr:
            documents.append(True)
            if len(documents)>1:result['html']=result['html'].replace('$3.99+','$4.99+')
        return result
    client.evaluate.side_effect=changed;options=args(tmp_path)
    with pytest.raises(CatalogNotReady,match='changed during'):scraper.scrape(options)
    ledger=history(options.output);row=ledger['snapshots'][-1]
    assert row['stop_reason']=='final_catalog_changed' and not row['complete']
    assert not options.output.exists() and not fleet.harvest_metrics(options.output,TARGET)['artifact_complete']


def test_inventory_only_observation_does_not_certify_options(tmp_path,monkeypatch):
    install(monkeypatch);options=args(tmp_path,no_options=True);scraper.scrape(options)
    assert history(options.output)['snapshots'][0]['complete']
    assert not fleet.harvest_metrics(options.output,TARGET)['artifact_complete']
    work=storage.read_work(options.output,URL,'pickup')
    assert observations.read_capture(work['last_capture'])==json.loads(options.output.read_text())


def test_legacy_runtime_capture_is_preserved_as_small_reconstructable_index(tmp_path,monkeypatch):
    install(monkeypatch);options=args(tmp_path);scraper.scrape(options)
    doc=json.loads(options.output.read_text());doc.pop('observation')
    proof=storage.json_artifact(doc['completion']['artifact']);proof.pop('observation');proof.pop('observation_system')
    doc['completion']['artifact']=storage.archive(options.output,'catalog','legacy-proof',proof)
    doc.pop('runtime_receipt');storage.seal_capture(doc,options.output,'legacy');atomic_json(options.output,doc)
    storage.checkpoint_path(options.output).unlink();observations.history_path(options.output).unlink()
    Path(str(options.output)+'.attempts.json').unlink();before=options.output.read_bytes()
    work=storage.read_work(options.output,URL,'pickup')
    ledger=observations.prepare_history(options.output,URL,'pickup',work)
    assert not ledger['snapshots'] and options.output.read_bytes()==before
    ref=ledger['undated_legacy_artifacts'][0];index=storage.json_artifact(ref)
    assert 'result' not in index['metadata'] and observations.read_capture(ref)==doc
    assert storage.validate_capture(observations.read_capture(ref),URL,'pickup')['all_done']


def test_legacy_missing_detail_blob_preserves_exact_bytes_without_blocking_repair(tmp_path,monkeypatch):
    install(monkeypatch);options=args(tmp_path);scraper.scrape(options)
    doc=json.loads(options.output.read_text());doc.pop('observation')
    proof=storage.json_artifact(doc['completion']['artifact']);proof.pop('observation');proof.pop('observation_system')
    doc['completion']['artifact']=storage.archive(options.output,'catalog','legacy-proof',proof)
    doc.pop('runtime_receipt');storage.seal_capture(doc,options.output,'legacy');atomic_json(options.output,doc)
    storage.checkpoint_path(options.output).unlink();observations.history_path(options.output).unlink()
    Path(str(options.output)+'.attempts.json').unlink()
    Path(doc['result'][0]['option_receipt']['path']).unlink();before=options.output.read_bytes()
    work=storage.read_work(options.output,URL,'pickup')
    ledger=observations.prepare_history(options.output,URL,'pickup',work)
    assert Path(ledger['undated_legacy_artifacts'][0]['path']).read_bytes()==before
    client=install(monkeypatch);scraper.scrape(args(tmp_path,run_id='repaired'))
    assert client.posts==['100','100'] and fleet.harvest_metrics(options.output,TARGET)['artifact_complete']


def test_missing_or_corrupt_history_stops_before_backend(tmp_path,monkeypatch):
    client=install(monkeypatch);options=args(tmp_path);scraper.scrape(options);client.health.reset_mock()
    path=observations.history_path(options.output);path.unlink()
    with pytest.raises(CheckpointError,match='history_missing'):scraper.scrape(args(tmp_path))
    path.write_text('{bad')
    with pytest.raises(CheckpointError):scraper.scrape(args(tmp_path))
    assert path.read_text()=='{bad';client.health.assert_not_called()


def test_initial_attempt_write_failure_stops_before_backend(tmp_path,monkeypatch):
    client=install(monkeypatch)
    monkeypatch.setattr(scraper,'atomic_json',Mock(side_effect=OSError('disk full')))
    with pytest.raises(OSError,match='disk full'):scraper.scrape(args(tmp_path))
    client.health.assert_not_called();client.open_tab.assert_not_called()


@pytest.mark.parametrize('field',['history_path','observation_id','inventory_id'])
def test_changed_pointer_cannot_satisfy_fleet_completion(tmp_path,monkeypatch,field):
    install(monkeypatch);options=args(tmp_path);scraper.scrape(options)
    doc=json.loads(options.output.read_text());doc['observation'][field]='changed';atomic_json(options.output,doc)
    assert not fleet.harvest_metrics(options.output,TARGET)['artifact_complete']
