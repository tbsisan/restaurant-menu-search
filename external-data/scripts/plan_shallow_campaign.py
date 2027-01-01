"""Plan an offline, branch-first production campaign from the registry and a shallow catalog."""
from __future__ import annotations

import argparse
from collections import Counter, defaultdict
from contextlib import closing
import csv
import hashlib
import json
from pathlib import Path
import re
from urllib.parse import urlsplit

import plan_downriver_harvest_queue as resolver
from menu_capture_storage import atomic_json, atomic_write
from plan_shallow_pilot import read_rows
import prepared_food_reviews as food
from restaurant_status_reviews import RETIRED_STATUSES, retired_target
from shallow_catalog import SEARCHABLE, blind_set, connect, csv_safe, listing_key
from shallow_harvest import load_targets, validate_target
import toast_app

SMALL = ("toast", "clover", "beyondmenu")
BIG = ("doordash", "ubereats", "grubhub")
# Elapsed job medians, including unsuccessful attempts, from shallow-150-20261229.
SECONDS = dict(zip(SMALL + BIG, (24, 33, 26, 34, 56, 67)))

# Exact listings checked by the operator on Dec 30. Admit only these review
# candidates, never an arbitrary search result for the same restaurant.
REVIEWED = {
    ("dr-292d4b1861f0", "beyondmenu"): (("id", "45976"), "reported_not_accepting_orders"),
    ("dr-2ba4b4c857d8", "beyondmenu"): (("id", "54028"), "reported_not_accepting_orders"),
    ("dr-85b91ac2f8a1", "toast"): (("toast", "riverbillies-28635-w-jefferson-ave"), "reported_no_order_link"),
    ("dr-9e735c2022f5", "doordash"): (("id", "35372657"), "reported_inactive"),
}


def enrichment():
    cohort, dd = resolver.load_cohort_enrichment(resolver.DEFAULT_COHORT)
    return dict(cohort_idx=cohort, cohort_dd_idx=dd,
                supp_idx=resolver.load_supplement_enrichment(resolver.DEFAULT_MENU_SCRAPING),
                maps_idx=resolver.load_maps_fleet_url_enrichment(resolver.DEFAULT_RAW_UNTRACKED),
                pds_idx=resolver.load_pds_enrichment(resolver.DEFAULT_PDS),
                ev_idx=resolver.load_artifacts_evidence_enrichment(resolver.DEFAULT_ARTIFACTS))


def reviewed_entry(row, pr):
    approved = REVIEWED.get((row["canonical_id"], pr))
    if approved:
        key, note = approved
        for c in row.get("provider_review_candidates") or []:
            raw = c.get("url")
            if (c["channel"] != pr or not raw or resolver._review_key(pr, raw) != key
                    or set(c["reasons"]) != {"unverified_search_result"}):
                continue
            url, _, _ = resolver.normalize_provider_url(
                pr, raw, venue_name=row["canonical_name"], venue_city=row["city"])
            if url and resolver._review_key(pr, url) == key:
                return dict(url=url, raw_url=raw, store_id=resolver._store_id_from_link(pr, url),
                            url_provenance="operator_review", review_reasons=[*c["reasons"], note])


