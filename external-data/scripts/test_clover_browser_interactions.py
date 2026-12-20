"""Native blocker cleanup, durable snapshots and no automatic re-click loop."""
import copy
import json
from pathlib import Path
from unittest.mock import Mock

import pytest

import clover_discovery as discovery
from clover_browser_interactions import dismiss_known_blockers
from clover_capture_control import classify
from clover_catalog import CatalogNotReady, prepare_capture
from clover_capture_storage import read_json_artifact, validate_inventory_proof
from menu_browser_interactions import InteractionError
from menu_capture_control import Pacing
import scrape_clover_menu as scraper
from test_clover_catalog import SOURCE,tiny_snapshot

OFFER={'kind':'delivery_offer','selector':'[role="dialog"] button:text-is("Not today")'}


def test_shared_dismissal_verifies_delivery_offer_with_native_click():
    client=Mock();client.evaluate.side_effect=[OFFER,None]
    assert dismiss_known_blockers(client,'owned')==[OFFER]
    assert [c.args for c in client.click.call_args_list]==[('owned',OFFER['selector'])]
    client.press.assert_not_called()


def test_stuck_offer_is_not_clicked_repeatedly(monkeypatch):
    monkeypatch.setattr('menu_browser_interactions.time.sleep',lambda _:None)
    client=Mock();client.evaluate.return_value=OFFER
    with pytest.raises(InteractionError,match='did not close'):dismiss_known_blockers(client,'owned')
    client.click.assert_called_once_with('owned',OFFER['selector'])
    assert classify(InteractionError('stuck'))['kind']=='browser_interaction_error'
    assert classify(InteractionError('stuck'))['reason']=='stuck'
    assert not classify(InteractionError('stuck'))['retryable']


def test_no_recognized_blocker_generates_no_input():
    client=Mock();client.evaluate.return_value=None
    assert dismiss_known_blockers(client,'owned')==[]
    client.click.assert_not_called();client.press.assert_not_called()


def test_blocked_evidence_cannot_be_rebuilt_as_a_completed_catalog():
    with pytest.raises(CatalogNotReady,match='blocker is still visible'):
        prepare_capture({**tiny_snapshot(),'known_blocker':OFFER},SOURCE)


def test_late_offer_is_archived_then_cleared_and_inventory_restabilizes(tmp_path,monkeypatch):
    snapshot=tiny_snapshot();blocked={**snapshot,'known_blocker':OFFER}
    client=Mock();client.evaluate.side_effect=[snapshot,blocked,snapshot,snapshot,snapshot]
    seen=[]
    def dismiss(client,tab):
        progress=json.loads((tmp_path/'raw.json.discovery.json').read_text())
        assert progress['observations'][-1]['status']=='received'
        assert read_json_artifact(progress['observations'][-1]['artifact'])==blocked
        seen.append(tab)
        return [OFFER]
    monkeypatch.setattr(discovery,'dismiss_known_blockers',dismiss)
    capture,_=scraper.wait_for_catalog(client,'owned',SOURCE,output=tmp_path/'raw.json',
        pacing=Pacing({'static_discovery':0}))
    validate_inventory_proof(capture)
    proof=read_json_artifact(capture['completion']['artifact'])
    assert [o['status'] for o in proof['observations']]==['validated','blocker_cleared','validated','validated','validated']
    assert seen==['owned']


def test_failed_dismissal_preserves_partial_evidence_without_completion(tmp_path,monkeypatch):
    client=Mock();client.evaluate.return_value={**tiny_snapshot(),'known_blocker':OFFER}
    monkeypatch.setattr(discovery,'dismiss_known_blockers',Mock(side_effect=InteractionError('still visible')))
    with pytest.raises(InteractionError):
        scraper.wait_for_catalog(client,'owned',SOURCE,output=tmp_path/'raw.json')
    progress=json.loads((tmp_path/'raw.json.discovery.json').read_text())
    assert progress['complete'] is False and progress['observations'][0]['artifact']
    assert not (tmp_path/'raw.json').exists()
