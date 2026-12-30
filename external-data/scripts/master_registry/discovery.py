"""Merge provider discovery observations by listing ID, never by restaurant name alone."""
from __future__ import annotations

from collections import defaultdict
from copy import deepcopy
import json
from pathlib import Path
import re
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

from compare_discovery_providers import DOMAINS, EXCLUDED, classify, provider_names
from discovery_storefronts import CUSTOM_PROVIDERS, PROVIDER_FAMILIES, ROUTE_PROVIDERS, provider_key, storefront
from plan_downriver_harvest_queue import (
    extract_doordash_store_id, extract_grubhub_store_id, extract_ubereats_store_id,
)
from restaurant_address_matching import address_in_text
from .models import DIRECT_POS_CHANNELS, SourceRecord

NAMES = provider_names(CUSTOM_PROVIDERS) | ROUTE_PROVIDERS | set(PROVIDER_FAMILIES.values()) | {"Dinevate"}
STORE_IDS = {
    "doordash": extract_doordash_store_id, "grubhub": extract_grubhub_store_id,
    "ubereats": extract_ubereats_store_id,
}
CLOSED = {"temporarily_closed", "permanently_closed"}
PICKERS = {"google_chooser", "google_locations_chooser"}


MAPS_PROVIDER_CANONICAL: dict[str, str] = {
    "doordash": "doordash",
    "caviar": "doordash",
    "uber eats": "ubereats",
    "ubereats": "ubereats",
    "grubhub": "grubhub",
    "seamless": "grubhub",
    "toast": "toast",
    "clover": "clover",
    "activemenus": "activemenus",
    "fivestar": "activemenus",
    "five star": "activemenus",
    "takeoutstar": "activemenus",
    "square": "square",
    "slice": "slice",
    "beyondmenu": "beyondmenu",
    "beyond menu": "beyondmenu",
    "hungerrush": "hungerrush",
    "spoton": "spoton",
    "menufy": "menufy",
    "cash app": "cashapp",
    "cashapp": "cashapp",
    "skytab": "skytab",
    "chownow": "chownow",
    "eatstreet": "eatstreet",
    "paytronix": "paytronix",
    "appfront": "appfront",
    "fromtherestaurant": "fromtherestaurant",
    "allset": "allset",
    "mealkeyway": "mealkeyway",
    "blizzfull": "blizzfull",
    "ezordernow": "ezordernow",
    "olo": "olo",
    "heartland restaurant": "heartland",
    "heartland": "heartland",
    "go halal food": "gohalalfood",
    "gohalalfood": "gohalalfood",
    "owner": "owner",
    "dinevate": "dinevate",
    "kwickpos": "kwickpos",
    "priority commerce": "priority_commerce",
    "rezku": "rezku",
}


def canonical_provider_slug(label: str) -> str:
    low = (label or "").strip().lower()
    if low in MAPS_PROVIDER_CANONICAL:
        return MAPS_PROVIDER_CANONICAL[low]
    return re.sub(r"[^a-z0-9]+", "_", low).strip("_")


def _url(raw: str | None) -> str:
    """Keep public storefront paths and location parameters, never session or search URLs."""
    try:
        p = urlsplit(raw or "")
        host = p.hostname or ""
        if (p.scheme not in ("http", "https") or not host or p.username or p.password
                or re.search(r'[<>\s"]', raw)
                or p.port not in (None, 80, 443) or host == "google.com" or host.endswith(".google.com")):
            return ""
        params = [(k, v) for k, v in parse_qsl(p.query)
                  if k.lower() in {"location", "location_id", "locationid", "restaurantid", "storeid",
                                   "pickup", "diningoption", "spot_id", "destination", "merchant_id"}]
        return urlunsplit((p.scheme, host, p.path, urlencode(params), ""))
    except (TypeError, ValueError):
        return ""


def _channel(label: str) -> str:
    kind, value = classify(provider_key(label), NAMES)
    if kind == "provider":
        return canonical_provider_slug("Dinevate" if value == "Dinevate US" else value)
    if kind == "other_channel" and "." in value:
        return "merchant_website"
    return ""


def storefront_url(channel: str, raw: str | None) -> str:
    url = _url(raw)
    if not url:
        return ""
    host = urlsplit(url).hostname
    # Marketplace links for another brand, directory, review or search page are not store URLs.
    if channel in STORE_IDS:
        if host not in (channel + ".com", "www." + channel + ".com") or not STORE_IDS[channel](url):
            return ""
    if channel == "toast" and host in ("www.toasttab.com", "toasttab.com") and "/local/" in url:
        return ""
    actual = storefront(url) or next((vendor for domain, vendor in DOMAINS.items()
                                      if host == domain or host.endswith("." + domain)), "")
    if actual and _channel(actual) != channel:
        return ""
    return url


