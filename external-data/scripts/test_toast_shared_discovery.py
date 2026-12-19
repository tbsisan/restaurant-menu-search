"""Toast static coverage, immutable evidence and queue safety; entirely offline."""
import copy
import json
from pathlib import Path
from unittest.mock import Mock

import pytest
import requests

import toast_discovery as discovery
from menu_capture_storage import read_artifact, atomic_json
from test_toast_graphql_integration import setup_run, toast, URL
import orchestrate_toast_harvests as orchestrator
from toast_test_support import inventory_snapshot

POLICY = {'max_observations': 8, 'min_observations': 3, 'stable_frames': 2, 'timeout_s': 15}


@pytest.fixture(autouse=True)
def no_wait(monkeypatch):
    monkeypatch.setattr(toast.time, 'sleep', lambda _: None)


def cards(*ids):
    return [{'item_id': value, 'section': 'Main', 'name': value, 'price': '$5'} for value in ids]


class Snapshots:
    def __init__(self, frames):
        self.frames = frames
        self.reads = 0
        self.scroll = Mock(side_effect=AssertionError('static discovery must not scroll'))
        self.click = Mock(side_effect=AssertionError('static discovery must not click'))

    def evaluate(self, tab, expression):
        assert expression == 'snapshot'
        value = self.frames[min(self.reads, len(self.frames)-1)]
        self.reads += 1
        if isinstance(value, BaseException):
            raise value
        return copy.deepcopy(value)


def collect(tmp_path, frames, **kwargs):
    return discovery.discover_menu(Snapshots(frames), 'tab', 'snapshot', tmp_path/'toast.json', URL, URL,
                                    policy=kwargs.pop('policy', POLICY), **kwargs)


def document(entries, proof):
    return {'source_url': URL, 'result': entries, 'harvest': {'discovery': {**proof, 'final_artifact': proof['artifact']}}}


def test_late_missing_items_wait_for_full_structured_coverage_and_stability(tmp_path):
    full = inventory_snapshot(cards('one', 'two'), URL)
    partial = {**full, 'cards': cards('one')}
    result, proof = collect(tmp_path, [partial]*3+[full])
    assert len(result) == 2
    accepted = json.loads(read_artifact(proof['artifact']))
    assert accepted['traversal']['frames'] == 6
    assert accepted['traversal']['observation_trace'][0]['extraction']['coverage']['missing_item_ids'] == ['two']
    assert discovery.verified_discovery(document(result, proof), require_final=True)
    progress = json.loads((tmp_path/'toast.json.discovery.json').read_text())
    assert progress['complete'] and progress['coverage']['expected_items'] == 2


def test_structured_inventory_changes_reset_stability_even_with_same_dom_count(tmp_path):
    first = inventory_snapshot(cards('one'), URL)
    full = inventory_snapshot(cards('one', 'two'), URL)
    late_structure = {**full, 'cards': cards('one')}
    _, proof = collect(tmp_path, [first]*2+[late_structure, full])
    accepted = json.loads(read_artifact(proof['artifact']))
    assert accepted['traversal']['frames'] == 6


def test_featured_only_occurrence_cannot_fill_an_ordinary_category_gap(tmp_path):
    full = inventory_snapshot(cards('one', 'two'), URL)
    full['cards'][1]['section'] = 'Featured Items'
    checks = discovery.coverage(full, URL, URL)
    assert checks['missing_item_ids'] == [] and checks['missing_category_items']
    with pytest.raises(toast.InteractionError, match='missing_category_items'):
        collect(tmp_path, [full])


@pytest.mark.parametrize('damage', ['no-jsonld', 'malformed-jsonld', 'foreign-jsonld', 'missing-heading', 'blank-name', 'unexpected-item'])
def test_structural_and_rendered_gaps_cannot_be_accepted(tmp_path, damage):
    snapshot = inventory_snapshot(cards('one', 'two'), URL)
    if damage == 'no-jsonld': snapshot['jsonld'] = []
    elif damage == 'malformed-jsonld': snapshot['jsonld'] = ['{']
    elif damage == 'foreign-jsonld': snapshot['jsonld'] = [snapshot['jsonld'][0].replace('malekalkabob.com', 'other.example')]
    elif damage == 'missing-heading': snapshot['headings'] = []
    elif damage == 'blank-name': snapshot['cards'][0]['name'] = ''
    else: snapshot['cards'] += cards('unexpected')
    with pytest.raises(toast.InteractionError, match='discovery incomplete'):
        collect(tmp_path, [snapshot])
    assert not list(tmp_path.glob('*-raw/toast-discovery/*.json'))


def test_unpriced_items_are_preserved_and_reported_instead_of_dropped(tmp_path):
    rows = cards('one', 'unpriced')
    rows[1]['price'] = None
    result, proof = collect(tmp_path, [inventory_snapshot(rows, URL)])
    accepted = json.loads(read_artifact(proof['artifact']))
    assert len(result) == 2 and accepted['coverage']['unpriced_item_ids'] == ['unpriced']
    assert discovery.verified_discovery(document(result, proof))


