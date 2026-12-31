"""Revalidate explicitly selected, already imported visits from an idle campaign.

No navigation, new visit, or change to worker evidence. Preview by default.
"""
from __future__ import annotations

import argparse
import ast
from contextlib import closing
import hashlib
import json
from pathlib import Path
import re

from menu_capture_storage import atomic_json
import menu_harvest_orchestrator_core as core
import shallow_catalog as catalog
import shallow_harvest as harvest
import shallow_lookahead as calendar
from shallow_partial import toast_subset, verified_subset
import supervise_shallow_campaign as campaign
from shallow_batches import Campaign
from supervise_shallow_campaign import read


def grubhub_diagnosis(attempt, target, receipt):
    """Explain legacy control failures using only that attempt's recorded observations."""
    from grubhub_capture_control import restaurant_identity
    from grubhub_control_evidence import RAW, diagnostics, selection_kind, timeout_kind

    path = attempt / "worker.log"
    with path.open("rb") as log:
        log.seek(max(0, path.stat().st_size - 16384))
        text = log.read().decode(errors="replace")
    store = restaurant_identity(target["url"])
    failure = receipt["failure_kind"]
    if (not store or store != target.get("store_id") or target["url"] not in text
            or str(attempt) not in text or "'--order-mode', 'pickup'" not in text
            or "challenge timed out" in text.lower()):
        raise ValueError("Missing matching Grubhub worker log")
    proof = {}
    if failure == "order_controls_timeout":
        line, = re.findall(r"^grubhub_order_mode\.OrderControlsTimeout: [^{\n]+(\{[^\n]{1,1024}\})$", text, re.M)
        state = diagnostics(ast.literal_eval(line))
        if state.get("restaurant_id") != store:
            raise ValueError("Unrelated Grubhub timeout")
        reason = timeout_kind(state)
    elif failure == "pickup_selection_unverified":
        mode, = re.findall(r"^RuntimeError: Grubhub order mode did not settle to pickup "
                           r"\(selected=None, offered=\[\], actionable=\[\], pickup_header=False, "
                           r"delivery_header=False, last_request_mode=(PICKUP|DELIVERY), "
                           r"blocked=False, clicked=False, preorder_applied=False(?:, pickup_switched=False, "
                           r"next_pickup_header=False, [^\n]*dialog_visible=False)?\)$", text, re.M)
        state = dict(last_request_mode=mode, offered=[], selected=None)
        reason = selection_kind(state)
    elif failure == "CalledProcessError" and re.search(r"502 Server Error: [^\n]*/tabs/[^/\s]+/scroll", text):
        progress = attempt / RAW / "grubhub-discovery-progress.json"
        dom = read(progress)
        observed = dom["scroll_diagnostics"]["restaurant_id"]
        if (dom["source_url"] != target["url"] or dom["order_mode"] != "pickup"
                or dom["traversal"]["stop_reason"] != "browser_error"
                or not re.fullmatch(r"[a-f0-9]{32}", dom["run_id"])
                or f"'--run-id', '{dom['run_id']}'" not in text
                or not re.fullmatch(r"[0-9]+", observed) or observed == store):
            raise ValueError("No proof of a Grubhub redirect")
        reason = "grubhub_branch_mismatch"
        state = dict(restaurant_id=observed)
        proof = dict(secondary="browser_scroll_bad_gateway", progress_sha256=harvest.evidence(attempt, progress))
    else:
        raise ValueError("Unsupported Grubhub diagnosis")
    if reason == failure:
        raise ValueError("No more specific Grubhub diagnosis")
    return dict(scope="failed", items=[], failure_kind=reason, finished_at=receipt["finished_at"],
                raw_path=str(path.relative_to(attempt.parent.parent)), raw_sha256=harvest.evidence(attempt, path),
                grubhub_controls=dict(state=state, **proof))


