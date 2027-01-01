"""Offline, rebuildable SQLite catalog for shallow pickup captures across runs."""
from __future__ import annotations

import argparse
from collections import Counter
from contextlib import closing
import csv
from datetime import date, datetime, timezone
import hashlib
import json
from pathlib import Path
import re
import sqlite3
import sys

import plan_downriver_harvest_queue as resolver
from plan_shallow_pilot import HOLDOUT, read_rows
from report_shallow_pilot import _report_inventory, dish_note
from shallow_harvest import LOOKAHEAD_PROVIDERS, evidence, load_targets, provider_listing, retryable_stall, validate_target

SEARCHABLE = ("complete", "catalog_only", "partial")
PRICE_REVIEWS = Path(__file__).resolve().parents[1] / "derived/shallow-pickup-price-reviews.json"


def listing_key(provider, url):
    """Collapse slugs, deep links and fulfillment variants, never addresses."""
    return json.dumps([provider, *resolver._review_key(provider, url)], separators=(",", ":"))


def blind_set(path=HOLDOUT):
    sealed = read_rows(path)
    if not sealed:
        raise ValueError("Missing blind-test locations")
    ids = {row["canonical_id"] for row in sealed}
    if path == HOLDOUT and len(ids) != 15:
        raise ValueError("Expected all 15 blind-test locations")
    listings = {listing_key(c["channel"], c["url"]) for r in sealed
                for c in r.get("big3_channels", []) + r.get("direct_channels", []) if c.get("url")}
    return ids, listings


# A visit is the selected outcome from one run for one target. The source
# directory still holds all its attempts. A newer failure never erases a menu.
SCHEMA = """
CREATE TABLE IF NOT EXISTS visits (
    id INTEGER PRIMARY KEY, identity TEXT NOT NULL UNIQUE,
    canonical_id TEXT NOT NULL, provider TEXT NOT NULL, listing_key TEXT NOT NULL,
    restaurant TEXT NOT NULL, city TEXT, street TEXT, menu_url TEXT NOT NULL,
    provider_name TEXT, provider_address TEXT,
    observed_at TEXT NOT NULL, status TEXT NOT NULL, ordering_status TEXT,
    ordering_notice TEXT, failure_kind TEXT, review_flags TEXT, source TEXT NOT NULL,
    raw_path TEXT, raw_sha256 TEXT, target_json TEXT NOT NULL, metadata_json TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS visit_lookup ON visits(canonical_id, provider, observed_at DESC);
CREATE INDEX IF NOT EXISTS listing_lookup ON visits(listing_key);
CREATE TABLE IF NOT EXISTS items (
    id INTEGER PRIMARY KEY, visit_id INTEGER NOT NULL REFERENCES visits(id),
    item_id TEXT, dish TEXT NOT NULL, description TEXT, section TEXT,
    displayed_price TEXT, availability_note TEXT, item_json TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS item_menu ON items(visit_id);
CREATE VIRTUAL TABLE IF NOT EXISTS item_search USING fts5(dish, description, section, content='items', content_rowid='id');
CREATE TRIGGER IF NOT EXISTS item_insert AFTER INSERT ON items BEGIN
    INSERT INTO item_search(rowid,dish,description,section) VALUES(new.id,new.dish,new.description,new.section);
END;
CREATE VIEW IF NOT EXISTS current_menus AS
    SELECT v.* FROM visits v WHERE v.id IN (
        SELECT id FROM (
            SELECT id, row_number() OVER (PARTITION BY canonical_id, provider
                ORDER BY observed_at DESC, id DESC) AS rn FROM visits
            WHERE status IN ('complete','catalog_only','partial')
        ) WHERE rn=1
    );
CREATE VIEW IF NOT EXISTS dishes AS
    SELECT i.id AS rowid, v.canonical_id, v.restaurant, v.city, v.street, v.provider,
           v.provider_name, v.provider_address, i.dish, i.description, i.section, i.displayed_price,
           i.availability_note, v.status AS menu_status, v.ordering_status, v.ordering_notice,
           v.review_flags, i.item_id, v.menu_url, v.observed_at, v.source, v.raw_path, v.raw_sha256,
           i.visit_id, i.item_json
    FROM current_menus v JOIN items i ON v.id=i.visit_id;
PRAGMA user_version=1;
"""


