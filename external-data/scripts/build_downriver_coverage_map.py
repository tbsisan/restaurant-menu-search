#!/usr/bin/env python3
"""Build an interactive MapLibre GL coverage map for the Downriver bounding box.

Reuses MapLibre GL and Wayne County municipal boundaries from
~/Projects/land-ownership-viewer (read-only; never modifies that repo) and writes
self-contained static assets into:
    external-data/derived-untracked/marketplace-discovery/map-viewer/
"""
from __future__ import annotations

import json
import math
import shutil
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[2]
DISC_DIR = ROOT / "external-data/derived-untracked/marketplace-discovery"
OVERTURE_PATH = ROOT / "external-data/derived/downriver-overture-restaurants.jsonl"
LOV_ROOT = Path.home() / "Projects/land-ownership-viewer"
MUNI_DIR = LOV_ROOT / "external-data/raw-untracked/municipal-boundaries"
MAPLIBRE_DIST = LOV_ROOT / "node_modules/maplibre-gl/dist"
OUT_DIR = DISC_DIR / "map-viewer"

# Downriver bounding box (external-data/README.md)
BBOX = {
    "west": -83.4453,
    "south": 42.0529,
    "east": -83.1088,
    "north": 42.3332,
}
DTW_CENTER = (42.2124, -83.3534)

ANCHORS = [
    {"id": "southgate", "name": "Southgate, MI", "lat": 42.2142, "lon": -83.1941, "color": "#2563eb"},
    {"id": "wayne", "name": "Wayne, MI", "lat": 42.2814, "lon": -83.3863, "color": "#059669"},
    {"id": "flat-rock", "name": "Flat Rock, MI", "lat": 42.0964, "lon": -83.2924, "color": "#ea580c"},
    {"id": "dearborn", "name": "Dearborn, MI", "lat": 42.3383, "lon": -83.1756, "color": "#db2777"},
    {"id": "taylor", "name": "Taylor, MI", "lat": 42.2409, "lon": -83.2697, "color": "#0891b2"},
    {"id": "garden-city", "name": "Garden City, MI", "lat": 42.3256, "lon": -83.3310, "color": "#9333ea"},
    {"id": "trenton", "name": "Trenton, MI", "lat": 42.1395, "lon": -83.1783, "color": "#ca8a04"},
    {"id": "woodhaven", "name": "Woodhaven, MI", "lat": 42.1390, "lon": -83.2418, "color": "#0d9488"},
    {"id": "westland", "name": "Westland, MI", "lat": 42.3242, "lon": -83.4002, "color": "#6366f1"},
    {"id": "belleville", "name": "Belleville, MI", "lat": 42.2048, "lon": -83.4852, "color": "#be185d"},
    {"id": "wyandotte", "name": "Wyandotte, MI", "lat": 42.2142, "lon": -83.1499, "color": "#4f46e5"},
]