def replay(attempt, target, receipt, lookahead):
    """Run the current provider checks on the original files, never a hand-edited menu."""
    provider = target["provider"]
    if provider == "grubhub" and receipt["status"] == "failed":
        return grubhub_diagnosis(attempt, target, receipt)
    if receipt["status"] == "incomplete":
        subset = verified_subset(target, attempt, receipt)
        if subset:
            return subset
    if provider == "grubhub" and receipt["status"] == "incomplete":
        from shallow_grubhub import _read_inventory
        previous = read(attempt / "partial.json")
        raw = attempt.parent.parent / previous["raw_path"]
        if (previous["target"] != target or not raw.resolve().is_relative_to(attempt.resolve())
                or harvest.evidence(attempt, raw.resolve()) != previous["raw_sha256"]):
            raise ValueError("Grubhub evidence changed")
        run = read(raw)["extraction_notes"]["run_id"]
        doc = _read_inventory(attempt, target["url"], target["store_id"], run)
        if (attempt / doc["raw_path"] != raw or not doc["inventory_complete"]
                or doc["items"] != previous["items"] or not doc["overlap_resolution"]):
            raise ValueError("Unresolved or changed Grubhub inventory")
        if lookahead:
            doc["pickup_calendar"] = calendar.collect(provider, calendar.from_menu, target, doc, raw)
    elif (provider == "toast" and receipt["status"] == "failed"
          and receipt["failure_kind"] in ("toast_pickup_unverified", "toast_partial_catalog")):
        from shallow_toast import unverified_pickup_catalog
        doc = unverified_pickup_catalog(target, attempt / "toast.json.discovery.json")
        if not doc and receipt["failure_kind"] == "toast_partial_catalog" and not (attempt / "partial.json").exists():
            subset = toast_subset(target, attempt, receipt)
            if subset:
                return subset
        if not doc or doc.get("ordering_status") != "pickup_unverified":
            raise ValueError("Unresolved Toast inventory")
    elif (provider == "ubereats" and receipt["status"] == "failed"
          and receipt["failure_kind"] == "pickup_control_missing"):
        from shallow_ubereats import scheduled_pickup_failure
        reason = scheduled_pickup_failure(attempt, target)
        if not reason:
            raise ValueError("No verified schedule failure")
        # Reclassify only. A time conflict can never supply menu rows.
        notes = attempt / "evidence/pickup/notes.json"
        return dict(scope="failed", items=[], failure_kind=reason, finished_at=receipt["finished_at"],
                    raw_path=str(notes.relative_to(attempt.parent.parent)), raw_sha256=harvest.evidence(attempt, notes))
    else:
        raise ValueError("Unsupported recovery")
    if not harvest.prepare_publication(attempt, target, doc, receipt["duration_seconds"], receipt["finished_at"]):
        raise ValueError("Failed publication checks")
    return doc


def promote(conn, attempt, target, doc):
    """Keep the original visit ID and ingestion key so re-importing its receipt is a no-op."""
    key = catalog.listing_key(target["provider"], target["url"])
    receipt = read(attempt / "result.json")
    # A later, separately audited control retry may share the listing.
    # Resolve this receipt only within its original batch and branch.
    rows = conn.execute("SELECT * FROM visits WHERE listing_key=?", (key,)).fetchall()
    if any(r["canonical_id"] != target["canonical_id"] for r in rows):
        raise ValueError("Missing or shared catalog listing")
    rows = [r for r in rows if r["source"] == catalog._source(attempt.parent.parent)]
    if len(rows) != 1:
        raise ValueError("Missing or shared catalog listing")
    row = rows[0]
    meta = json.loads(row["metadata_json"])
    if (json.loads(row["target_json"]) != target or row["source"] != catalog._source(attempt.parent.parent)
            or meta.get("last_attempt") != receipt or receipt["target"] != target):
        raise ValueError("Original catalog visit differs from the batch receipt")
    status = {"catalog_only": "catalog_only", "pickup_inventory": "complete", "failed": "failed"}[doc["scope"]]
    if doc.get("inventory_complete") is False:
        if not doc["items"] or not doc.get("review_flags"):
            raise ValueError("Unverified partial menu")
        status = "partial"
        doc["failure_kind"] = doc.get("inventory_issue") or receipt["failure_kind"]
        if "raw_sha256" not in doc:
            doc["raw_sha256"] = harvest.evidence(attempt, (attempt.parent.parent / doc["raw_path"]).resolve())
        doc = catalog.reviewed_pickup_prices(target, doc)
    count = len(doc["items"])
    change = dict(job=attempt.name, visit=row["id"], provider=target["provider"], name=target["name"],
                  original=receipt["status"], status=status, rows=count, sha256=doc["raw_sha256"])
    stored = conn.execute("SELECT item_json FROM items WHERE visit_id=? ORDER BY id", (row["id"],)).fetchall()
    if status in ("failed", "partial"):
        change["failure_kind"] = doc["failure_kind"]
    if status == "partial":
        change.update(ordering_status=doc["ordering_status"], excluded=doc.get("excluded_rows", {}))
    if meta.get("recovery") == change and row["status"] == status:
        if (row["raw_sha256"] != change["sha256"] or row["raw_path"] != doc["raw_path"]
                or row["failure_kind"] != doc.get("failure_kind")
                or meta.get("grubhub_controls") != doc.get("grubhub_controls")
                or [json.loads(i[0]) for i in stored] != doc["items"]):
            raise ValueError("Previous recovery does not match saved evidence")
        return None
    if stored or row["status"] != receipt["status"] or row["failure_kind"] != receipt["failure_kind"]:
        raise ValueError("Cannot overwrite a different result")
    listing = harvest.provider_listing(doc, target["provider"])
    meta.update({k: v for k, v in doc.items() if k not in ("items", "target")})
    meta["recovery"] = change
    flags = list(dict.fromkeys([*filter(None, row["review_flags"].split("; ")), *doc.get("review_flags", [])]))
    conn.execute("""UPDATE visits SET status=?, ordering_status=?, failure_kind=?, review_flags=?,
                    observed_at=?, provider_name=?, provider_address=?, raw_path=?, raw_sha256=?,
                    metadata_json=? WHERE id=?""",
                 (status, doc.get("ordering_status"), doc.get("failure_kind"), "; ".join(flags),
                  catalog._utc(doc.get("observed_at") or doc.get("captured_at") or doc["finished_at"]),
                  listing["provider_name"], listing["provider_address"], doc["raw_path"],
                  doc["raw_sha256"], json.dumps(meta, ensure_ascii=False), row["id"]))
    conn.executemany("""INSERT INTO items(visit_id,item_id,dish,description,section,displayed_price,
                        availability_note,item_json) VALUES(?,?,?,?,?,?,?,?)""",
                     catalog._item_rows(row["id"], doc, None))
    return change


