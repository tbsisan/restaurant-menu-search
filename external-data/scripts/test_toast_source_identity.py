"""Offline Toast redirect and source-identity regressions from the 16 Dec midday run."""
import json
from unittest.mock import Mock

import pytest

from menu_capture_storage import CheckpointError, atomic_json, read_artifact
from menu_observation_history import read_history
import orchestrate_toast_harvests as fleet
import toast_discovery as discovery
import toast_observation_history as observations
from toast_capture_storage import read_toast_checkpoint
from toast_test_support import inventory_snapshot
from test_toast_graphql_integration import URL, setup_run, toast
from test_toast_shared_discovery import POLICY, Snapshots, cards

SLUG = 'bowl-appetit-22735-michigan-ave'
REQUESTED = f'https://order.toasttab.com/online/{SLUG}?diningOption=takeout'
REDIRECT = f'https://bowlappetit.toast.site/order/{SLUG}?diningOption=takeout'
SIGNATURE = {'readyState': 'interactive', 'hasFulfillmentPanel': True, 'hasItemCard': True,
             'hasToastAsset': False, 'title': 'Order Online | Bowl Appetit - 22735 MICHIGAN AVE'}


@pytest.fixture(autouse=True)
def no_wait(monkeypatch):
    monkeypatch.setattr(toast.time, 'sleep', lambda _: None)


def test_toast_site_redirect_from_target_through_receipt_verification(tmp_path):
    client = Mock()
    client.evaluate.side_effect = [{'url': REDIRECT}, SIGNATURE]
    target = toast.verify_tab_target(client, 'tab', REQUESTED)
    assert target['status'] == 'match'
    snapshot = inventory_snapshot(cards('one'), REDIRECT)
    snapshot['signature'] = SIGNATURE
    result, proof = discovery.discover_menu(Snapshots([snapshot]), 'tab', 'snapshot',
                                            tmp_path/'menu.json', REQUESTED, target['url'], policy=POLICY)
    assert discovery.verified_discovery({'source_url': REQUESTED, 'result': result, 'harvest': {'discovery': proof}})


def test_hosted_route_waits_for_cards_before_accepting():
    client = Mock()
    client.evaluate.side_effect = [{'url': REDIRECT}, {**SIGNATURE, 'hasItemCard': False},
                                   {'url': REDIRECT}, SIGNATURE]
    assert toast.verify_or_wait_branded_target(client, 'tab', REQUESTED)['status'] == 'match'
    assert client.evaluate.call_count == 4


@pytest.mark.parametrize('url,changes', [
    (REDIRECT.replace('toast.site', 'toast.site.example'), {}),
    (REDIRECT.replace('.toast.site', 'toast.site'), {}),
    (REDIRECT.replace('bowlappetit.', 'user@bowlappetit.'), {}),
    (REDIRECT.replace('https:', 'http:'), {}),
    (REDIRECT.replace('/order/', '/foo/order/'), {}),
    (REDIRECT.replace(SLUG, 'unrelated'), {}),
    (REDIRECT.replace('takeout', 'delivery'), {}),
    (REDIRECT.split('?')[0], {}),
    (REDIRECT, {'hasFulfillmentPanel': False}),
    (REDIRECT, {'hasItemCard': False}),
])
def test_toast_site_without_asset_still_requires_store_mode_and_dom(url, changes):
    signature = {**SIGNATURE, **changes}
    client = Mock()
    client.evaluate.side_effect = [{'url': url}, signature]
    assert toast.verify_tab_target(client, 'tab', REQUESTED)['status'] == 'mismatch'
    if url.startswith('https:') and '/foo/' not in url:
        snapshot = inventory_snapshot(cards('one'), url)
        snapshot['signature'] = signature
        assert 'source_changed' in discovery.coverage(snapshot, REQUESTED, url)['reasons']


def test_existing_empty_history_ignores_only_google_referral_token(tmp_path):
    output = tmp_path/'menu.json'
    url = 'https://order.toasttab.com/online/modern-greek-and-salad-bar-22001-michigan-ave-ste-120?diningOption=takeout'
    old = url.replace('?', '?rwg_token=abc&')
    original = observations.prepare_history(output, old)
    before = observations.history_path(output).read_bytes()
    assert observations.prepare_history(output, url) == original
    assert observations.prepare_history(output, url+'&rwg_token=xyz') == original
    assert observations.history_path(output).read_bytes() == before


def test_token_removal_resumes_populated_checkpoint_and_preserves_original_evidence(tmp_path, monkeypatch):
    args, _, clients, _ = setup_run(tmp_path, monkeypatch)
    args.url = URL.replace('?', '?rwg_token=abc&')
    toast.scrape(args)
    history_path = observations.history_path(args.output)
    original = read_history(history_path)
    prior = read_toast_checkpoint(args.output, source_url=URL)
    assert prior['source_url'] == args.url
    assert fleet.harvest_metrics(args.output, source_url=URL)['artifact_complete']
    args.url = URL
    toast.scrape(args)
    assert clients[1].api_items == []
    updated = read_history(history_path)
    assert updated['scope'] == original['scope']
    assert updated['snapshots'][:2] == original['snapshots']
    assert len(updated['snapshots']) == 4
    assert updated['snapshots'][-1]['context']['requested_source_url'] == URL
    assert json.loads(read_artifact(prior['harvest']['discovery']['artifact']))['requested_source_url'] == prior['source_url']
    assert read_toast_checkpoint(args.output)['source_url'] == URL
    assert fleet.harvest_metrics(args.output, source_url=URL)['artifact_complete']


@pytest.mark.parametrize('key', ['provider', 'order_mode', 'restaurant_id'])
def test_matching_url_cannot_override_inconsistent_history_scope(tmp_path, key):
    output = tmp_path/'menu.json'
    history = observations.prepare_history(output, URL+'&rwg_token=abc')
    history['scope'][key] = 'other'
    atomic_json(observations.history_path(output), history)
    with pytest.raises(CheckpointError, match='scope mismatch'):
        observations.prepare_history(output, URL)


@pytest.mark.parametrize('other', [
    URL.replace('takeout', 'delivery'), URL.split('?')[0], URL+'&diningOption=delivery',
    URL.replace('malekalkabob.com', 'other.example'), URL.replace('malek-al-kabob', 'other'),
    URL+'&menu=special', URL+'#lunch', URL+'&rwg_token_extra=123',
])
def test_token_does_not_hide_source_drift(tmp_path, other):
    output = tmp_path/'menu.json'
    old = URL+'&rwg_token=abc'
    observations.prepare_history(output, old)
    atomic_json(output, {'source_url': old, 'result': []})
    before = observations.history_path(output).read_bytes()
    with pytest.raises(CheckpointError, match='scope mismatch'):
        observations.prepare_history(output, other)
    with pytest.raises(CheckpointError, match='checkpoint_source_url_mismatch'):
        read_toast_checkpoint(output, source_url=other)
    assert observations.history_path(output).read_bytes() == before