def _destination(channel: str, raw: str | None) -> dict:
    """Distinguish a storefront from a public link worth checking (e.g. a reseller)."""
    if url := storefront_url(channel, raw):
        return {"url": url}
    if url := _url(raw):
        return {"review_url": url}
    return {}


def _findings(record: dict, *, historical: bool = False) -> list[dict]:
    """Keep mentions separate from order buttons, provider identifications and checkout links."""
    named = set(record.get("providers") or [])
    if record.get("pos"):
        named.add(record["pos"])
    sources = record.get("provider_sources") or {}
    findings = []
    for label in sorted(named | set(record.get("platforms") or []) | set(sources)):
        ch = _channel(label)
        for source in sources.get(label) or [{}]:
            method = source.get("method") or ("historical" if historical else "reported")
            raw = source.get("target_url")
            if not raw and label == record.get("pos"):
                raw = record.get("pos_url")
            if not raw and label == "DoorDash":
                raw = record.get("doordash_url")
            finding = {"label": label, "channel": ch, "method": method, **_destination(ch, raw)}
            url = finding.get("url")
            for field in ("identity", "query", "website_found_via"):
                if source.get(field):
                    finding[field] = source[field]
            reason = ""
            if not ch:
                reason = "unclassified_label"
            elif source.get("identity") == "provider_url_address":
                reason = "unrelated_embedded_url"
            elif url and ch == "paytronix" and urlsplit(url).path.rstrip("/") == "/locations":
                reason = "location_directory"
            elif label not in named and method not in PICKERS:
                reason = "platform_mention"
            elif ch == "merchant_website" and method not in PICKERS:
                reason = "unverified_merchant_checkout"
            elif historical and not url:
                reason = "historical_label_only"
            elif raw and not url and method not in PICKERS:
                reason = "unverified_destination"
            elif method in {"google_organic_result", "google_results_page"} and not source.get("identity"):
                reason = "unverified_search_result"
            elif method == "google_sidebar" and not url:
                reason = "unverified_destination"
            elif method == "merchant_website" and not (url or source.get("identity")):
                reason = "missing_checkout_link"
            if reason:
                finding["review"] = reason
            findings.append(finding)
    return findings


def _files(primary: Path) -> list[Path]:
    # Only the assembled results are receipts. Backups, session snapshots and jobs are not.
    folders = {primary}
    if primary.parent.name == "google-maps-provider-discovery":
        folders.update(primary.parent.parent.glob("google-maps-provider-*/results"))
    return sorted(f for folder in folders for f in folder.glob("*.json"))


def _website_matches_branch(workspace: Path, data: dict, lid: str) -> bool:
    """Check saved merchant text for an address when search supplied only a matching domain."""
    listing = data["listing"]
    for ref in data.get("evidence", []):
        if not isinstance(ref, str) or not ref.endswith("-first-party"):
            continue
        folder = (workspace / ref).resolve()
        if not folder.is_relative_to(workspace.resolve()):
            continue
        meta = folder / "evidence.json"
        text = folder / "snapshot.txt"
        if not meta.is_file() or not text.is_file():
            continue
        if json.loads(meta.read_text(encoding="utf-8")).get("listing_id") != lid:
            continue
        if address_in_text(listing.get("street") or "", listing.get("city") or "",
                           text.read_text(encoding="utf-8")):
            return True
    return False


def maps_checks(primary: Path) -> dict[str, list[dict]]:
    checks = defaultdict(list)
    for path in _files(primary):
        data = json.loads(path.read_text(encoding="utf-8"))
        listing = data.get("listing") or {}
        record = data.get("record") or {}
        lid = listing.get("id") or listing.get("source_id")
        if not lid or any(v and v != lid for v in (listing.get("source_id"), record.get("source_id"))):
            raise ValueError(f"Inconsistent Google listing IDs in {path}")
        findings = _findings(record)
        inferred = [f for f in findings if f.get("website_found_via") == "search_result_hostname"]
        if inferred and not _website_matches_branch(path.parents[1], data, lid):
            for finding in inferred:
                finding.setdefault("review", "unverified_merchant_branch")
        direct = data.get("merchant_ordering") or {}
        if direct.get("status") == "confirmed" and (url := _url(direct.get("url"))):
            if not any(f.get("url") == url for f in findings):
                findings.append({"channel": "merchant_website", "method": "confirmed_checkout",
                                 "label": direct.get("provider"), "url": url})
        checks[lid].append({
            "receipt": f"{path.parents[1].name}/results/{path.name}",
            "checked_at": record.get("checked_at") or "", "outcome": record.get("result") or "unknown",
            "first_party": any(str(e).endswith("-first-party") for e in data.get("evidence", [])),
            "findings": findings,
        })
    return checks