def connect(path, *, create=False, writable=False):
    path = Path(path)
    if create:
        path.parent.mkdir(parents=True, exist_ok=True)
    mode = "rwc" if create else "rw" if writable else "ro"
    conn = sqlite3.connect(f"{path.resolve().as_uri()}?mode={mode}", uri=True)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys=ON")
    version = conn.execute("PRAGMA user_version").fetchone()[0]
    if create and version == 0 and not conn.execute("SELECT 1 FROM sqlite_master").fetchone():
        conn.executescript(SCHEMA)
    elif version != 1 or not conn.execute("SELECT 1 FROM sqlite_master WHERE name='current_menus'").fetchone():
        conn.close()
        raise ValueError("Unexpected shallow catalog schema")
    return conn


def _source(path):
    path = path.resolve()
    if path.is_relative_to(resolver.ROOT):
        path = path.relative_to(resolver.ROOT)
    return str(path)


def _utc(value):
    stamp = datetime.fromisoformat(value)
    if not stamp.tzinfo:
        raise ValueError("Capture time needs a timezone")
    return stamp.astimezone(timezone.utc).isoformat(timespec="microseconds")


def _closed_signal(provider, folder, doc):
    """Closed at capture time is compatible with a verified pickup catalog."""
    if provider != "doordash" or not doc:
        return None
    if str(doc.get("hours")).strip().casefold() == "closed":
        return "store hours label"
    log = (folder / doc["raw_path"]).with_name("worker.log")
    if log.is_file() and log.resolve().is_relative_to(folder.resolve()):
        with log.open(errors="replace") as stream:
            if any("dismissed closed-store modal" in line for line in stream):
                return "closed-store modal in worker log"
    return None


def reviewed_pickup_prices(target, doc):
    """Replay only audited price changes, keeping the original visit and its set of rows."""
    if target["provider"] != "grubhub" or doc.get("inventory_complete") is not False:
        return doc
    review = json.loads(PRICE_REVIEWS.read_bytes()).get(doc.get("raw_sha256"))
    if not review:
        return doc
    path = resolver.DEFAULT_RAW_UNTRACKED / review["pickup_menu"]
    data = path.read_bytes()
    if hashlib.sha256(data).hexdigest() != review["pickup_menu_sha256"]:
        raise ValueError("Reviewed pickup menu changed")
    pickup = json.loads(data)
    if (target["canonical_id"] != review["canonical_id"] or target["store_id"] != review["store_id"]
            or pickup.get("target") != target or pickup.get("inventory_complete") is not True
            or any(d.get("source_url") != target["url"] or d.get("order_mode") != "pickup"
                   or d.get("ordering_status") != "pickup_verified" or d.get("order_mode_verified") is not True
                   for d in (doc, pickup))):
        raise ValueError("Reviewed pickup menu does not match the verified branch and mode")

    def key(item):
        return item["section"], item["item_id"], item["name"]

    verified = {key(i): i for i in pickup["items"]}
    if len(verified) != len(pickup["items"]):
        raise ValueError("Ambiguous placement in reviewed pickup menu")
    items, changes = [], []
    for item in doc["items"]:
        match = verified.get(key(item))
        if match and item["price_text"].rstrip("+") != match["price_text"].rstrip("+"):
            changes.append([*key(item), item["price_text"], match["price_text"]])
            item = dict(item, price_text=match["price_text"], raw_text=match["raw_text"])
        items.append(item)
    digest = hashlib.sha256(json.dumps(sorted(changes), ensure_ascii=False).encode()).hexdigest()
    if len(changes) != review["rows"] or digest != review["changes_sha256"]:
        raise ValueError("Pickup price changes differ from the reviewed placements")
    return dict(doc, items=items, price_correction=dict(review, captured_at=pickup["captured_at"]))


def _item_rows(visit, doc, closed):
    for item in doc["items"]:
        section = " | ".join(item.get("sections") or []) or item.get("section")
        note = dish_note(doc, item)
        if closed:
            note = "; ".join(filter(None, ["closed at observation", note]))
        yield (visit, item.get("item_id"), item["name"], item.get("description"), section,
               item.get("price_text"), note, json.dumps(item, ensure_ascii=False))