def recover(conn, root, cp, number, jobs, plan, *, apply=False):
    if cp["active"] or not 1 <= number <= len(cp["batches"]) or not jobs or len(set(jobs)) != len(jobs):
        raise ValueError("Select distinct jobs in a finished batch with the supervisor stopped")
    batch = campaign.directory(root, number)
    saved = cp["batches"][number - 1]
    manifest = batch / "pickup.jsonl"
    if hashlib.sha256(manifest.read_bytes()).hexdigest() != saved["sha256"]:
        raise ValueError("Batch manifest changed")
    roster = {t.row["provider"] + ":" + t.key: t.row for t in harvest.load_targets(manifest)}
    if any(plan.listings[t["listing_key"]] != t for t in roster.values()):
        raise ValueError("Batch differs from frozen plan")
    state = core.read_state(campaign.state_path(batch))
    checked = {}
    if (state["jobs"] or len(state["history"]) != saved["visits"]
            or campaign.pilot.audit(batch, state, roster, checked)
            or checked != read(batch / "audit.json")["jobs"]):
        raise ValueError("Batch did not pass the original worker audit")
    by_id = {j["job_id"]: j for j in state["history"]}
    pending = root / "recovery.pending.json"
    checkpoint = root / "campaign.json"
    changes = []
    with conn:
        conn.execute("BEGIN IMMEDIATE")
        actual = campaign.fingerprint(conn)
        # A crash between SQLite COMMIT and checkpoint replacement is recoverable
        # only if both the original checkpoint and the updated fingerprint match.
        if actual != cp["catalog"]:
            if not pending.exists():
                raise ValueError("Unexpected catalog change")
            journal = read(pending)
            if journal["before"] != cp or journal["after"]["catalog"] != actual:
                raise ValueError("Recovery journal mismatch")
            cp = journal["after"]
            if apply:
                atomic_json(checkpoint, cp)
                pending.unlink()
        for jid in jobs:
            if jid not in checked or checked[jid]["verified_opens"] != 1:
                raise ValueError(f"Missing verified visit {jid}")
            job = by_id[jid]
            target = roster[job["target_key"]]
            attempt = batch / "shallow" / target["provider"] / target["canonical_id"] / "attempts" / jid
            if Path(job["done_file"]) != attempt / "result.json" or read(attempt / "target.json") != target:
                raise ValueError("Attempt does not belong to the original job")
            doc = replay(attempt, target, read(attempt / "result.json"), saved.get("lookahead"))
            change = promote(conn, attempt, target, doc)
            if change:
                changes.append(change)
        if not changes or not apply:
            conn.rollback()
            return changes
        fingerprint = campaign.fingerprint(conn)
        if fingerprint == cp["catalog"]:
            # A diagnosis-only correction has no effect on coverage or the
            # campaign checkpoint. Its audit trail is in the visit metadata.
            return changes
        entry = dict(at=core.iso(), batch=number, changes=changes)
        updated = dict(cp, catalog=fingerprint, recoveries=[*cp.get("recoveries", []), entry])
        atomic_json(pending, dict(before=cp, after=updated))
    atomic_json(checkpoint, updated)
    pending.unlink()
    return changes


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ("db", "plan", "root"):
        parser.add_argument("--" + name, type=Path, required=True)
    parser.add_argument("--batch", type=int, required=True)
    parser.add_argument("--jobs", nargs="+", required=True)
    parser.add_argument("--apply", action="store_true", help="Commit the reviewed corrections")
    args = parser.parse_args()
    root, db = args.root.resolve(), args.db.resolve()
    plan = Campaign(args.plan, catalog.blind_set())
    with (core.scheduler_lock(db.with_suffix(".campaign"), True),
          core.scheduler_lock(root / "campaign", True),
          closing(catalog.connect(db, writable=True)) as conn):
        cp = read(root / "campaign.json")
        if cp["version"] != 1 or cp["database"] != str(db) or cp["plan"] != plan.digest:
            raise ValueError("Wrong catalog or frozen plan")
        changes = recover(conn, root, cp, args.batch, args.jobs, plan, apply=args.apply)
        print(json.dumps(dict(applied=args.apply, changes=changes), indent=2))


if __name__ == "__main__":
    main()
