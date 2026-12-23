from copy import deepcopy
import json
from pathlib import Path

from scrape_paytronix_menu import parser, run
from paytronix_lifecycle import now, replay, validate_publication
from paytronix_contract import PaytronixError
from test_paytronix_contract import CONTEXT
from test_paytronix_data import DETAIL, TIER
import pytest

ITEM = DETAIL["body"]["id"]


class Health:
    def raise_for_status(self):
        pass

    def json(self):
        return {"backend": "official-camoufox", "headless": False}


class Client:
    proxy = {"host": "test.invalid", "port": 8080, "username": "test", "password": "test"}
    server = "http://localhost"
    egress_evidence = {"verified": True}
    route_verified = True

    def __init__(self):
        self.tab = None

    def current_tab(self):
        return self.tab

    def open_tab(self, *_):
        self.tab = "owned-tab"
        return self.tab

    def close_session(self, strict):
        assert strict
        self.tab = None


class Browser:
    def __init__(self, _client, _tab, context, _timeout):
        self.context = context
        self.item = None

    def require_accepted(self, *, detail_id=None):
        assert self.item == detail_id
        return {"url": self.context["source_url"], "setup": False, "mode": "Takeout",
                "time": "in 2 minutes", "date": "", "tier_ready": True, "observed_at": now(),
                "modal_count": int(bool(detail_id)), "detail_id": detail_id,
                "app_ids": [self.context["app_id"]]}

    prepare = require_accepted

    def read(self, kind, _item_id):
        return {**deepcopy(TIER if kind == "catalog" else DETAIL),
                "started_at": now(), "finished_at": now()}

    def open_detail(self, item, _catalog):
        self.item = item["id"]
        return self.require_accepted(detail_id=self.item)

    def close_detail(self):
        self.item = None


def test_minimal_worker_persists_valid_partial_and_deduplicates_observation(tmp_path, monkeypatch):
    monkeypatch.setattr("scrape_paytronix_menu.requests.get", lambda *a, **k: Health())
    output = tmp_path / "pickup.json"
    args = parser().parse_args([CONTEXT["source_url"], str(output), "--app-id", CONTEXT["app_id"], "--item-id", ITEM])
    client = Client()
    assert run(args, client=client, browser_class=Browser) == 0 and client.current_tab() is None
    publication = json.loads(output.read_bytes())
    progress = validate_publication(publication, 24)
    assert not progress["menu_complete"] and progress["captured"] == 1
    assert progress["unsupported_items"] == [ITEM]
    history = json.loads(Path(str(output) + ".observations.json").read_bytes())
    assert len(history["snapshots"]) == 2 and len(history["inventories"]) == 1
    forged = {**publication["catalog_receipt"], "native": deepcopy(publication["catalog_receipt"]["native"])}
    forged["native"]["before"]["mode"] = "Delivery"
    with pytest.raises(PaytronixError, match="context_mismatch"):
        replay(forged, CONTEXT, 24)


def test_interrupted_item_receipt_survives_fresh_session_and_is_not_renewed(tmp_path, monkeypatch):
    monkeypatch.setattr("scrape_paytronix_menu.requests.get", lambda *a, **k: Health())
    output = tmp_path / "pickup.json"
    args = parser().parse_args([CONTEXT["source_url"], str(output), "--app-id", CONTEXT["app_id"], "--item-id", ITEM])

    class InterruptedBrowser(Browser):
        def close_detail(self):
            raise KeyboardInterrupt()

    assert run(args, client=Client(), browser_class=InterruptedBrowser) == 130
    checkpoint = Path(str(output) + ".checkpoint.json")
    evidence = json.loads(checkpoint.read_bytes())["receipts"][ITEM]

    class CachedBrowser(Browser):
        def open_detail(self, *_):
            raise AssertionError("Fresh compatible detail should be reused")

    assert run(args, client=Client(), browser_class=CachedBrowser) == 0
    assert json.loads(checkpoint.read_bytes())["receipts"][ITEM] == evidence
    assert json.loads(output.read_bytes())["new_captured"] == 0


def test_expiry_and_price_change_reject_saved_receipt(tmp_path, monkeypatch):
    from datetime import timedelta
    from paytronix_contract import timestamp
    from paytronix_lifecycle import reconcile_details

    monkeypatch.setattr("scrape_paytronix_menu.requests.get", lambda *a, **k: Health())
    output = tmp_path / "pickup.json"
    args = parser().parse_args([CONTEXT["source_url"], str(output), "--app-id", CONTEXT["app_id"], "--item-id", ITEM])
    assert run(args, client=Client(), browser_class=Browser) == 0
    publication = json.loads(output.read_bytes())
    receipt = publication["receipts"][ITEM]
    with pytest.raises(PaytronixError, match="expired_receipt"):
        replay(receipt, CONTEXT, 1, publication["catalog"]["items"][ITEM],
               clock=timestamp(receipt["packet"]["started_at"]) + timedelta(hours=2))
    catalog = publication["catalog"]
    catalog["items"][ITEM]["display_price"] = "21.99"
    assert not reconcile_details(publication["receipts"], CONTEXT, catalog, 24)



def test_natively_selected_scheduled_mode_or_wrong_app_fails_pickup_proof():
    from paytronix_browser import accepted

    native = Browser(None, None, CONTEXT, 1).require_accepted()
    assert accepted(native, CONTEXT)
    assert not accepted({**native, "app_ids": ["0" * 24]}, CONTEXT)
    assert not accepted({**native, "date": "Tomorrow"}, CONTEXT)
    assert not accepted({**native, "time": "Closed"}, CONTEXT)