def ingest(conn, root, target, sealed, *, expected=None, attempt_id=None, superseded=False):
    """Replay the same evidence checks used by the pilot report, including Toast subsets."""
    validate_target(target)
    cid, pr = target["canonical_id"], target["provider"]
    key = listing_key(pr, target["url"])
    if cid in sealed[0] or key in sealed[1]:
        raise ValueError(f"Refusing blind-test target {cid}")
    folder = root / pr / cid
    full, partial, attempts, flags = _report_inventory(folder, target, attempt_id=attempt_id)
    last = attempts[-1] if attempts else {}
    doc = full or partial
    if attempt_id is not None and not last:
        raise ValueError("Attempt does not match the listing")
    if superseded:
        timeout = last.get("status") == "failed" and last.get("failure_kind") == "challenge_timeout"
        if attempt_id is None or doc or not (timeout or retryable_stall(last)):
            raise ValueError("Only a security timeout or empty stall can precede a same-batch retry")
    if not doc and not superseded and ((folder / "menu.json").exists() or last.get("status") in SEARCHABLE):
        raise ValueError(f"Unvalidated published inventory for {cid} on {pr}")
    if not doc and not attempts:
        if expected:
            raise ValueError(f"Missing pilot evidence for {cid}")
        return "pending"
    status = ("partial" if partial else "catalog_only" if full and full["scope"] == "catalog_only"
              else "complete" if full else last["status"])
    if expected:
        subset = expected.get("partial_pickup_rows") or expected.get("partial_catalog_rows")
        expected_rows = int(subset or expected.get("menu_rows") or 0)
        expected_status = "partial" if subset else expected["status"]
        if (len((doc or {}).get("items", [])) != expected_rows
                or (doc and status != expected_status)
                or (not doc and expected_status in SEARCHABLE)):
            raise ValueError(f"Pilot publication disagrees with index for {cid}")
        if doc:
            expected_raw = expected["raw_path"]
            if not expected.get("run_directory"):
                expected_raw = expected_raw.split(f"/{pr}/{cid}/", 1)[-1]
            if doc["raw_path"] != expected_raw:
                raise ValueError(f"Published evidence differs from reviewed artifact for {cid}")
    if doc and conn.execute("SELECT 1 FROM visits WHERE listing_key=? AND canonical_id<>? "
                            "AND status IN ('complete','catalog_only','partial')", (key, cid)).fetchone():
        raise ValueError(f"Listing already credited to another location, review {cid}")
    doc = doc or {}
    when = _utc(doc.get("observed_at") or doc.get("captured_at") or doc.get("finished_at") or last["finished_at"])
    raw = doc.get("raw_path")
    digest = doc.get("raw_sha256") or (evidence(folder, raw) if raw else None)
    listing = provider_listing(doc, pr)
    flags.extend(target.get("review_flags", []))
    flags.extend(doc.get("review_flags", []))
    failure = last.get("failure_kind") if not full else None
    notice = (last.get("metrics") or {}).get("ordering_availability") or {}
    # The identity describes the archived receipt, independent of later price reviews.
    identity_fields = [cid, key, when, status, digest, failure, doc]
    if superseded:
        # Preserve the final visit's normal import identity, even for two
        # failed worker receipts with equal timestamps.
        identity_fields.append(attempt_id)
    identity = hashlib.sha256(json.dumps(identity_fields,
                                         sort_keys=True, ensure_ascii=False).encode()).hexdigest()
    if partial:
        doc = reviewed_pickup_prices(target, doc)
    metadata = {k: v for k, v in doc.items() if k not in ("target", "items")}
    closed = _closed_signal(pr, folder, doc)
    if closed:
        metadata["closed_at_observation_source"] = closed
    if not doc:
        metadata = {"last_attempt": last}
        if attempt_id is not None:
            metadata["attempt_id"] = attempt_id
    if partial:
        # An offline correction keeps its original visit identity. Replaying
        # that receipt via import-run must not insert a second visit.
        for prior in conn.execute("""SELECT * FROM visits WHERE canonical_id=? AND listing_key=?
                                     AND status='partial' AND json_extract(metadata_json,'$.recovery') IS NOT NULL""",
                                  (cid, key)):
            recovered = json.loads(prior["metadata_json"])
            if recovered.get("last_attempt") != last:
                continue
            stored = conn.execute("SELECT item_json FROM items WHERE visit_id=? ORDER BY id", (prior["id"],))
            if (prior["raw_sha256"] != digest or prior["ordering_status"] != doc["ordering_status"]
                    or [json.loads(i[0]) for i in stored] != doc["items"]):
                raise ValueError("Recovered partial inventory disagrees with evidence")
            return "partial"
    # Identical re-imports, including copied run directories, add no duplicate dishes.
    record = dict(identity=identity, canonical_id=cid, provider=pr, listing_key=key,
                  restaurant=target["name"], city=target.get("city"), street=target.get("street"),
                  menu_url=target["url"], provider_name=listing["provider_name"],
                  provider_address=listing["provider_address"], observed_at=when, status=status,
                  ordering_status=doc.get("ordering_status", "pickup_verified" if doc else notice.get("availability")),
                  ordering_notice=doc.get("ordering_notice") or (notice.get("banner") if not doc else None),
                  failure_kind=failure, review_flags="; ".join(dict.fromkeys(flags)),
                  source=_source(folder), raw_path=raw, raw_sha256=digest,
                  target_json=json.dumps(target, ensure_ascii=False), metadata_json=json.dumps(metadata, ensure_ascii=False))
    cur = conn.execute(f"INSERT INTO visits ({','.join(record)}) VALUES ({','.join(':'+k for k in record)}) "
                       "ON CONFLICT(identity) DO NOTHING", record)
    if cur.rowcount and doc:
        conn.executemany("INSERT INTO items(visit_id,item_id,dish,description,section,displayed_price,"
                         "availability_note,item_json) VALUES(?,?,?,?,?,?,?,?)", _item_rows(cur.lastrowid, doc, closed))
    return status