def _attach_history(records: list[SourceRecord], path: Path) -> dict:
    index = defaultdict(list)
    for m in records:
        if m.source in ("osm", "overture"):
            index[m.source, m.source_id.split("/")[-1]].append(m)
    named = defaultdict(list)
    for line_no, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
        if not line.strip():
            continue
        row = json.loads(line)
        key = (row.get("source") or "osm", str(row.get("source_id") or row.get("osm_id") or "").split("/")[-1])
        matches = index.get(key, [])
        if len(matches) != 1:
            continue
        named[row["name"], row.get("city")].append(matches[0])
        matches[0].discovery_checks.append({
            "receipt": f"{path.name}:{line_no}", "checked_at": row.get("checked_at") or "",
            "outcome": row["result"], "findings": _findings(row, historical=True),
        })
    return named


def attach_maps_discovery(records: list[SourceRecord], paths: dict[str, Path]) -> None:
    checks = maps_checks(paths["google_fleet_results"])
    by_id = {m.source_id: m for m in records}
    for m in records:
        m.discovery_checks.extend(checks.get(m.source_id, []))
        # Keep a stable operating-status baseline. Later failures and closure disagreements
        # remain dated observations rather than evidence that an ordering channel vanished.
        if not m.extra.get("fleet_outcome"):
            resolved = [c for c in m.discovery_checks if c["outcome"] not in ("resolution_failed", "unknown")]
            if resolved:
                from .closures import classify_google_closure
                result = max(resolved, key=lambda c: c["checked_at"])["outcome"]
                m.extra["fleet_outcome"] = result
                m.closure_status, signals = classify_google_closure(fleet_result=result)
                m.closure_signals = tuple(signals)

    for key in ("provider_reviews", "provider_confirmations"):
        path = paths.get(key)
        if not path or not path.exists():
            continue
        for row in json.loads(path.read_text(encoding="utf-8")):
            m = by_id.get(row["listing_id"])
            if not m:
                continue
            if row["restaurant"] != m.name or row["address"] != m.extra["listing_address"]:
                raise ValueError(f"Stale {path.name} branch identity for {m.key}")
            if row.get("hold") and not row.get("ordering_url"):
                m.extra.setdefault("provider_holds", {})[row["provider"]] = row["hold"]
                continue
            channel = _channel(row["provider"])
            url = storefront_url(channel, row["ordering_url"])
            if not channel or not url:
                raise ValueError(f"Unrecognized confirmation for {m.key} in {path.name}")
            finding = {"channel": channel, "label": row["provider"], "method": "verified_branch",
                       "url": url, "evidence": row.get("evidence") or path.name}
            if row.get("hold"):
                # A reported missing listing applies only to this URL/store ID.
                finding.update(method="branch_review", review=row["hold"])
            elif row.get("catalog_name"):
                phone = row["verified_phone"]
                if phone not in m.phones or channel not in STORE_IDS:
                    raise ValueError(f"Stale marketplace identity for {m.key} in {path.name}")
                finding.update(catalog_name=row["catalog_name"], verified_phone=phone)
                key = f"{channel}:{STORE_IDS[channel](url)}"
                m.extra.setdefault("verified_catalog_links", {})[key] = finding
            if row.get("location_id"):
                finding["location_id"] = row["location_id"]
            m.discovery_checks.append({"receipt": path.name, "checked_at": row.get("verified_on", ""),
                                       "outcome": "review" if row.get("hold") else "confirmed", "findings": [finding]})

    # These one-off offline replays predate listing IDs in the comparison exports.
    # Require a unique exact match against both the original name and the full Maps address.
    comp = paths["google_maps_cleaned"].parent
    index = defaultdict(list)
    for m in records:
        index[m.name, m.extra["listing_address"]].append(m)
    for name in ("dec13-misses-replay.json", "dec19-three-provider-recheck.json"):
        path = comp / name
        if not path.is_file():
            continue
        data = json.loads(path.read_text(encoding="utf-8"))
        replay = isinstance(data, list)
        for case in data if replay else data["cases"]:
            matches = index[case["name"], case["address"]]
            if len(matches) != 1:
                continue
            findings = []
            for lab in case.get("recovered", []):
                findings.append({"label": lab, "channel": _channel(lab), "method": "address_replay"})
            for search in case.get("searches", []):
                if search["panel_matched"] or search["location_match"]:
                    for item in search["picker"]:
                        ch = _channel(item["provider"])
                        findings.append({"channel": ch, "label": item["provider"], "method": "google_chooser",
                                         **_destination(ch, item.get("destination")), "query": search["query"]})
            for site in case.get("sites", []):
                for link in site.get("links", []):
                    url = _url(link.get("href"))
                    vendor = storefront(url)
                    if vendor:
                        findings.append({"channel": _channel(vendor), "label": vendor,
                                         "method": "merchant_website", "url": url})
            matches[0].discovery_checks.append({
                "receipt": name, "checked_at": "2026-12-13" if replay else data["checked_at"],
                "outcome": "replay" if replay else "recheck", "findings": findings,
            })