def haversine_mi(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    r = 3958.8
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dp = math.radians(lat2 - lat1)
    dl = math.radians(lon2 - lon1)
    a = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return 2.0 * r * math.asin(math.sqrt(a))


def in_bbox(lat: float | None, lon: float | None) -> bool:
    if lat is None or lon is None:
        return False
    return BBOX["south"] <= lat <= BBOX["north"] and BBOX["west"] <= lon <= BBOX["east"]


def load_jsonl(path: Path) -> list[dict[str, Any]]:
    if not path.exists():
        return []
    rows: list[dict[str, Any]] = []
    with path.open("r", encoding="utf-8") as fh:
        for line in fh:
            if line.strip():
                rows.append(json.loads(line))
    return rows


def to_point_features(rows: list[dict[str, Any]], *, source_label: str) -> list[dict[str, Any]]:
    feats: list[dict[str, Any]] = []
    for r in rows:
        la, lo = r.get("latitude"), r.get("longitude")
        if la is None or lo is None:
            continue
        feats.append(
            {
                "type": "Feature",
                "geometry": {"type": "Point", "coordinates": [round(float(lo), 5), round(float(la), 5)]},
                "properties": {
                    "name": str(r.get("name") or "")[:80],
                    "city": str(r.get("city") or ""),
                    "source": source_label,
                    "in_bbox": in_bbox(float(la), float(lo)),
                },
            }
        )
    return feats


def _ring_centroid(ring: list[list[float]]) -> tuple[float, float]:
    xs = [pt[0] for pt in ring]
    ys = [pt[1] for pt in ring]
    return (sum(xs) / len(xs), sum(ys) / len(ys))


def build_municipalities() -> tuple[dict[str, Any], dict[str, Any]]:
    poly_feats: list[dict[str, Any]] = []
    label_feats: list[dict[str, Any]] = []
    if not MUNI_DIR.exists():
        return {"type": "FeatureCollection", "features": []}, {"type": "FeatureCollection", "features": []}

    for path in sorted(MUNI_DIR.glob("*-city-boundary.geojson")):
        data = json.loads(path.read_text(encoding="utf-8"))
        for feat in data.get("features") or []:
            geom = feat.get("geometry") or {}
            props = feat.get("properties") or {}
            name = str(props.get("NAME") or path.stem.replace("-city-boundary", "").replace("-", " ").title())
            gtype = geom.get("type")
            coords = geom.get("coordinates")
            if not coords:
                continue
            # Keep only polygons that come anywhere near the extended Downriver view
            best_ring = None
            if gtype == "Polygon":
                best_ring = coords[0]
            elif gtype == "MultiPolygon":
                best_ring = max((poly[0] for poly in coords if poly), key=len, default=None)
            if not best_ring:
                continue
            cx, cy = _ring_centroid(best_ring)
            poly_feats.append(
                {
                    "type": "Feature",
                    "geometry": geom,
                    "properties": {"name": name, "label": str(props.get("LABEL") or name)},
                }
            )
            label_feats.append(
                {
                    "type": "Feature",
                    "geometry": {"type": "Point", "coordinates": [round(cx, 5), round(cy, 5)]},
                    "properties": {"name": name},
                }
            )
    return (
        {"type": "FeatureCollection", "features": poly_feats},
        {"type": "FeatureCollection", "features": label_feats},
    )


def compute_uncovered_overture(
    overture_pts: list[dict[str, Any]],
    covered_rows: list[dict[str, Any]],
    *,
    radius_mi: float = 0.15,
    source_label: str,
) -> list[dict[str, Any]]:
    """Fast spatial-grid check for non-DTW Overture restaurants without a nearby platform pin."""
    cell_deg = 0.004  # ~0.27 mi
    grid: dict[tuple[int, int], list[tuple[float, float]]] = {}
    for r in covered_rows:
        la, lo = r.get("latitude"), r.get("longitude")
        if la is None or lo is None:
            continue
        la_f, lo_f = float(la), float(lo)
        key = (int(la_f / cell_deg), int(lo_f / cell_deg))
        grid.setdefault(key, []).append((la_f, lo_f))

    gaps: list[dict[str, Any]] = []
    for feat in overture_pts:
        lo, la = feat["geometry"]["coordinates"]
        if haversine_mi(la, lo, *DTW_CENTER) <= 1.2:
            continue
        gx, gy = int(la / cell_deg), int(lo / cell_deg)
        matched = False
        for dx in (-1, 0, 1):
            for dy in (-1, 0, 1):
                for cla, clo in grid.get((gx + dx, gy + dy), ()):
                    if haversine_mi(la, lo, cla, clo) <= radius_mi:
                        matched = True
                        break
                if matched:
                    break
            if matched:
                break
        if not matched:
            gaps.append(
                {
                    "type": "Feature",
                    "geometry": feat["geometry"],
                    "properties": {
                        "name": feat["properties"]["name"],
                        "city": feat["properties"]["city"],
                        "source": source_label,
                        "in_bbox": True,
                    },
                }
            )
    return gaps


def _non_restaurant_ids(prefixes: list[str]) -> set[str]:
    excl: set[str] = set()
    for pref in prefixes:
        for r in load_jsonl(DISC_DIR / f"{pref}-all-stores.jsonl"):
            if r.get("is_restaurant") is False:
                excl.add(str(r["store_id"]))
    return excl


def _clean_rows(rows: list[dict[str, Any]], excluded_ids: set[str]) -> list[dict[str, Any]]:
    return [r for r in rows if str(r["store_id"]) not in excluded_ids]


def _load_platform_union(platform: str) -> tuple[list[dict[str, Any]], int]:
    """Load and deduplicate all non-empty `*-restaurants.jsonl` runs for a platform."""
    rest_files = sorted(DISC_DIR.glob(f"{platform}-*-restaurants.jsonl"))
    prefixes = [p.name[: -len("-restaurants.jsonl")] for p in rest_files]
    excl = _non_restaurant_ids(prefixes)
    by_id: dict[str, dict[str, Any]] = {}
    active_runs = 0
    for p in rest_files:
        rows = _clean_rows(load_jsonl(p), excl)
        if not rows:
            continue
        active_runs += 1
        for r in rows:
            sid = str(r["store_id"])
            if sid not in by_id or (by_id[sid].get("latitude") is None and r.get("latitude") is not None):
                by_id[sid] = r
    return list(by_id.values()), active_runs


def build_datasets() -> dict[str, Any]:
    # DoorDash (base 4 geo-anchored runs + any extra geo-anchored runs; city-pages-under50 SEO records have no lat/lon)
    dd_all_files = sorted(DISC_DIR.glob("doordash-*-restaurants.jsonl"))
    dd_prefixes = [p.name[: -len("-restaurants.jsonl")] for p in dd_all_files]
    dd_excl = _non_restaurant_ids(dd_prefixes)
    dd_sg = _clean_rows(load_jsonl(DISC_DIR / "doordash-southgate-mi-restaurants.jsonl"), dd_excl)
    dd_wy = _clean_rows(load_jsonl(DISC_DIR / "doordash-wayne-mi-restaurants.jsonl"), dd_excl)
    dd_fr = _clean_rows(load_jsonl(DISC_DIR / "doordash-flat-rock-mi-restaurants.jsonl"), dd_excl)
    dd_db = _clean_rows(load_jsonl(DISC_DIR / "doordash-dearborn-mi-restaurants.jsonl"), dd_excl)
    dd_base_names = {
        "doordash-southgate-mi-restaurants.jsonl",
        "doordash-wayne-mi-restaurants.jsonl",
        "doordash-flat-rock-mi-restaurants.jsonl",
        "doordash-dearborn-mi-restaurants.jsonl",
        "doordash-city-pages-under50-restaurants.jsonl",
    }
    dd_extra_raw: list[dict[str, Any]] = []
    for p in dd_all_files:
        if p.name in dd_base_names:
            continue
        dd_extra_raw.extend(_clean_rows(load_jsonl(p), dd_excl))
    dd_extra = list({r["store_id"]: r for r in dd_extra_raw}.values())
    dd_sg_ids = {r["store_id"] for r in dd_sg}
    dd_wy_new = [r for r in dd_wy if r["store_id"] not in dd_sg_ids]
    dd_prev_ids = dd_sg_ids | {r["store_id"] for r in dd_wy}
    dd_fr_new = [r for r in dd_fr if r["store_id"] not in dd_prev_ids]
    dd_prev3_ids = dd_prev_ids | {r["store_id"] for r in dd_fr}
    dd_db_new = [r for r in dd_db if r["store_id"] not in dd_prev3_ids]
    dd_prev4_ids = dd_prev3_ids | {r["store_id"] for r in dd_db}
    dd_extra_new = [r for r in dd_extra if r["store_id"] not in dd_prev4_ids]
    dd_all = list({r["store_id"]: r for r in dd_sg + dd_wy + dd_fr + dd_db + dd_extra}.values())

    # Grubhub (4 core anchors + any extra anchors + city-dinner-10, auto-discovered)
    gh_core_prefixes = {
        "grubhub-southgate-mi",
        "grubhub-southgate-mi-midday",
        "grubhub-wayne-mi",
        "grubhub-flat-rock-mi",
        "grubhub-dearborn-mi",
    }
    gh_all_files = sorted(DISC_DIR.glob("grubhub-*-restaurants.jsonl"))
    gh_prefixes = [p.name[: -len("-restaurants.jsonl")] for p in gh_all_files]
    gh_excl = _non_restaurant_ids(gh_prefixes)
    gh_sg_map = {
        r["store_id"]: r
        for r in _clean_rows(
            load_jsonl(DISC_DIR / "grubhub-southgate-mi-restaurants.jsonl")
            + load_jsonl(DISC_DIR / "grubhub-southgate-mi-midday-restaurants.jsonl"),
            gh_excl,
        )
    }
    gh_wy = _clean_rows(load_jsonl(DISC_DIR / "grubhub-wayne-mi-restaurants.jsonl"), gh_excl)
    gh_fr = _clean_rows(load_jsonl(DISC_DIR / "grubhub-flat-rock-mi-restaurants.jsonl"), gh_excl)
    gh_db = _clean_rows(load_jsonl(DISC_DIR / "grubhub-dearborn-mi-restaurants.jsonl"), gh_excl)
    gh_extra_raw: list[dict[str, Any]] = []
    for p in gh_all_files:
        prefix = p.name[: -len("-restaurants.jsonl")]
        if prefix not in gh_core_prefixes:
            gh_extra_raw.extend(_clean_rows(load_jsonl(p), gh_excl))
    gh_extra = list({r["store_id"]: r for r in gh_extra_raw}.values())
    gh_wy_new = [r for r in gh_wy if r["store_id"] not in gh_sg_map]
    gh_sgwy_ids = set(gh_sg_map) | {r["store_id"] for r in gh_wy}
    gh_fr_new = [r for r in gh_fr if r["store_id"] not in gh_sgwy_ids]
    gh_prev3_ids = gh_sgwy_ids | {r["store_id"] for r in gh_fr}
    gh_db_new = [r for r in gh_db if r["store_id"] not in gh_prev3_ids]
    gh_prev4_ids = gh_prev3_ids | {r["store_id"] for r in gh_db}
    gh_extra_new = list({r["store_id"]: r for r in gh_extra if r["store_id"] not in gh_prev4_ids}.values())
    gh_all = list({**gh_sg_map, **{r["store_id"]: r for r in gh_wy + gh_fr + gh_db + gh_extra}}.values())

    # Uber Eats (browse anchors + all /pickup city sweeps + all /brand-city sweeps, excluding known retail)
    ue_all_files = sorted(DISC_DIR.glob("ubereats-*-restaurants.jsonl"))
    ue_prefixes = [p.name[: -len("-restaurants.jsonl")] for p in ue_all_files]
    ue_excl = _non_restaurant_ids(ue_prefixes)
    ue_sg = _clean_rows(load_jsonl(DISC_DIR / "ubereats-southgate-mi-restaurants.jsonl"), ue_excl)
    ue_wy = _clean_rows(load_jsonl(DISC_DIR / "ubereats-wayne-mi-restaurants.jsonl"), ue_excl)
    ue_fr = _clean_rows(load_jsonl(DISC_DIR / "ubereats-flat-rock-mi-restaurants.jsonl"), ue_excl)
    ue_pickup_raw: list[dict[str, Any]] = []
    for p in sorted(DISC_DIR.glob("ubereats-city-pickup-*-restaurants.jsonl")):
        ue_pickup_raw.extend(_clean_rows(load_jsonl(p), ue_excl))
    ue_pickup = list({r["store_id"]: r for r in ue_pickup_raw}.values())
    ue_bc_raw: list[dict[str, Any]] = []
    for p in sorted(DISC_DIR.glob("ubereats-brand-city-*-restaurants.jsonl")):
        ue_bc_raw.extend(_clean_rows(load_jsonl(p), ue_excl))
    ue_bc = list({r["store_id"]: r for r in ue_bc_raw}.values())
    ue_base_names = {
        "ubereats-southgate-mi-restaurants.jsonl",
        "ubereats-wayne-mi-restaurants.jsonl",
        "ubereats-flat-rock-mi-restaurants.jsonl",
    }
    ue_extra_raw: list[dict[str, Any]] = []
    for p in ue_all_files:
        if p.name in ue_base_names or p.name.startswith(("ubereats-city-pickup-", "ubereats-brand-city-")):
            continue
        ue_extra_raw.extend(_clean_rows(load_jsonl(p), ue_excl))
    ue_extra = list({r["store_id"]: r for r in ue_extra_raw}.values())

    ue_sg_ids = {r["store_id"] for r in ue_sg}
    ue_wy_new = [r for r in ue_wy if r["store_id"] not in ue_sg_ids]
    ue_prev2_ids = ue_sg_ids | {r["store_id"] for r in ue_wy}
    ue_fr_new = [r for r in ue_fr if r["store_id"] not in ue_prev2_ids]
    ue_prev3_ids = ue_prev2_ids | {r["store_id"] for r in ue_fr}
    ue_p10_new = [r for r in ue_pickup if r["store_id"] not in ue_prev3_ids]
    ue_prev4_ids = ue_prev3_ids | {r["store_id"] for r in ue_pickup}
    ue_bc_new = [r for r in ue_bc if r["store_id"] not in ue_prev4_ids]
    ue_prev5_ids = ue_prev4_ids | {r["store_id"] for r in ue_bc}
    ue_extra_new = [r for r in ue_extra if r["store_id"] not in ue_prev5_ids]
    ue_all = list({r["store_id"]: r for r in ue_sg + ue_wy + ue_fr + ue_pickup + ue_bc + ue_extra}.values())

    # Toast Local (all 7 anchors)
    to_all, to_runs = _load_platform_union("toast")

    # Newly added & saturated ordering platforms (7 platforms; takeoutstar shares identical IDs with fivestar)
    fs_all, fs_runs = _load_platform_union("fivestar")
    slice_all, slice_runs = _load_platform_union("slice")
    menufy_all, menufy_runs = _load_platform_union("menufy")
    bm_all, bm_runs = _load_platform_union("beyondmenu")
    cn_all, cn_runs = _load_platform_union("chownow")
    es_all, es_runs = _load_platform_union("eatstreet")
    ghf_all, ghf_runs = _load_platform_union("gohalalfood")

    all_11_rows = dd_all + ue_all + gh_all + to_all + fs_all + slice_all + menufy_all + bm_all + cn_all + es_all + ghf_all

    # Overture baseline
    ov_feats: list[dict[str, Any]] = []
    for r in load_jsonl(OVERTURE_PATH):
        coords = (r.get("geometry") or {}).get("coordinates") or []
        if len(coords) < 2:
            continue
        props = r.get("properties") or {}
        names = props.get("names") or {}
        name = names.get("primary") if isinstance(names, dict) else str(props.get("name") or "")
        addrs = props.get("addresses") or []
        city = str(addrs[0].get("locality") or "") if addrs and isinstance(addrs[0], dict) else ""
        region = str(addrs[0].get("region") or "") if addrs and isinstance(addrs[0], dict) else ""
        ov_feats.append(
            {
                "type": "Feature",
                "geometry": {"type": "Point", "coordinates": [round(float(coords[0]), 5), round(float(coords[1]), 5)]},
                "properties": {"name": str(name or "")[:80], "city": city, "region": region, "source": "Overture baseline", "in_bbox": True},
            }
        )

    ov_us_feats = [
        f for f in ov_feats
        if f["properties"]["region"] not in ("ON", "Ontario")
        and f["properties"]["city"].lower() not in ("amherstburg", "lasalle", "windsor")
    ]
    dd_gaps = compute_uncovered_overture(ov_us_feats, dd_all, source_label="Overture MI gap (no DoorDash <=0.15mi)")
    ue_gaps = compute_uncovered_overture(ov_us_feats, ue_all, source_label="Overture MI gap (no Uber Eats <=0.15mi)")
    gh_gaps = compute_uncovered_overture(ov_us_feats, gh_all, source_label="Overture MI gap (no Grubhub <=0.15mi)")
    any_gaps = compute_uncovered_overture(ov_us_feats, all_11_rows, source_label="Overture MI gap (none of 11 platforms <=0.15mi)")

    layers = {
        "dd_sg": {"label": "DoorDash — Southgate", "color": "#2563eb", "defaultOn": True, "features": to_point_features(dd_sg, source_label="DoorDash (Southgate)")},
        "dd_wy_new": {"label": "DoorDash — Wayne (new)", "color": "#10b981", "defaultOn": True, "features": to_point_features(dd_wy_new, source_label="DoorDash (Wayne new)")},
        "dd_fr_new": {"label": "DoorDash — Flat Rock (new)", "color": "#f97316", "defaultOn": True, "features": to_point_features(dd_fr_new, source_label="DoorDash (Flat Rock new)")},
        "dd_db_new": {"label": "DoorDash — Dearborn (new)", "color": "#ec4899", "defaultOn": True, "features": to_point_features(dd_db_new, source_label="DoorDash (Dearborn new)")},
        **({"dd_extra_new": {"label": "DoorDash — Extra Anchors (new)", "color": "#6366f1", "defaultOn": True, "features": to_point_features(dd_extra_new, source_label="DoorDash (extra anchors new)")}} if dd_extra_new else {}),
        "ue_sg": {"label": "Uber Eats — Southgate", "color": "#0284c7", "defaultOn": False, "features": to_point_features(ue_sg, source_label="Uber Eats (Southgate)")},
        "ue_wy_new": {"label": "Uber Eats — Wayne (new)", "color": "#06b6d4", "defaultOn": False, "features": to_point_features(ue_wy_new, source_label="Uber Eats (Wayne new)")},
        "ue_fr_new": {"label": "Uber Eats — Flat Rock (new)", "color": "#0d9488", "defaultOn": False, "features": to_point_features(ue_fr_new, source_label="Uber Eats (Flat Rock new)")},
        "ue_p10_new": {"label": "Uber Eats — /pickup Cities (new)", "color": "#16a34a", "defaultOn": False, "features": to_point_features(ue_p10_new, source_label="Uber Eats (/pickup cities new)")},
        "ue_bc_new": {"label": "Uber Eats — /brand-city (new)", "color": "#65a30d", "defaultOn": False, "features": to_point_features(ue_bc_new, source_label="Uber Eats (/brand-city new)")},
        **({"ue_extra_new": {"label": "Uber Eats — Extra Anchors (new)", "color": "#22c55e", "defaultOn": False, "features": to_point_features(ue_extra_new, source_label="Uber Eats (extra anchors new)")}} if ue_extra_new else {}),
        "gh_sg": {"label": "Grubhub — Southgate union", "color": "#7c3aed", "defaultOn": False, "features": to_point_features(list(gh_sg_map.values()), source_label="Grubhub (Southgate)")},
        "gh_wy_new": {"label": "Grubhub — Wayne (new)", "color": "#c026d3", "defaultOn": False, "features": to_point_features(gh_wy_new, source_label="Grubhub (Wayne new)")},
        "gh_fr_new": {"label": "Grubhub — Flat Rock (new)", "color": "#f59e0b", "defaultOn": False, "features": to_point_features(gh_fr_new, source_label="Grubhub (Flat Rock new)")},
        "gh_db_new": {"label": "Grubhub — Dearborn (new)", "color": "#e879f9", "defaultOn": False, "features": to_point_features(gh_db_new, source_label="Grubhub (Dearborn new)")},
        "gh_extra_new": {"label": "Grubhub — Extra Anchors + SEO (new)", "color": "#a855f7", "defaultOn": False, "features": to_point_features(gh_extra_new, source_label="Grubhub (Extra Anchors/SEO new)")},
        "toast_all": {"label": f"Toast Local — {to_runs}-anchor union", "color": "#d97706", "defaultOn": False, "features": to_point_features(to_all, source_label=f"Toast Local ({to_runs} anchors)")},
        "fs_all": {"label": f"FiveStar / ActiveMenus ({fs_runs} market)", "color": "#ef4444", "defaultOn": False, "features": to_point_features(fs_all, source_label="FiveStar Express (ActiveMenus)")},
        "slice_all": {"label": f"Slice — {slice_runs}-anchor union", "color": "#e11d48", "defaultOn": False, "features": to_point_features(slice_all, source_label=f"Slice ({slice_runs} anchors)")},
        "menufy_all": {"label": f"Menufy — {menufy_runs}-anchor union", "color": "#14b8a6", "defaultOn": False, "features": to_point_features(menufy_all, source_label=f"Menufy ({menufy_runs} anchors)")},
        "bm_all": {"label": f"BeyondMenu — {bm_runs}-anchor union", "color": "#8b5cf6", "defaultOn": False, "features": to_point_features(bm_all, source_label=f"BeyondMenu ({bm_runs} anchors)")},
        "cn_all": {"label": f"ChowNow — {cn_runs}-anchor union", "color": "#0ea5e9", "defaultOn": False, "features": to_point_features(cn_all, source_label=f"ChowNow ({cn_runs} anchors)")},
        "es_all": {"label": f"EatStreet — Detroit locale ({es_runs})", "color": "#84cc16", "defaultOn": False, "features": to_point_features(es_all, source_label="EatStreet (Detroit locale)")},
        "ghf_all": {"label": f"Go Halal Food — nearby ({ghf_runs})", "color": "#059669", "defaultOn": False, "features": to_point_features(ghf_all, source_label="Go Halal Food")},
        "ov_all": {"label": "Overture baseline (bbox)", "color": "#475569", "defaultOn": False, "features": ov_feats},
        "any_gaps": {"label": "Gap: Overture w/o ANY (11 plat)", "color": "#9f1239", "defaultOn": False, "features": any_gaps},
        "dd_gaps": {"label": "Gap: Overture w/o DoorDash", "color": "#e11d48", "defaultOn": False, "features": dd_gaps},
        "ue_gaps": {"label": "Gap: Overture w/o Uber Eats", "color": "#f43f5e", "defaultOn": False, "features": ue_gaps},
        "gh_gaps": {"label": "Gap: Overture w/o Grubhub", "color": "#be123c", "defaultOn": False, "features": gh_gaps},
    }
    return layers


HTML_TEMPLATE = r"""<!doctype html>
<html lang="en">
<head>
  <meta charset="utf-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1" />
  <title>Downriver Bounding Box &amp; Scrape Coverage Map</title>
  <link rel="stylesheet" href="./maplibre-gl.css" />
  <style>
    * { box-sizing: border-box; }
    html, body, #map { margin: 0; padding: 0; width: 100%; height: 100%; font-family: Inter, system-ui, -apple-system, sans-serif; }
    #panel {
      position: absolute; top: 12px; left: 12px; z-index: 10;
      width: 340px; max-height: calc(100vh - 24px); overflow-y: auto;
      background: rgba(255,255,255,0.95); backdrop-filter: blur(8px);
      border: 1px solid #cbd5e1; border-radius: 12px;
      box-shadow: 0 10px 30px rgba(15,23,42,0.14);
      padding: 14px 16px; color: #0f172a; font-size: 13px;
    }
    h1 { margin: 0 0 4px; font-size: 15px; font-weight: 700; letter-spacing: -0.01em; }
    .sub { color: #475569; font-size: 11.5px; margin-bottom: 10px; line-height: 1.4; }
    .sec { border-top: 1px solid #e2e8f0; padding-top: 10px; margin-top: 10px; }
    .sec-title { font-size: 11px; font-weight: 700; text-transform: uppercase; letter-spacing: 0.05em; color: #64748b; margin-bottom: 6px; }
    label.row { display: flex; align-items: center; gap: 8px; padding: 3px 0; cursor: pointer; user-select: none; }
    label.row:hover { background: #f8fafc; border-radius: 6px; }
    .dot { width: 10px; height: 10px; border-radius: 999px; flex: 0 0 10px; border: 1px solid rgba(0,0,0,0.2); }
    .cnt { margin-left: auto; font-variant-numeric: tabular-nums; color: #475569; font-size: 11.5px; }
    .btn-row { display: flex; gap: 6px; flex-wrap: wrap; }
    button.pill {
      border: 1px solid #cbd5e1; background: #fff; color: #1e293b;
      border-radius: 999px; padding: 4px 10px; font-size: 11.5px; font-weight: 600; cursor: pointer;
    }
    button.pill.active { background: #0f172a; color: #fff; border-color: #0f172a; }
    #test-readout {
      margin-top: 8px; padding: 8px 10px; border-radius: 8px;
      background: #f5f3ff; border: 1px solid #ddd6fe; color: #4c1d95;
      font-size: 11.5px; line-height: 1.45; display: none;
    }
    .bbox-meta {
      background: #fef2f2; border: 1px solid #fecaca; border-radius: 8px;
      padding: 7px 9px; font-size: 11.5px; color: #7f1d1d; line-height: 1.45;
    }
    .maplibregl-popup-content { font-family: Inter, system-ui, sans-serif; font-size: 12.5px; padding: 8px 10px; border-radius: 8px; }
  </style>
</head>
<body>
  <div id="map"></div>
  <div id="panel">
    <h1>Downriver Bounding Box</h1>
    <div class="sub">Municipal outlines from <code>waynecounty.xyz</code> + live marketplace discovery points.</div>
    <div class="bbox-meta">
      <strong>BBox:</strong> W <code>-83.4453</code> · S <code>42.0529</code> · E <code>-83.1088</code> · N <code>42.3332</code><br/>
      <strong>Span:</strong> ~17.2 mi (E–W) × 19.4 mi (N–S)
    </div>

    <div class="sec">
      <div class="sec-title">Basemap &amp; Overlays</div>
      <div class="btn-row" style="margin-bottom:8px;">
        <button class="pill active" id="style-positron">Positron (Light)</button>
        <button class="pill" id="style-liberty">Liberty (waynecounty.xyz)</button>
      </div>
      <label class="row"><input type="checkbox" id="tog-bbox" checked /> <span>Downriver Bounding Box</span></label>
      <label class="row"><input type="checkbox" id="tog-munis" checked /> <span>Wayne County Cities/Townships</span></label>
      <label class="row"><input type="checkbox" id="tog-anchors" checked /> <span>Scrape Anchors (11 Downriver cities)</span></label>
    </div>

    <div class="sec">
      <div class="sec-title">Anchor Radius Rings</div>
      <div class="btn-row">
        <button class="pill" data-rad="0">Off</button>
        <button class="pill" data-rad="6">6 mi</button>
        <button class="pill active" data-rad="8">8 mi</button>
        <button class="pill" data-rad="10">10 mi</button>
      </div>
      <div style="margin-top:8px;">
        <button class="pill" id="btn-test-pin">Click map to drop test anchor</button>
        <button class="pill" id="btn-clear-pin" style="display:none;">Clear pin</button>
      </div>
      <div id="test-readout"></div>
    </div>

    <div class="sec">
      <div class="sec-title">Scraped Restaurants &amp; Gaps</div>
      <div id="layer-list"></div>
    </div>
  </div>

  <script type="module">
    import * as maplibregl from './maplibre-gl.mjs';

    const BBOX = { west: -83.4453, south: 42.0529, east: -83.1088, north: 42.3332 };
    const STYLES = {
      positron: 'https://tiles.openfreemap.org/styles/positron',
      liberty: 'https://tiles.openfreemap.org/styles/liberty',
    };

    const payload = await (await fetch('./map-data.json')).json();

    function circleGeoJSON(lon, lat, miles, props = {}) {
      const steps = 72;
      const km = miles * 1.609344;
      const dLat = km / 110.574;
      const dLon = km / (111.320 * Math.cos(lat * Math.PI / 180));
      const ring = [];
      for (let i = 0; i <= steps; i++) {
        const a = (i / steps) * 2 * Math.PI;
        ring.push([lon + dLon * Math.cos(a), lat + dLat * Math.sin(a)]);
      }
      return { type: 'Feature', geometry: { type: 'Polygon', coordinates: [ring] }, properties: props };
    }

    function haversineMi(lat1, lon1, lat2, lon2) {
      const R = 3958.8;
      const toR = d => d * Math.PI / 180;
      const dLat = toR(lat2 - lat1), dLon = toR(lon2 - lon1);
      const a = Math.sin(dLat/2)**2 + Math.cos(toR(lat1))*Math.cos(toR(lat2))*Math.sin(dLon/2)**2;
      return 2 * R * Math.asin(Math.sqrt(a));
    }

    function buildBboxMaskGeoJSON() {
      const world = [[-180, -85], [180, -85], [180, 85], [-180, 85], [-180, -85]];
      const hole = [
        [BBOX.west, BBOX.south],
        [BBOX.west, BBOX.north],
        [BBOX.east, BBOX.north],
        [BBOX.east, BBOX.south],
        [BBOX.west, BBOX.south],
      ];
      return {
        type: 'FeatureCollection',
        features: [{ type: 'Feature', geometry: { type: 'Polygon', coordinates: [world, hole] }, properties: {} }]
      };
    }

    function buildBboxLineGeoJSON() {
      return {
        type: 'FeatureCollection',
        features: [{
          type: 'Feature',
          geometry: {
            type: 'LineString',
            coordinates: [
              [BBOX.west, BBOX.south],
              [BBOX.east, BBOX.south],
              [BBOX.east, BBOX.north],
              [BBOX.west, BBOX.north],
              [BBOX.west, BBOX.south],
            ]
          },
          properties: {}
        }]
      };
    }

    function buildAnchorRings(miles) {
      if (!miles) return { type: 'FeatureCollection', features: [] };
      return {
        type: 'FeatureCollection',
        features: payload.anchors.map(a => circleGeoJSON(a.lon, a.lat, miles, { color: a.color, name: a.name }))
      };
    }

    const layerState = {};
    for (const [id, meta] of Object.entries(payload.layers)) {
      layerState[id] = !!meta.defaultOn;
    }
    let currentRadius = 8;
    let testPinMode = false;
    let testPinCoord = null;
    let showBbox = true, showMunis = true, showAnchors = true;

    const map = new maplibregl.Map({
      container: 'map',
      style: STYLES.positron,
      center: [-83.277, 42.193],
      zoom: 10.3,
    });
    map.addControl(new maplibregl.NavigationControl(), 'top-right');
    map.addControl(new maplibregl.ScaleControl({ unit: 'imperial' }), 'bottom-right');

    const popup = new maplibregl.Popup({ closeButton: false, closeOnClick: false, offset: 8 });

    function addAllOverlays() {
      // Outside dimming mask + bbox border
      map.addSource('bbox-mask', { type: 'geojson', data: buildBboxMaskGeoJSON() });
      map.addLayer({
        id: 'bbox-mask-fill', type: 'fill', source: 'bbox-mask',
        layout: { visibility: showBbox ? 'visible' : 'none' },
        paint: { 'fill-color': '#0f172a', 'fill-opacity': 0.12 }
      });

      // Wayne County municipal boundaries
      map.addSource('munis', { type: 'geojson', data: payload.municipalities });
      map.addLayer({
        id: 'muni-line', type: 'line', source: 'munis',
        layout: { visibility: showMunis ? 'visible' : 'none' },
        paint: { 'line-color': '#475569', 'line-width': 1.25, 'line-opacity': 0.7 }
      });
      map.addSource('muni-labels', { type: 'geojson', data: payload.municipality_labels });
      map.addLayer({
        id: 'muni-label-sym', type: 'symbol', source: 'muni-labels',
        layout: {
          visibility: showMunis ? 'visible' : 'none',
          'text-field': ['get', 'name'],
          'text-size': 11,
          'text-font': ['Noto Sans Regular'],
          'text-allow-overlap': false,
        },
        paint: { 'text-color': '#334155', 'text-halo-color': 'rgba(255,255,255,0.9)', 'text-halo-width': 1.5 }
      });

      // Downriver BBox crisp red outline
      map.addSource('bbox-line', { type: 'geojson', data: buildBboxLineGeoJSON() });
      map.addLayer({
        id: 'bbox-outline', type: 'line', source: 'bbox-line',
        layout: { visibility: showBbox ? 'visible' : 'none' },
        paint: { 'line-color': '#dc2626', 'line-width': 3.2 }
      });

      // Anchor rings
      map.addSource('anchor-rings', { type: 'geojson', data: buildAnchorRings(currentRadius) });
      map.addLayer({
        id: 'anchor-rings-fill', type: 'fill', source: 'anchor-rings',
        layout: { visibility: showAnchors && currentRadius > 0 ? 'visible' : 'none' },
        paint: { 'fill-color': ['get', 'color'], 'fill-opacity': 0.05 }
      });
      map.addLayer({
        id: 'anchor-rings-line', type: 'line', source: 'anchor-rings',
        layout: { visibility: showAnchors && currentRadius > 0 ? 'visible' : 'none' },
        paint: { 'line-color': ['get', 'color'], 'line-width': 1.8, 'line-dasharray': [4, 3], 'line-opacity': 0.85 }
      });

      // Point datasets
      for (const [id, meta] of Object.entries(payload.layers)) {
        map.addSource(`pts-${id}`, {
          type: 'geojson',
          data: { type: 'FeatureCollection', features: meta.features }
        });
        const isGap = id.endsWith('_gaps');
        map.addLayer({
          id: `layer-${id}`,
          type: 'circle',
          source: `pts-${id}`,
          layout: { visibility: layerState[id] ? 'visible' : 'none' },
          paint: {
            'circle-radius': isGap ? ['interpolate', ['linear'], ['zoom'], 9, 3.5, 13, 6] : ['interpolate', ['linear'], ['zoom'], 9, 2.4, 13, 5],
            'circle-color': meta.color,
            'circle-opacity': isGap ? 0.9 : 0.78,
            'circle-stroke-color': '#ffffff',
            'circle-stroke-width': isGap ? 1.0 : 0.6,
          }
        });
        map.on('mouseenter', `layer-${id}`, e => {
          map.getCanvas().style.cursor = testPinMode ? 'crosshair' : 'pointer';
          const f = e.features[0];
          const [lon, lat] = f.geometry.coordinates;
          const p = f.properties;
          popup.setLngLat([lon, lat]).setHTML(
            `<strong>${p.name || '(unnamed)'}</strong><br/>` +
            `<span style="color:#475569">${p.source}${p.city ? ' · ' + p.city : ''}</span><br/>` +
            `<span style="font-size:11px;color:#64748b">${lat.toFixed(4)}, ${lon.toFixed(4)}</span>`
          ).addTo(map);
        });
        map.on('mouseleave', `layer-${id}`, () => {
          map.getCanvas().style.cursor = testPinMode ? 'crosshair' : '';
          popup.remove();
        });
      }

      // Anchors pins + labels
      map.addSource('anchors', {
        type: 'geojson',
        data: {
          type: 'FeatureCollection',
          features: payload.anchors.map(a => ({
            type: 'Feature',
            geometry: { type: 'Point', coordinates: [a.lon, a.lat] },
            properties: { name: a.name, color: a.color }
          }))
        }
      });
      map.addLayer({
        id: 'anchors-dot', type: 'circle', source: 'anchors',
        layout: { visibility: showAnchors ? 'visible' : 'none' },
        paint: { 'circle-radius': 7.5, 'circle-color': ['get', 'color'], 'circle-stroke-color': '#ffffff', 'circle-stroke-width': 2.5 }
      });
      map.addLayer({
        id: 'anchors-label', type: 'symbol', source: 'anchors',
        layout: {
          visibility: showAnchors ? 'visible' : 'none',
          'text-field': ['get', 'name'], 'text-size': 12.5, 'text-offset': [0, 1.3],
          'text-font': ['Noto Sans Bold'], 'text-anchor': 'top',
        },
        paint: { 'text-color': '#0f172a', 'text-halo-color': '#ffffff', 'text-halo-width': 2 }
      });

      // Test anchor layer
      map.addSource('test-pin', { type: 'geojson', data: buildTestPinGeoJSON() });
      map.addLayer({
        id: 'test-pin-rings', type: 'line', source: 'test-pin',
        filter: ['==', '$type', 'Polygon'],
        paint: { 'line-color': '#7c3aed', 'line-width': 2, 'line-dasharray': [3, 2] }
      });
      map.addLayer({
        id: 'test-pin-dot', type: 'circle', source: 'test-pin',
        filter: ['==', '$type', 'Point'],
        paint: { 'circle-radius': 8, 'circle-color': '#7c3aed', 'circle-stroke-color': '#fff', 'circle-stroke-width': 2.5 }
      });
    }

    function buildTestPinGeoJSON() {
      if (!testPinCoord) return { type: 'FeatureCollection', features: [] };
      const [lon, lat] = testPinCoord;
      return {
        type: 'FeatureCollection',
        features: [
          circleGeoJSON(lon, lat, 6, { rad: 6 }),
          circleGeoJSON(lon, lat, 8, { rad: 8 }),
          circleGeoJSON(lon, lat, 10, { rad: 10 }),
          { type: 'Feature', geometry: { type: 'Point', coordinates: [lon, lat] }, properties: {} }
        ]
      };
    }

    map.on('style.load', addAllOverlays);

    map.on('click', e => {
      if (!testPinMode) return;
      testPinCoord = [e.lngLat.lng, e.lngLat.lat];
      const src = map.getSource('test-pin');
      if (src) src.setData(buildTestPinGeoJSON());
      document.getElementById('btn-clear-pin').style.display = 'inline-block';

      const anyGaps = payload.layers.any_gaps.features;
      const ddGaps = payload.layers.dd_gaps.features;
      const ueGaps = payload.layers.ue_gaps.features;
      const ghGaps = payload.layers.gh_gaps.features;
      const any8 = anyGaps.filter(f => haversineMi(e.lngLat.lat, e.lngLat.lng, f.geometry.coordinates[1], f.geometry.coordinates[0]) <= 8).length;
      const any10 = anyGaps.filter(f => haversineMi(e.lngLat.lat, e.lngLat.lng, f.geometry.coordinates[1], f.geometry.coordinates[0]) <= 10).length;
      const dd8 = ddGaps.filter(f => haversineMi(e.lngLat.lat, e.lngLat.lng, f.geometry.coordinates[1], f.geometry.coordinates[0]) <= 8).length;
      const dd10 = ddGaps.filter(f => haversineMi(e.lngLat.lat, e.lngLat.lng, f.geometry.coordinates[1], f.geometry.coordinates[0]) <= 10).length;
      const ue8 = ueGaps.filter(f => haversineMi(e.lngLat.lat, e.lngLat.lng, f.geometry.coordinates[1], f.geometry.coordinates[0]) <= 8).length;
      const ue10 = ueGaps.filter(f => haversineMi(e.lngLat.lat, e.lngLat.lng, f.geometry.coordinates[1], f.geometry.coordinates[0]) <= 10).length;
      const gh8 = ghGaps.filter(f => haversineMi(e.lngLat.lat, e.lngLat.lng, f.geometry.coordinates[1], f.geometry.coordinates[0]) <= 8).length;
      const gh10 = ghGaps.filter(f => haversineMi(e.lngLat.lat, e.lngLat.lng, f.geometry.coordinates[1], f.geometry.coordinates[0]) <= 10).length;

      const box = document.getElementById('test-readout');
      box.style.display = 'block';
      box.innerHTML =
        `<strong>Test pin:</strong> ${e.lngLat.lat.toFixed(4)}, ${e.lngLat.lng.toFixed(4)} (rings: 6 / 8 / 10 mi)<br/>` +
        `Uncovered Overture gaps (none of 11 plat): <strong>${any8}</strong> (≤8 mi) · <strong>${any10}</strong> (≤10 mi)<br/>` +
        `Uncovered DoorDash Overture gaps inside: <strong>${dd8}</strong> (≤8 mi) · <strong>${dd10}</strong> (≤10 mi)<br/>` +
        `Uncovered Uber Eats Overture gaps inside: <strong>${ue8}</strong> (≤8 mi) · <strong>${ue10}</strong> (≤10 mi)<br/>` +
        `Uncovered Grubhub Overture gaps inside: <strong>${gh8}</strong> (≤8 mi) · <strong>${gh10}</strong> (≤10 mi)`;
    });

    // Build sidebar layer toggles
    const listEl = document.getElementById('layer-list');
    for (const [id, meta] of Object.entries(payload.layers)) {
      const inBoxCnt = meta.features.filter(f => f.properties.in_bbox).length;
      const lbl = document.createElement('label');
      lbl.className = 'row';
      lbl.innerHTML =
        `<input type="checkbox" data-layer="${id}" ${meta.defaultOn ? 'checked' : ''} />` +
        `<span class="dot" style="background:${meta.color}"></span>` +
        `<span>${meta.label}</span>` +
        `<span class="cnt" title="in bbox / total">${inBoxCnt} / ${meta.features.length}</span>`;
      lbl.querySelector('input').addEventListener('change', ev => {
        layerState[id] = ev.target.checked;
        if (map.getLayer(`layer-${id}`)) {
          map.setLayoutProperty(`layer-${id}`, 'visibility', layerState[id] ? 'visible' : 'none');
        }
      });
      listEl.appendChild(lbl);
    }

    // Basemap toggles
    document.getElementById('style-positron').addEventListener('click', () => {
      document.getElementById('style-positron').classList.add('active');
      document.getElementById('style-liberty').classList.remove('active');
      map.setStyle(STYLES.positron);
    });
    document.getElementById('style-liberty').addEventListener('click', () => {
      document.getElementById('style-liberty').classList.add('active');
      document.getElementById('style-positron').classList.remove('active');
      map.setStyle(STYLES.liberty);
    });

    // Overlay toggles
    document.getElementById('tog-bbox').addEventListener('change', e => {
      showBbox = e.target.checked;
      for (const lid of ['bbox-mask-fill', 'bbox-outline']) {
        if (map.getLayer(lid)) map.setLayoutProperty(lid, 'visibility', showBbox ? 'visible' : 'none');
      }
    });
    document.getElementById('tog-munis').addEventListener('change', e => {
      showMunis = e.target.checked;
      for (const lid of ['muni-line', 'muni-label-sym']) {
        if (map.getLayer(lid)) map.setLayoutProperty(lid, 'visibility', showMunis ? 'visible' : 'none');
      }
    });
    document.getElementById('tog-anchors').addEventListener('change', e => {
      showAnchors = e.target.checked;
      for (const lid of ['anchors-dot', 'anchors-label']) {
        if (map.getLayer(lid)) map.setLayoutProperty(lid, 'visibility', showAnchors ? 'visible' : 'none');
      }
      const vis = showAnchors && currentRadius > 0 ? 'visible' : 'none';
      for (const lid of ['anchor-rings-fill', 'anchor-rings-line']) {
        if (map.getLayer(lid)) map.setLayoutProperty(lid, 'visibility', vis);
      }
    });

    // Radius buttons
    document.querySelectorAll('button[data-rad]').forEach(btn => {
      btn.addEventListener('click', () => {
        document.querySelectorAll('button[data-rad]').forEach(b => b.classList.remove('active'));
        btn.classList.add('active');
        currentRadius = Number(btn.dataset.rad);
        const src = map.getSource('anchor-rings');
        if (src) src.setData(buildAnchorRings(currentRadius));
        const vis = showAnchors && currentRadius > 0 ? 'visible' : 'none';
        for (const lid of ['anchor-rings-fill', 'anchor-rings-line']) {
          if (map.getLayer(lid)) map.setLayoutProperty(lid, 'visibility', vis);
        }
      });
    });

    // Test pin mode
    const btnTest = document.getElementById('btn-test-pin');
    const btnClear = document.getElementById('btn-clear-pin');
    btnTest.addEventListener('click', () => {
      testPinMode = !testPinMode;
      btnTest.classList.toggle('active', testPinMode);
      map.getCanvas().style.cursor = testPinMode ? 'crosshair' : '';
    });
    btnClear.addEventListener('click', () => {
      testPinCoord = null;
      const src = map.getSource('test-pin');
      if (src) src.setData(buildTestPinGeoJSON());
      btnClear.style.display = 'none';
      document.getElementById('test-readout').style.display = 'none';
    });
  </script>
</body>
</html>
"""


def main() -> int:
    OUT_DIR.mkdir(parents=True, exist_ok=True)
    # Copy local MapLibre GL v6 ESM assets from land-ownership-viewer (read-only source)
    for fname in ("maplibre-gl.mjs", "maplibre-gl-shared.mjs", "maplibre-gl-worker.mjs", "maplibre-gl.css"):
        src = MAPLIBRE_DIST / fname
        if src.exists():
            shutil.copy2(src, OUT_DIR / fname)

    munis, muni_labels = build_municipalities()
    layers = build_datasets()
    payload = {
        "bbox": BBOX,
        "anchors": ANCHORS,
        "municipalities": munis,
        "municipality_labels": muni_labels,
        "layers": layers,
    }
    (OUT_DIR / "map-data.json").write_text(json.dumps(payload, separators=(",", ":")), encoding="utf-8")
    (OUT_DIR / "index.html").write_text(HTML_TEMPLATE, encoding="utf-8")

    print(f"Built interactive Downriver coverage map in {OUT_DIR}")
    print(f"  Municipalities: {len(munis['features'])}")
    for k, meta in layers.items():
        in_b = sum(1 for f in meta["features"] if f["properties"]["in_bbox"])
        print(f"  Layer {k:10s}: {in_b:4d} in_bbox / {len(meta['features']):4d} total  ({meta['label']})")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