def pilot_sources(raw):
    """Use the two reviewed indexes only as pointers to the approved runs and receipts."""
    first = raw / "shallow-pilot-20261229"
    indexes = [(first / "legacy-disabled/pilot-combined.csv", 50),
               (raw / "mahek-headed-20261230/coverage-combined.csv", 150)]
    seen = set()
    for index, count in indexes:
        with index.open(newline="", encoding="utf-8-sig") as stream:
            rows = list(csv.DictReader(stream))
        if len(rows) != count:
            raise ValueError(f"Unexpected index length for {index}")
        for row in rows:
            cid, provider = row["canonical_id"], row["provider"]
            if cid in seen:
                raise ValueError(f"Duplicate pilot branch {cid}")
            seen.add(cid)
            if row.get("run_directory"):
                root = raw / row["run_directory"]
                if (root / "shallow").is_dir():
                    root /= "shallow"
            else:
                # Earlier follow-ups stored their relative run path in the raw artifact column.
                root = first / row["raw_path"].split(f"/{provider}/{cid}/")[0]
            folder = root / provider / cid
            if not folder.resolve().is_relative_to(raw.resolve()):
                raise ValueError("Pilot receipt outside archive")
            receipts = [json.loads(p.read_text()) for p in folder.glob("attempts/*/result.json")]
            matches = [r for r in receipts if all(r["target"].get(k) == row[k]
                       for k in ("canonical_id", "provider", "url", "name"))]
            if not matches:
                raise ValueError(f"No matching receipt for {cid}")
            yield root, max(matches, key=lambda r: _utc(r["finished_at"]))["target"], row


def search(conn, text, limit=25):
    words = re.findall(r"\w+", text)
    if not words or limit < 1:
        raise ValueError("Enter search words and a positive limit")
    query = " AND ".join(f'"{w}"*' for w in words)
    return conn.execute("""SELECT d.* FROM item_search f JOIN dishes d ON d.rowid=f.rowid
                         WHERE item_search MATCH ? ORDER BY rank,d.rowid LIMIT ?""", (query, limit))


def csv_safe(value):
    if isinstance(value, str) and value.lstrip().startswith(("=", "+", "-", "@")):
        return "'" + value
    return value


def export(conn, dest):
    dest.parent.mkdir(parents=True, exist_ok=True)
    rows = conn.execute("""
        SELECT d.*,
          json_extract(v.metadata_json,'$.closed_at_observation_source') AS closed_at_observation_source,
          json_extract(v.metadata_json,'$.restaurant.rating') AS restaurant_rating,
          coalesce(json_extract(v.metadata_json,'$.restaurant.rating_count'),
                   json_extract(v.metadata_json,'$.restaurant.ratingCount')) AS rating_count,
          json_extract(v.metadata_json,'$.restaurant.rating_source') AS rating_source,
          json_extract(d.item_json,'$.like_percent') AS like_percent,
          json_extract(d.item_json,'$.like_review_count') AS like_review_count,
          json_extract(d.item_json,'$.is_popular') AS is_popular,
          json_extract(d.item_json,'$.is_best_seller') AS is_best_seller,
          json_extract(d.item_json,'$.shelf_positions') AS shelf_positions,
          json_extract(d.item_json,'$.offer_labels') AS promotion,
          coalesce(json_extract(d.item_json,'$.menu_name'),json_extract(d.item_json,'$.dayparts'),
                   json_extract(v.metadata_json,'$.menu_name')) AS menu_or_daypart
        FROM dishes d JOIN visits v ON v.id=d.visit_id ORDER BY d.canonical_id,d.provider,d.rowid""")
    fields = [c[0] for c in rows.description if c[0] not in ("rowid", "item_json")]
    with dest.open("x", newline="", encoding="utf-8-sig") as f:
        writer = csv.writer(f)
        writer.writerow(fields)
        for row in rows:
            writer.writerow([csv_safe(row[k]) for k in fields])