def attach_history(records: list[SourceRecord], path: Path | None) -> None:
    if not path or not path.exists():
        return
    named = _attach_history(records, path)
    for file in sorted(path.parent.glob("*-target-supplements.json")):
        doc = json.loads(file.read_text(encoding="utf-8"))
        slug = file.name.removesuffix("-target-supplements.json")
        for target in doc.get("targets", []):
            # Supplements that amend a single row of the old discovery table inherit
            # its source ID. Never use this join to match restaurants in the registry.
            if target.get("osm_id"):
                matches = [r for r in records if r.source == "osm" and
                           r.source_id.split("/")[-1] == str(target["osm_id"])]
            else:
                matches = named.get((target.get("name"), target.get("city")), [])
            if slug == "owner":
                # Superseded by the native location match. The old OSM target points
                # to Pizza Connection at 1075, not the store at 1077 Southfield.
                continue
            url = storefront_url(slug, target.get("ordering_url"))
            if len(matches) == 1 and url:
                matches[0].discovery_checks.append({
                    "receipt": file.name, "outcome": "supplement", "checked_at": "",
                    "findings": [{"channel": slug, "method": "supplement", "url": url, "label": slug}],
                })


def merge_discovery(members: list[SourceRecord], channels: dict, inactive: dict,
                    catalog_stores: set[tuple[str, str]] | None = None, *,
                    retail_only: bool = False) -> list[dict]:
    """Retain every outcome. Select URLs by branch evidence, then observation date."""
    history = []
    holds = {k: v for m in members for k, v in m.extra.get("provider_holds", {}).items()}
    # Reviews are attached to a Maps listing, but an older marketplace record
    # may already have put the same store in the active channel list.
    missing = defaultdict(set)
    for member in members:
        for check in member.discovery_checks:
            for finding in check["findings"]:
                ch = finding["channel"]
                if finding.get("review") == "listing_reported_missing" and ch in STORE_IDS:
                    if sid := STORE_IDS[ch](finding.get("url")):
                        missing[ch].add(sid)
    retired = {}
    for ch, ids in missing.items():
        info = channels.get(ch)
        if not info:
            continue
        sid = info.get("store_id") or STORE_IDS[ch](info.get("store_url"))
        if not sid or str(sid) in ids:
            del channels[ch]
            if sid:
                retired[ch] = {**info, "inactive_signals": ["listing_reported_missing"]}
    for ch in holds:
        if channels.get(ch, {}).get("discovered_via") == "maps_provider_fleet":
            del channels[ch]
    for ch in list(inactive):
        if channels.get(ch, {}).get("discovered_via") == "maps_provider_fleet":
            del channels[ch]
    candidates = defaultdict(list)
    live = any(m.source == "google" and m.closure_status == "open" for m in members) or bool(channels)
    for member in members:
        for check in deepcopy(member.discovery_checks):
            check["source_key"] = member.key
            history.append(check)
            for finding in check["findings"]:
                ch = finding["channel"]
                method = finding["method"]
                url = finding.get("url")
                prior = channels.get(ch, {})
                store_id = STORE_IDS[ch](url) if url and ch in STORE_IDS else None
                reason = holds.get(ch) or finding.get("review")
                if not ch:
                    reason = "unclassified_label"
                elif check["outcome"] in EXCLUDED:
                    reason = check["outcome"]
                elif retail_only:
                    reason = "retail_without_food_counter"
                elif ch in missing and (not store_id or store_id in missing[ch]):
                    # A bare provider mention cannot establish a replacement.
                    reason = reason or ("listing_reported_missing" if store_id else "unverified_replacement")
                elif ch in inactive and not prior:
                    reason = "inactive_marketplace"
                elif member.closure_status in CLOSED | {"disused_or_historical"}:
                    reason = "closed_source"
                elif method == "historical" and ch == "owner":
                    reason = "legacy_owner_needs_branch"
                elif method == "historical" and not live:
                    reason = "historical_branch_only"
                elif member.closure_status == "resolution_failed" and not live and not url:
                    reason = "unresolved_branch"
                elif store_id and prior.get("store_id") and str(prior["store_id"]) != store_id:
                    reason = "different_store_id"
                elif store_id and not prior.get("store_id") and (ch, store_id) in (catalog_stores or ()):
                    reason = "store_on_another_branch"
                elif method in {"merchant_website", "google_organic_result"} and url and ch == "toast":
                    # Multi-branch sites link to all locations. Never select a sibling's
                    # address merely because its link occurs first.
                    number = re.match(r"\d+", member.street)
                    addresses = re.findall(r"-(\d{3,6})-[a-z]", urlsplit(url).path.split("/item-")[0])
                    if number and addresses and number.group() not in addresses:
                        reason = "different_street_number"
                if reason:
                    finding["review"] = reason
                    continue
                rank = {"verified_branch": 5, "supplement": 4, "historical": 1}.get(method, 3)
                candidates[ch].append(((bool(url), rank, check["checked_at"], check["receipt"]), finding, check))

    for ch, options in sorted(candidates.items()):
        _, best, check = max(options, key=lambda row: row[0])
        is_maps = check["source_key"].startswith("google:")
        info = channels.setdefault(ch, {
            "channel": ch, "store_id": None, "store_url": None,
            "discovered_via": "maps_provider_fleet" if is_maps else "historical_discovery",
            "is_direct_pos": ch in DIRECT_POS_CHANNELS, "promoted_hybrid": False,
        })
        if info["discovered_via"] == "marketplace_discovery" and any(
                c["source_key"].startswith("google:") for _, _, c in options):
            info["corroborated_by_maps_fleet"] = True
        if best.get("url") and (not info.get("store_url") or (
                info["discovered_via"] != "marketplace_discovery" and best["method"] != "historical")):
            info["store_url"] = best["url"]
        if best.get("location_id") and not info.get("store_id"):
            info["store_id"] = best["location_id"]
        info["discovery_receipt"] = check["receipt"]
        info["discovery_method"] = best["method"]
    # Apply after selection so a new store ID can still be accepted.
    inactive.update(retired)
    return sorted(history, key=lambda item: (item["checked_at"], item["receipt"], item["source_key"]))