@pytest.mark.parametrize('name,count,categories', [('avenue', 139, 12), ('malek', 230, 20)])
def test_saved_large_menu_snapshots_have_full_item_and_category_coverage(name, count, categories):
    path = Path(__file__).with_name('fixtures')/'toast-discovery'/(name+'.json')
    if not path.parent.exists():
        pytest.skip('Local Toast discovery snapshots are unavailable')
    snapshot = json.loads(path.read_text())
    checks = discovery.coverage(snapshot, snapshot['source_url'], snapshot['source_url'])
    assert checks['complete'] and checks['expected_items'] == checks['rendered_items'] == count
    assert checks['expected_categories'] == categories and len(checks['unpriced_item_ids']) == 1


def test_source_or_dining_option_change_is_not_accepted(tmp_path):
    snapshot = inventory_snapshot(cards('one'), URL.split('?')[0]+'?diningOption=delivery')
    with pytest.raises(toast.InteractionError, match='source_changed'):
        discovery.discover_menu(Snapshots([snapshot]), 'tab', 'snapshot', tmp_path/'toast.json',
                                URL.split('?')[0]+'?diningOption=takeout', URL, policy=POLICY)


def test_verified_branded_redirect_and_legacy_root_order_page_are_supported(tmp_path):
    snapshot = inventory_snapshot(cards('one'), URL)
    mirror = 'https://order.toasttab.com/online/'+URL.split('/order/')[1].split('?')[0]
    assert discovery.coverage(snapshot, mirror, URL)['complete']
    snapshot['signature']['hasToastAsset'] = False
    assert not discovery.coverage(snapshot, mirror, URL)['complete']
    legacy = inventory_snapshot(cards('one'), 'https://fixture.example/order?diningOption=takeout')
    assert discovery.coverage(legacy, legacy['source_url'], legacy['source_url'])['complete']


@pytest.mark.parametrize('damage', ['missing', 'changed-bytes', 'changed-card', 'bad-ref', 'bad-stability'])
def test_completion_revalidates_discovery_evidence_without_mutating_menu(tmp_path, damage):
    result, proof = collect(tmp_path, [inventory_snapshot(cards('one'), URL)])
    doc = document(result, proof)
    if damage == 'missing': Path(proof['artifact']['path']).unlink()
    elif damage == 'changed-bytes': Path(proof['artifact']['path']).write_text('{}')
    elif damage == 'changed-card': doc['result'][0]['price'] = '$999'
    elif damage == 'bad-ref': doc['harvest']['discovery']['artifact'] = {'path': []}
    else:
        accepted = json.loads(read_artifact(proof['artifact']))
        accepted['traversal']['stable_frames'] = 0
        doc['harvest']['discovery']['artifact'] = atomic_json(tmp_path/'bad-proof.json', accepted)
    before = copy.deepcopy(doc)
    assert not discovery.verified_discovery(doc, require_final=True)
    assert doc == before


def test_incomplete_refresh_cannot_replan_or_overwrite_accepted_state(tmp_path, monkeypatch):
    args, _, _, _ = setup_run(tmp_path, monkeypatch)
    args.discovery_policy = POLICY
    toast.scrape(args)
    old = args.output.read_bytes()
    proof = json.loads(old)['harvest']['discovery']
    old_proof = read_artifact(proof['artifact'])
    args, _, _, _ = setup_run(tmp_path, monkeypatch)
    args.discovery_policy = POLICY
    factory = toast.CamoufoxRestClient
    def browser(*a):
        client = factory(*a)
        evaluate = client.evaluate.side_effect
        def partial(tab, js, **kw):
            value = evaluate(tab, js, **kw)
            if js == toast.DISCOVERY_SNAPSHOT_JS:
                value['cards'] = value['cards'][:1]
            return value
        client.evaluate.side_effect = partial
        return client
    monkeypatch.setattr(toast, 'CamoufoxRestClient', browser)
    planner, details = Mock(), Mock()
    monkeypatch.setattr(toast, 'select_batch', planner)
    monkeypatch.setattr(toast, 'capture_item_options', details)
    with pytest.raises(toast.InteractionError, match='discovery incomplete'):
        toast.scrape(args)
    assert args.output.read_bytes() == old and read_artifact(proof['artifact']) == old_proof
    progress = json.loads(Path(str(args.output)+'.discovery.json').read_text())
    assert not progress['complete'] and progress['coverage']['missing_item_ids']
    planner.assert_not_called()
    details.assert_not_called()


