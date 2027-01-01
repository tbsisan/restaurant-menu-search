"""Append verified pickup rechecks between batches without rewriting failed attempts."""
from __future__ import annotations

import argparse
from contextlib import closing
from pathlib import Path

import menu_harvest_orchestrator_core as core
import shallow_catalog as catalog
import supervise_shallow_campaign as campaign
from menu_capture_storage import atomic_json


def append(conn, root, plan, sealed, files, *, apply=False):
    checkpoint = root / "campaign.json"
    cp = campaign.read(checkpoint)
    pending = root / "rechecks.pending.json"
    if cp["active"] or not cp["batches"] or not files:
        raise ValueError("Rechecks require a finished batch and a nonempty selection")
    last = campaign.directory(root, len(cp["batches"]))
    if campaign.read(campaign.state_path(last))["jobs"]:
        raise ValueError("Previous batch still has workers")
    with conn:
        conn.execute("BEGIN IMMEDIATE")
        # If interrupted after SQLite committed, only finish the exact journaled
        # transition, with the same original prefix and the same new rows.
        if pending.exists():
            journal = campaign.read(pending)
            if cp == journal["after"] and campaign.fingerprint(conn) == cp["catalog"]:
                if apply:
                    pending.unlink()
                return []
            if cp != journal["before"]:
                raise ValueError("Recheck journal differs from campaign")
            saved = cp["catalog"]
            if campaign.fingerprint(conn, saved["rows"]) != saved:
                raise ValueError("Catalog history differs from campaign")
            if campaign.fingerprint(conn) == journal["after"]["catalog"]:
                if apply:
                    atomic_json(checkpoint, journal["after"])
                    pending.unlink()
                return journal["after"]["rechecks"][len(cp.get("rechecks", [])):]
        campaign.check_catalog(conn, cp)
        seen, covered = campaign.coverage(conn)
        additions = []
        for path in files:
            doc = campaign.read(path)
            target = doc["target"]
            key, cid = target["listing_key"], target["canonical_id"]
            if (target != plan.listings.get(key) or key in plan.excluded_keys or key not in seen
                    or path.parts[-3:] != (target["provider"], cid, "menu.json")):
                raise ValueError("Recheck must match a previously visited, eligible campaign listing")
            prior = conn.execute("SELECT id,status,canonical_id,raw_sha256 FROM visits WHERE listing_key=? "
                                 "ORDER BY id DESC LIMIT 1", (key,)).fetchone()
            if prior["status"] == "complete" and prior["raw_sha256"] == doc["raw_sha256"]:
                continue
            if prior["status"] != "failed" or prior["canonical_id"] != cid or cid in covered:
                raise ValueError("Only failed listings without a searchable menu qualify")
            if catalog.ingest(conn, path.parents[2], target, sealed) != "complete":
                raise ValueError("Expected a verified complete pickup menu")
            row = conn.execute("SELECT id,observed_at,raw_sha256 FROM visits WHERE listing_key=? "
                               "ORDER BY id DESC LIMIT 1", (key,)).fetchone()
            if row["id"] <= prior["id"] or row["raw_sha256"] != doc["raw_sha256"]:
                raise ValueError("Missing new visit from this recheck")
            additions.append(dict(id=row["id"], previous_id=prior["id"], listing_key=key,
                                  after_batch=len(cp["batches"]), observed_at=row["observed_at"]))
            covered.add(cid)
        updated = dict(cp, catalog=campaign.fingerprint(conn), rechecks=cp.get("rechecks", []) + additions)
        if updated["catalog"]["rows"] != cp["catalog"]["rows"] + len(additions):
            raise ValueError("Unexpected visit count after import")
        if not apply or not additions:
            conn.rollback()
            return additions
        atomic_json(pending, dict(before=cp, after=updated))
    atomic_json(checkpoint, updated)
    pending.unlink()
    return additions


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ("db", "root", "plan"):
        parser.add_argument("--" + name, required=True, type=Path)
    parser.add_argument("--apply", action="store_true", help="Commit the verified import. Default rolls back.")
    parser.add_argument("menus", nargs="+", type=Path)
    args = parser.parse_args(argv)
    root, db = args.root.resolve(), args.db.resolve()
    sealed = catalog.blind_set()
    plan = campaign.Campaign(args.plan, sealed)
    with (core.scheduler_lock(db.with_suffix(".campaign"), True),
          core.scheduler_lock(root / "campaign", True),
          closing(catalog.connect(db, writable=True)) as conn):
        if not (root / "campaign.json").is_file():
            raise ValueError("Missing campaign checkpoint")
        campaign.checkpoint_for(root, plan, db, conn)
        additions = append(conn, root, plan, sealed, args.menus, apply=args.apply)
        print("Imported" if args.apply else "Would import", len(additions), "verified rechecks")


if __name__ == "__main__":
    main()