def _saved_calendar(row, doc):
    import shallow_lookahead as calendars

    folder = resolver.ROOT / row["source"]
    raw = folder / row["raw_path"]
    if evidence(folder, row["raw_path"]) != row["raw_sha256"]:
        return calendars.unknown("inventory_digest_mismatch")
    if row["provider"] == "toast":
        schedule = json.loads(raw.read_bytes())["harvest"].get("ordering_schedule")
        if schedule != doc.get("hours"):
            return calendars.unknown("schedule_mismatch")
    return calendars.from_menu(json.loads(row["target_json"]), doc, raw)


def export_calendars(conn, dest, dates=(), replay_saved=False):
    """Export observations, including inconclusive dates, without changing catalog history."""
    import shallow_lookahead as calendars

    requested = sorted({day.isoformat() for day in dates})
    rows = conn.execute("""SELECT * FROM visits WHERE status='complete'
                            ORDER BY canonical_id, provider, observed_at, id""")
    with dest.open("x", newline="", encoding="utf-8-sig") as stream:
        out = csv.writer(stream)
        out.writerow(["visit_id", "canonical_id", "restaurant", "city", "provider", "menu_url",
                      "observed_at", "source", "pickup_date", "timezone", "signal", "reason",
                      "start_count", "first_start", "last_start", "starts", "pickup_windows",
                      "service_hours", "override", "clock_conflict", "clock_offsets_minutes"])
        for row in rows:
            if row["provider"] not in LOOKAHEAD_PROVIDERS:
                continue
            doc = json.loads(row["metadata_json"])
            calendar = doc.get("pickup_calendar")
            source = "captured"
            if not calendar:
                if not replay_saved or row["provider"] not in ("toast", "ubereats"):
                    continue
                calendar = calendars.collect(row["provider"], _saved_calendar, row, doc)
                source = "saved_inventory"
            days = calendar["days"]
            for key in requested or sorted(days) or [""]:
                day = days.get(key, {})
                starts = day.get("starts", [])
                values = [row["id"], row["canonical_id"], row["restaurant"], row["city"], row["provider"],
                          row["menu_url"], calendar.get("observed_at") or row["observed_at"], source,
                          key, calendar["timezone"], day.get("signal", "unknown"),
                          day.get("reason") or calendar.get("reason") or "date_not_observed", len(starts),
                          starts[0] if starts else "", starts[-1] if starts else "", " ".join(starts),
                          json.dumps(day.get("windows", [])), json.dumps(day.get("hours", [])),
                          day.get("override"), day.get("clock_conflict"), json.dumps(day.get("clock_offsets_minutes", []))]
                out.writerow(map(csv_safe, values))


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--db", required=True, type=Path)
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("seed").add_argument("--raw-root", type=Path, default=resolver.DEFAULT_RAW_UNTRACKED)
    run = sub.add_parser("import-run")
    run.add_argument("--manifest", type=Path, required=True)
    run.add_argument("--root", type=Path, required=True, help="Directory containing the provider folders")
    sub.add_parser("export").add_argument("dest", type=Path)
    calendars = sub.add_parser("export-calendars", help="Dated pickup evidence by visit and local date")
    calendars.add_argument("dest", type=Path)
    calendars.add_argument("--date", action="append", type=date.fromisoformat, default=[],
                           help="YYYY-MM-DD, repeatable. Defaults to all observed dates")
    calendars.add_argument("--replay-saved", action="store_true",
                           help="Also read existing Uber Eats and Toast evidence from disk")
    find = sub.add_parser("search")
    find.add_argument("text")
    find.add_argument("--limit", type=int, default=25)
    args = parser.parse_args(argv)
    with closing(connect(args.db, create=args.command in ("seed", "import-run"))) as conn:
        if args.command == "export":
            export(conn, args.dest)
        elif args.command == "export-calendars":
            export_calendars(conn, args.dest, args.date, args.replay_saved)
        elif args.command == "search":
            out = csv.writer(sys.stdout)
            for row in search(conn, args.text, args.limit):
                out.writerow([csv_safe(row[k]) for k in ("dish", "restaurant", "city", "provider",
                              "displayed_price", "menu_status", "ordering_status", "availability_note")])
        else:
            sealed = blind_set()
            sources = (pilot_sources(args.raw_root) if args.command == "seed" else
                       ((args.root, t.row, None) for t in load_targets(args.manifest)))
            with conn:
                totals = Counter(ingest(conn, root, t, sealed, expected=row) for root, t, row in sources)
            print(dict(totals))
            print(dict(conn.execute("SELECT count(DISTINCT canonical_id) AS locations, count(*) AS dish_rows "
                                    "FROM dishes").fetchone()))


if __name__ == "__main__":
    main()