def review_candidates(history: list[dict], channels: dict) -> list[dict]:
    """Group flags by provider and public destination within a single branch."""
    groups = {}
    for check in history:
        for finding in check["findings"]:
            # A matched picker can establish a provider even when its destination
            # is only a directory or an alias. Keep that link for review too.
            reason = finding.get("review") or ("unverified_destination" if finding.get("review_url") else "")
            if not reason:
                continue
            ch = finding["channel"]
            url = finding.get("url") or finding.get("review_url") or ""
            if not url and ch in channels:
                # An older name-only mention adds nothing to an established provider.
                continue
            label = finding.get("label") or ch
            key = (ch, "" if ch else label, url)
            candidate = groups.setdefault(key, {
                "channel": ch, "url": url or None, "labels": set(), "reasons": set(),
                "methods": set(), "receipts": set(), "last_seen": "",
            })
            candidate["labels"].add(label)
            candidate["reasons"].add(reason)
            candidate["methods"].add(finding["method"])
            candidate["receipts"].add(check["receipt"])
            candidate["last_seen"] = max(candidate["last_seen"], check["checked_at"])

    results = []
    for key, candidate in sorted(groups.items()):
        ch, _, url = key
        selected = channels.get(ch, {}).get("store_url")
        if not ch:
            scope = "unclassified"
        elif ch not in channels:
            scope = "possible_provider"
        elif not selected:
            scope = "missing_store_url"
        elif url == selected:
            scope = "also_selected"
        else:
            scope = "alternate_url"
        candidate["scope"] = scope
        for field in ("labels", "reasons", "methods", "receipts"):
            candidate[field] = sorted(candidate[field])
        results.append(candidate)
    return results