def make_target(row, pr, entry):
    url = entry["url"]
    raw = entry.get("raw_url") or url
    via = entry["url_provenance"]
    flags = list(entry.get("review_reasons") or [])
    flags.extend((row.get("ordering_channels") or {}).get(pr, {}).get("review_flags") or [])
    if pr == "toast":
        registered = row["ordering_channels"][pr].get("store_url") or ""
        # A GUID-backed Toast branch can have a different slug than a
        # same-name, same-city enrichment result. Keep its own app link.
        reasons = resolver._review_flags(row, pr).get(resolver._review_key(pr, registered), set())
        if entry.get("store_id") and toast_app.order_url(registered) and "listing_reported_missing" not in reasons:
            if listing_key(pr, url) != listing_key(pr, registered):
                flags.append("toast_enrichment_conflict")
            raw = registered
            via = "registry:" + (row["ordering_channels"][pr].get("discovered_via") or "toast")
            flags.extend(reasons)
        if urlsplit(raw).hostname == "toast.app":
            direct = toast_app.order_url(raw)
            if not direct:
                # Ordering deep links may include a restaurant GUID. A
                # reservation path such as /r/resy/93587 is not a store.
                m = re.fullmatch(r"/r/([\w.-]+)/order/r-([\da-fA-F-]{36})/?", urlsplit(raw).path)
                if not m or (entry.get("store_id") and m[2] != entry["store_id"]):
                    raise ValueError("unsupported_toast_app_path")
                raw = f"https://toast.app/r/{m[1]}"
                direct = toast_app.order_url(raw)
            if not direct:
                raise ValueError("invalid_toast_destination")
            url = direct
        numbers = re.findall(r"-(\d{3,6})-[a-z]", resolver.extract_toast_slug(url) or "")
        street = (row.get("street_address") or "").split()
        if numbers and (not street or street[0] not in numbers):
            flags.append("toast_street_needs_review")
    if pr == "doordash" and not re.match(r"^/(?:en/)?store/", urlsplit(url).path):
        raise ValueError("unsupported_doordash_path")
    if pr == "grubhub" and not re.fullmatch(r"/restaurant/[^/]+/\d+/?", urlsplit(url).path):
        raise ValueError("unsupported_grubhub_path")
    sid = entry.get("store_id")
    linked = resolver._store_id_from_link(pr, url)
    if sid and linked and str(sid) != linked:
        raise ValueError("conflicting_store_id")
    t = dict(canonical_id=row["canonical_id"], name=row["canonical_name"], city=row["city"],
             street=row["street_address"], latitude=row["latitude"], longitude=row["longitude"],
             timezone="America/Detroit", provider=pr, store_id=str(sid) if sid else None,
             url=url, registry_url=raw, discovered_via=via, derivation=via if raw != url else None,
             chain=(row.get("chain_canonical") or row.get("chain_name") or row["canonical_id"])
             if row.get("is_chain") else None, review_flags=sorted(set(flags)),
             listing_key=listing_key(pr, url))
    validate_target(t)
    return t


def resolve(rows, indexes, sealed):
    candidates, review = [], []
    for row in sorted(rows, key=lambda row: row["canonical_id"]):
        cid = row["canonical_id"]
        if cid in sealed[0]:
            continue
        hold = food.on_hold(row)
        for pr in SMALL + BIG:
            info = (row.get("ordering_channels") or {}).get(pr)
            if not info:
                continue
            base = dict(canonical_id=cid, name=row["canonical_name"], city=row["city"], provider=pr)
            if status := retired_target(dict(base, store_id=info.get("store_id"), street=row.get("street_address"))):
                review.append(dict(base, url=info.get("store_url"), reason=status["status"],
                                   flags=[], rejected_target=True))
                continue
            if hold or food.on_hold(dict(info, provider=pr)):
                review.append(dict(base, url=info.get("store_url"), reason=food.REASON,
                                   flags=[], rejected_target=True))
                continue
            item = resolver._pick_best_url_for_channel(pr, venue=row, channel_info=info,
                                                       allow_derived=True, **indexes)
            if not item["url"]:
                item = reviewed_entry(row, pr) or item
            if not item["url"]:
                pending = [c for c in row.get("provider_review_candidates") or []
                           if c["channel"] == pr and c.get("url")]
                for c in pending or [{}]:
                    review.append(dict(base, url=c.get("url") or item.get("raw_url"),
                                       reason=item["missing_reason"], flags=c.get("reasons", [])))
                continue
            try:
                target = make_target(row, pr, item)
                if target["listing_key"] in sealed[1]:
                    raise ValueError("blind_test_listing")
            except ValueError as exc:
                review.append(dict(base, url=item["raw_url"] or item["url"], reason=str(exc), flags=[],
                                   rejected_target=True))
                continue
            if "toast_enrichment_conflict" in target["review_flags"]:
                review.append(dict(base, url=item["url"], reason="replaced_by_registered_toast_branch", flags=[]))
            candidates.append(target)
    return candidates, review


def select_listings(candidates, history):
    """Choose a single owner per listing and retain the other claims for review."""
    seen = defaultdict(set)
    covered = set()
    for v in history:
        seen[v["listing_key"]].add(v["canonical_id"])
        if v["status"] in SEARCHABLE:
            covered.add(v["canonical_id"])
    groups = defaultdict(list)
    skipped = {}
    # A storefront may have been identified only after URL enrichment.
    held = food.held_branches(candidates)
    for t in candidates:
        if status := retired_target(t):
            skipped[t["canonical_id"], t["provider"]] = (status["status"], None)
            continue
        if t["canonical_id"] in held or food.on_hold(t):
            skipped[t["canonical_id"], t["provider"]] = (food.REASON, None)
            continue
        groups[t["listing_key"]].append(t)
    options = defaultdict(dict)
    for key, group in groups.items():
        prior = seen.get(key, set())
        owner = min(group, key=lambda t: (t["canonical_id"] not in prior,
                    not t["store_id"], bool(t["review_flags"]), t["canonical_id"]))
        for t in group:
            cid, pr = t["canonical_id"], t["provider"]
            if t is not owner or (prior and cid not in prior):
                skipped[cid, pr] = ("shared_listing", sorted(prior)[0] if prior else owner["canonical_id"])
            elif prior:
                skipped[cid, pr] = ("already_visited", cid)
            else:
                if len(group) > 1:
                    t["review_flags"] = sorted(set(t["review_flags"]) | {"shared_listing_owner"})
                options[cid][pr] = t
    return options, skipped, covered