@pytest.mark.parametrize('error', [requests.ConnectionError('lost'), KeyboardInterrupt()])
def test_interrupted_initial_discovery_preserves_observations_and_prior_menu(tmp_path, monkeypatch, error):
    args, _, _, _ = setup_run(tmp_path, monkeypatch)
    args.discovery_policy = POLICY
    toast.scrape(args)
    old = args.output.read_bytes()
    factory = toast.CamoufoxRestClient
    def browser(*a):
        client = factory(*a)
        evaluate = client.evaluate.side_effect
        count = []
        def failing(tab, js, **kw):
            if js == toast.DISCOVERY_SNAPSHOT_JS:
                count.append(1)
                if len(count) == 2:
                    raise error
            return evaluate(tab, js, **kw)
        client.evaluate.side_effect = failing
        return client
    monkeypatch.setattr(toast, 'CamoufoxRestClient', browser)
    monkeypatch.setattr(toast, 'recover_capture_context', Mock(return_value=None))
    with pytest.raises(KeyboardInterrupt if isinstance(error, KeyboardInterrupt) else RuntimeError):
        toast.scrape(args)
    assert args.output.read_bytes() == old
    progress = json.loads(Path(str(args.output)+'.discovery.json').read_text())
    assert progress['observed_items'] and not progress['complete']
    assert progress['traversal']['stop_reason'] == ('interrupted' if isinstance(error, KeyboardInterrupt) else 'browser_error')


def test_discovery_progress_write_failure_stops_before_next_read_or_details(tmp_path, monkeypatch):
    args, _, clients, _ = setup_run(tmp_path, monkeypatch)
    monkeypatch.setattr(discovery, 'atomic_json', Mock(side_effect=OSError('disk full')))
    details = Mock()
    monkeypatch.setattr(toast, 'capture_item_options', details)
    with pytest.raises(OSError):
        toast.scrape(args)
    assert sum(call.args[1] == toast.DISCOVERY_SNAPSHOT_JS for call in clients[0].evaluate.call_args_list) == 1
    assert not args.output.exists()
    clients[0].scroll.assert_not_called()
    details.assert_not_called()


def test_changed_end_inventory_retains_item_receipts_without_claiming_complete(tmp_path, monkeypatch):
    args, items, _, _ = setup_run(tmp_path, monkeypatch)
    args.discovery_policy = POLICY
    capture = toast.capture_item_options
    def changed(*a, **kw):
        result = capture(*a, **kw)
        items[0]['price'] = '$999'
        return result
    monkeypatch.setattr(toast, 'capture_item_options', changed)
    with pytest.raises(RuntimeError, match='inventory changed'):
        toast.scrape(args)
    document = json.loads(args.output.read_text())
    assert not document['complete'] and document['harvest']['progress']['successful'] == 2
    assert 'final_artifact' not in document['harvest']['discovery']
    assert document['harvest']['control_stages']['inventory_end']['attempts'][0]['kind'] == 'toast_inventory_changed'
    assert not orchestrator.harvest_metrics(args.output)['artifact_complete']


def test_missing_proof_triggers_fresh_discovery_without_refetching_valid_options(tmp_path, monkeypatch):
    args, _, clients, _ = setup_run(tmp_path, monkeypatch)
    args.discovery_policy = POLICY
    toast.scrape(args)
    proof = json.loads(args.output.read_text())['harvest']['discovery']
    Path(proof['artifact']['path']).unlink()
    assert not orchestrator.harvest_metrics(args.output)['artifact_complete']
    toast.scrape(args)
    assert clients[1].api_items == []
    assert orchestrator.harvest_metrics(args.output)['artifact_complete']


def test_terminal_failure_block_requires_verified_inventory(tmp_path, monkeypatch):
    args, _, _, fail = setup_run(tmp_path, monkeypatch)
    args.discovery_policy = POLICY
    fail[0] = True
    toast.scrape(args)
    toast.scrape(args)
    assert orchestrator.terminal_failure_blocks(orchestrator.harvest_metrics(args.output))
    doc = json.loads(args.output.read_text())
    doc['harvest'].pop('discovery')
    atomic_json(args.output, doc)
    assert not orchestrator.terminal_failure_blocks(orchestrator.harvest_metrics(args.output))


def test_legacy_successes_remain_readable_but_need_inventory_verification_for_completion(tmp_path):
    path = tmp_path/'legacy.json'
    path.write_text(json.dumps({'source_url': URL, 'complete': True, 'result': [
        {'item_id': 'old', 'modal_capture_status': 'confirmed_optionless', 'option_groups': []}]}))
    metrics = orchestrator.harvest_metrics(path)
    assert metrics['successful'] == 1 and not metrics['artifact_complete']
    assert not metrics['inventory_complete']


@pytest.mark.parametrize('proof', [[], {'schema_version': 99, 'method': discovery.METHOD, 'complete': True, 'artifact': {}},
                                    {'schema_version': 1, 'method': discovery.METHOD, 'complete': True, 'artifact': []}])
def test_bad_discovery_container_preserves_checkpoint_before_backend_contact(tmp_path, monkeypatch, proof):
    from menu_capture_storage import CheckpointError
    args, _, clients, _ = setup_run(tmp_path, monkeypatch)
    args.output.write_text(json.dumps({'source_url': URL, 'result': [], 'harvest': {'discovery': proof}}))
    original = args.output.read_bytes()
    with pytest.raises(CheckpointError):
        toast.scrape(args)
    assert args.output.read_bytes() == original
    clients[0].health.assert_not_called()