def early_branches(branches, covered):
    """Two locations per brand, favoring different towns. Count menus we already own."""
    brands = defaultdict(list)
    for cid, t in branches.items():
        if t["chain"]:
            brands[t["chain"]].append(cid)
    early = set()
    for ids in brands.values():
        # Keep choices stable as individual visits finish. Earlier successes
        # count toward the two-branch goal on a fresh plan.
        chosen = set(ids) & covered
        while len(chosen) < min(2, len(ids)):
            cities = {branches[c]["city"].casefold() for c in chosen}
            chosen.add(min(set(ids) - chosen, key=lambda c: (
                not branches[c]["city"], branches[c]["city"].casefold() in cities, c)))
        early.update(chosen)
    return early


def interleave(group):
    """Space brands and independents throughout the roster in proportion to their counts."""
    buckets = defaultdict(list)
    for t in group:
        buckets[bool(t["chain"])].append(t)
    ranked = []
    for bucket in buckets.values():
        for index, t in enumerate(sorted(bucket, key=lambda t: t["canonical_id"])):
            ranked.append(((index + 0.5) / len(bucket), t["canonical_id"], t))
    return [t for _, _, t in sorted(ranked)]


def distribute(ids, options, seconds=SECONDS):
    """Reserve constrained choices first, then minimize estimated provider backlog."""
    workload = Counter()
    picks = []
    for cid in sorted(ids, key=lambda c: (len(options[c]), c)):
        providers = options[cid]
        pr = next((p for p in SMALL if p in providers), None)
        if not pr:
            pr = min((p for p in BIG if p in providers), key=lambda p: workload[p] + seconds[p])
        picks.append(providers.pop(pr))
        workload[pr] += seconds[pr]
    return interleave(picks)


def plan(candidates, history):
    branches = {t["canonical_id"]: t for t in candidates}
    options, skipped, covered = select_listings(candidates, history)
    early = early_branches({cid: t for cid, t in branches.items() if cid in options or cid in covered}, covered)
    first = {cid for cid in options if cid not in covered and (not branches[cid]["chain"] or cid in early)}
    later = set(options) - first - covered
    waves = {"breadth": distribute(first, options), "branches": distribute(later, options)}
    depth = 0
    while remaining := {cid for cid, choices in options.items() if choices}:
        depth += 1
        waves[f"depth-{depth}"] = distribute(remaining, options)
    return waves, skipped, covered


def write_csv(path, fields, rows):
    with path.open("x", encoding="utf-8-sig", newline="") as f:
        out = csv.writer(f)
        out.writerow(fields)
        for row in rows:
            out.writerow([csv_safe(row.get(field)) for field in fields])


def location_report(candidates, review, ordered, history):
    """Explain every resolved location, even when no provider can be scheduled."""
    locations = {}
    reasons = defaultdict(set)
    for row in review:
        if row.get("rejected_target") or row["reason"] in ("shared_listing", food.REASON):
            locations[row["canonical_id"]] = row
            reasons[row["canonical_id"]].add(row["reason"])
    for t in candidates:
        locations[t["canonical_id"]] = t
    reused = defaultdict(list)
    tried = defaultdict(set)
    for v in history:
        tried[v["canonical_id"]].add(v["provider"])
        if v["status"] in SEARCHABLE:
            reused[v["canonical_id"]].append(v["provider"])
        elif v.get("failure_kind"):
            reasons[v["canonical_id"]].add(v["failure_kind"])
    jobs = defaultdict(list)
    for t in ordered:
        jobs[t["canonical_id"]].append(t)
    for cid, row in sorted(locations.items()):
        first = jobs[cid][0] if jobs[cid] else None
        if cid in reused:
            state = "reused"
        elif first:
            state = "alternative" if tried[cid] else first["phase"]
        elif food.REASON in reasons[cid]:
            state = "prepared_food_hold"
        elif reasons[cid] & RETIRED_STATUSES:
            state = "retired"
        elif "blind_test_listing" in reasons[cid]:
            state = "blind_test_listing"
        elif tried[cid]:
            state = "no_remaining_provider"
        else:
            state = "needs_review"
        yield dict(canonical_id=cid, name=row["name"], city=row["city"], chain=row.get("chain"),
                   disposition=state, previous_providers=", ".join(sorted(tried[cid])),
                   searchable_providers=", ".join(sorted(set(reused[cid]))),
                   planned_providers=", ".join(t["provider"] for t in jobs[cid]),
                   issues="; ".join(sorted(reasons[cid])))


def write_plan(dest, candidates, review, history):
    review = [row.copy() for row in review]
    waves, skipped, covered = plan(candidates, history)
    dest.mkdir(parents=True, exist_ok=False)
    ordered = []
    summary = {}
    keys = set()
    for wave, jobs in waves.items():
        if not jobs:
            continue
        path = dest / f"{wave}.jsonl"
        text = "".join(json.dumps(t, sort_keys=True, ensure_ascii=False) + "\n" for t in jobs)
        atomic_write(path, text.encode())
        load_targets(path)  # Same branch and URL checks as the supervisor.
        for n, t in enumerate(jobs, 1):
            if t["listing_key"] in keys:
                raise ValueError("Repeated listing across campaign manifests")
            keys.add(t["listing_key"])
            ordered.append(dict(t, phase=wave, position=n, review_flags="; ".join(t["review_flags"])))
        summary[wave] = dict(jobs=len(jobs), providers=dict(Counter(t["provider"] for t in jobs)),
                             sha256=hashlib.sha256(text.encode()).hexdigest())
    by_key = {t["listing_key"]: t["canonical_id"] for t in candidates
              if skipped.get((t["canonical_id"], t["provider"]), ("",))[0] not in
              ("shared_listing", food.REASON, *RETIRED_STATUSES)}
    for t in candidates:
        cid, pr = t["canonical_id"], t["provider"]
        if (cid, pr) in skipped:
            reason, owner = skipped[cid, pr]
            review.append(dict(t, reason=reason, owner=owner, flags=t["review_flags"]))
    for row in review:
        if row.get("url") and not row.get("owner"):
            row["owner"] = by_key.get(listing_key(row["provider"], row["url"]))
        row["flags"] = "; ".join(row["flags"])
    fields = ["canonical_id", "name", "city", "provider", "url"]
    write_csv(dest / "queue.csv", ["phase", "position", *fields, "street", "chain", "store_id",
              "discovered_via", "review_flags", "listing_key"], ordered)
    write_csv(dest / "excluded.csv", [*fields, "reason", "flags", "owner"], review)
    locations = list(location_report(candidates, review, ordered, history))
    write_csv(dest / "locations.csv", ["canonical_id", "name", "city", "chain", "disposition",
              "previous_providers", "searchable_providers", "planned_providers", "issues"], locations)
    ids = {t["canonical_id"] for t in candidates}
    first_ids = {t["canonical_id"] for wave in ("breadth", "branches") for t in waves[wave]}
    prior_ids = {v["canonical_id"] for v in history}
    result = dict(candidate_locations=len(locations),
                  candidate_links=len(candidates) + sum(bool(r.get("rejected_target")) for r in review),
                  location_dispositions=dict(Counter(t["disposition"] for t in locations)),
                  reviewed_additions=sum(t["discovered_via"] == "operator_review" for t in candidates),
                  reused_locations=len(ids & covered), prior_failures_with_alternative=len(first_ids & prior_ids),
                  first_visits=len(first_ids - prior_ids),
                  unresolved=[r["canonical_id"] for r in locations if r["disposition"]
                              in ("needs_review", "no_remaining_provider")],
                  scheduled_listings=len(keys), excluded_rows=dict(Counter(r["reason"] for r in review)),
                  phases=summary)
    if len(keys) + len(skipped) != len(candidates):
        raise ValueError("Unaccounted listing in campaign")
    atomic_json(dest / "summary.json", result)
    return result


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--registry", type=Path, default=resolver.DEFAULT_REGISTRY)
    parser.add_argument("--db", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args(argv)
    if args.output.exists():
        parser.error("Choose a new directory. Existing campaign manifests are immutable.")
    with closing(connect(args.db)) as conn:
        history = [dict(row) for row in conn.execute(
            "SELECT canonical_id,provider,listing_key,status,failure_kind FROM visits")]
    candidates, review = resolve(read_rows(args.registry), enrichment(), blind_set())
    print(json.dumps(write_plan(args.output, candidates, review, history), indent=2))


if __name__ == "__main__":
    main()
