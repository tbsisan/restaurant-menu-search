#!/usr/bin/env python3
"""Proxied Uber Eats /brand-city/<city>-<state>/<brand> delivery-branch discovery.

Visits Uber Eats city-brand SEO pages through a configured datacenter proxy
(fail-closed egress verification off home IP, anti-bot/challenge stop without
bypass, BrowsePacer human-like pacing, and atomic checkpoint/resume via
DiscoveryStorage).

Decodes Uber Eats' Fusion.js-escaped SSR `#__REDUX_STATE__` (`seoFeed`) to extract
every nearby branch of a chain with:
  - exact latitude & longitude (`type="map"` -> `markers[]`),
  - full street address, city, state, ZIP & price tier (`type="linkBlock"` -> `links[]`),
  - exact 1:1 `storeUuid` decoded from the `/store/.../<b64id>` URL suffix so records
    deduplicate cleanly against `getFeedV1` anchor captures.
"""
from __future__ import annotations

import argparse
import asyncio
import base64
import json
import re
import sys
import uuid
from pathlib import Path
from typing import Any

SCRIPTS_DIR = Path(__file__).resolve().parent
ROOT = SCRIPTS_DIR.parents[1]
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

from marketplace_discovery.engine import (  # noqa: E402
    _build_browser_env,
    fetch_direct_ip,
    resolve_datacenter_proxy,
)
from marketplace_discovery.models import DiscoveredStore, SurfaceTarget, utc_now_iso  # noqa: E402
from marketplace_discovery.pacing import BrowsePacer  # noqa: E402
from marketplace_discovery.storage import DiscoveryStorage  # noqa: E402
from marketplace_discovery.ubereats import UberEatsBrowseAdapter  # noqa: E402
from scrape_ubereats_pickup_cities import (  # noqa: E402
    _FUSION_UNESCAPE_MAP,
    _FUSION_UNESCAPE_RE,
    detect_ubereats_pickup_interruption,
)

UBEREATS_BASE = "https://www.ubereats.com"

# Compact 5-city x 3-brand test set targeting the top delivery-heavy chain misses across Downriver
DEFAULT_BRAND_CITIES: tuple[str, ...] = (
    "southgate-mi",
    "dearborn-mi",
    "taylor-mi",
    "westland-mi",
    "woodhaven-mi",
)
DEFAULT_BRANDS: tuple[str, ...] = (
    "mcdonalds",
    "subway",
    "little-caesars",
)

_STATE_ZIP_RE = re.compile(r"^([A-Za-z]{2})\s+(\d{5}(?:-\d{4})?)$")


def decode_ubereats_store_uuid(href: str) -> str | None:
    """Decode Uber Eats' base64url `/store/<slug>/<b64id>` suffix into canonical UUID."""
    clean = (href or "").split("?", 1)[0].split("#", 1)[0].rstrip("/")
    if "/store/" not in clean:
        return None
    tail = clean.rsplit("/", 1)[-1].strip()
    if not tail:
        return None
    try:
        pad = "=" * ((4 - len(tail) % 4) % 4)
        raw = base64.urlsafe_b64decode(tail + pad)
        if len(raw) == 16:
            return str(uuid.UUID(bytes=raw))
    except Exception:
        pass
    return tail


def parse_brand_city_address_label(label: str) -> dict[str, str | None]:
    """Parse Uber Eats `linkBlock` label like '$ • 4180 Fort St, Lincoln Park, MI 48146'."""
    out: dict[str, str | None] = {
        "price_range": None,
        "street_address": None,
        "city": None,
        "state": None,
        "postal_code": None,
    }
    text = (label or "").strip()
    if not text:
        return out
    if "•" in text:
        left, right = text.split("•", 1)
        left_s = left.strip()
        if left_s and set(left_s) == {"$"}:
            out["price_range"] = left_s
        addr_part = right.strip()
    else:
        addr_part = text

    if not addr_part:
        return out

    parts = [p.strip() for p in addr_part.split(",") if p.strip()]
    if not parts:
        return out

    m = _STATE_ZIP_RE.match(parts[-1])
    if m:
        out["state"] = m.group(1).upper()
        out["postal_code"] = m.group(2)
        if len(parts) >= 3:
            out["city"] = parts[-2]
            out["street_address"] = ", ".join(parts[:-2])
        elif len(parts) == 2:
            out["street_address"] = parts[0]
    else:
        out["street_address"] = addr_part
    return out


def _clean_store_href(href: str) -> str:
    path = (href or "").split("?", 1)[0].split("#", 1)[0].strip()
    if path.startswith("https://www.ubereats.com"):
        path = path[len("https://www.ubereats.com") :]
    elif path.startswith("http://www.ubereats.com"):
        path = path[len("http://www.ubereats.com") :]
    return path


def extract_ubereats_brand_city_stores(
    raw_redux: str,
    *,
    surface_label: str,
    brand_slug: str = "",
) -> list[DiscoveredStore]:
    """Decode Fusion.js `#__REDUX_STATE__` `seoFeed` map markers + address links into DiscoveredStores."""
    if not raw_redux or not raw_redux.strip():
        return []
    decoded = _FUSION_UNESCAPE_RE.sub(lambda m: _FUSION_UNESCAPE_MAP[m.group(0)], raw_redux.strip())
    try:
        parsed = json.loads(decoded)
    except Exception:
        return []
    if not isinstance(parsed, dict):
        return []

    seo_feed = parsed.get("seoFeed")
    if not isinstance(seo_feed, dict):
        return []

    markers_by_href: dict[str, dict[str, Any]] = {}
    links_by_href: dict[str, dict[str, Any]] = {}

    for entry in seo_feed.values():
        if not isinstance(entry, dict):
            continue
        data = entry.get("data")
        if not isinstance(data, dict):
            continue
        for el in data.get("elements") or []:
            if not isinstance(el, dict):
                continue
            markers = el.get("markers")
            if isinstance(markers, list):
                for m in markers:
                    if not isinstance(m, dict):
                        continue
                    href = _clean_store_href(str(m.get("href") or m.get("actionUrl") or m.get("url") or ""))
                    if "/store/" in href:
                        markers_by_href[href] = m
            links = el.get("links")
            if isinstance(links, list):
                for lnk in links:
                    if not isinstance(lnk, dict):
                        continue
                    href = _clean_store_href(str(lnk.get("href") or lnk.get("actionUrl") or lnk.get("url") or ""))
                    if "/store/" in href:
                        links_by_href[href] = lnk

    all_hrefs = list(dict.fromkeys([*markers_by_href.keys(), *links_by_href.keys()]))
    ts = utc_now_iso()
    by_id: dict[str, DiscoveredStore] = {}

    for href in all_hrefs:
        store_id = decode_ubereats_store_uuid(href)
        if not store_id:
            continue
        m = markers_by_href.get(href) or {}
        lnk = links_by_href.get(href) or {}
        name = str(m.get("label") or lnk.get("text") or m.get("title") or "").strip()
        if not name:
            continue

        lat_raw = m.get("latitude") if m.get("latitude") is not None else m.get("lat")
        lon_raw = m.get("longitude") if m.get("longitude") is not None else m.get("lng")
        try:
            lat = float(lat_raw) if lat_raw is not None else None
        except (TypeError, ValueError):
            lat = None
        try:
            lon = float(lon_raw) if lon_raw is not None else None
        except (TypeError, ValueError):
            lon = None

        addr_info = parse_brand_city_address_label(str(lnk.get("label") or ""))
        store_url = f"{UBEREATS_BASE}{href}" if href.startswith("/") else href
        branch_title = name if ("(" in name and ")" in name) else None

        by_id[store_id] = DiscoveredStore(
            platform="ubereats",
            store_id=store_id,
            name=name,
            store_url=store_url,
            latitude=lat,
            longitude=lon,
            street_address=addr_info["street_address"],
            city=addr_info["city"],
            state=addr_info["state"],
            postal_code=addr_info["postal_code"],
            price_range=addr_info["price_range"],
            delivery_available=True,
            is_restaurant=True,
            classification_reason="brand_city_ssr",
            is_retail_flag=False,
            business_vertical_id="RESTAURANT",
            primary_vertical_id="RESTAURANT",
            primary_vertical_ids=["RESTAURANT"],
            uri_prefix="store",
            discovered_via=[surface_label],
            first_seen_at=ts,
            last_seen_at=ts,
            raw_extra={
                "branch_title": branch_title,
                "brand_slug": brand_slug or None,
                "address_label": str(lnk.get("label") or "") or None,
            },
        )

    return list(by_id.values())


async def run_ubereats_brand_cities(args: argparse.Namespace) -> dict[str, Any]:
    from camoufox.async_api import AsyncCamoufox

    pw_proxy, proxy_meta = resolve_datacenter_proxy(
        args.route,
        pool_path=args.pool,
        secrets_path=args.secrets,
        allow_residential=args.allow_residential,
    )
    cities = [c.strip().lower() for c in args.cities if c.strip()]
    brands = [b.strip().lower() for b in args.brands if b.strip()]

    raw_dir = args.raw_root / "ubereats" / args.run_slug
    profile_dir = args.profile_dir.resolve() if args.profile_dir else (raw_dir / "camoufox-profile")
    storage = DiscoveryStorage(
        raw_dir=raw_dir,
        derived_dir=args.derived_dir,
        output_prefix=f"ubereats-{args.run_slug}",
        platform="ubereats",
        address=f"Uber Eats brand-city pages ({len(cities)} cities x {len(brands)} brands)",
        route_id=args.route,
        save_raw_responses=not args.no_raw_responses,
    )
    pacer = BrowsePacer(seed=args.seed, scale=args.pacing_scale)
    adapter = UberEatsBrowseAdapter()

    with storage.lock():
        storage.load_or_init(resume=args.resume)
        discovered = [
            SurfaceTarget(
                surface_id=f"brand_city:{city}:{brand}",
                kind="brand_city",
                label=f"Uber Eats /brand-city/{city}/{brand}",
                url=f"{UBEREATS_BASE}/brand-city/{city}/{brand}",
            )
            for city in cities
            for brand in brands
        ]
        surfaces = storage.merge_discovered_surfaces(discovered)
        storage.save_checkpoint(pacing_summary=pacer.summary())

        profile_dir.mkdir(parents=True, exist_ok=True)
        launch_kwargs: dict[str, Any] = dict(
            os="windows",
            headless=not args.headful,
            humanize=True,
            enable_cache=True,
            env=_build_browser_env(headful=args.headful),
            proxy=pw_proxy,
            geoip=True,
            locale=args.locale,
            persistent_context=True,
            user_data_dir=str(profile_dir),
        )
        if args.headful:
            launch_kwargs["window"] = (1280, 860)

        print(
            f"[{utc_now_iso()}] Launching official Camoufox ({'headful' if args.headful else 'headless'}) "
            f"for ubereats brand-city pages ({len(surfaces)} pages) route={args.route} ...",
            flush=True,
        )

        async with AsyncCamoufox(**launch_kwargs) as context:
            page = context.pages[0] if context.pages else await context.new_page()

            # 1. Fail-closed browser egress verification BEFORE target navigation
            direct_ip = await asyncio.to_thread(fetch_direct_ip)
            resp = await page.goto("https://icanhazip.com/", wait_until="domcontentloaded", timeout=35000)
            if resp is None or resp.status != 200:
                raise RuntimeError(f"Egress probe failed: status={resp.status if resp else None}")
            browser_ip = (await page.inner_text("body")).strip()
            if direct_ip is not None and browser_ip == direct_ip:
                raise RuntimeError("Browser egress IP matches direct/home IP; refusing target navigation.")
            storage.state["egress_check"] = {
                "verified": True,
                "browser_ip": browser_ip,
                "direct_ip_checked": direct_ip is not None,
                "differs_from_direct": (direct_ip is None) or (browser_ip != direct_ip),
                **proxy_meta,
                "verified_at": utc_now_iso(),
            }
            storage.state["status"] = "running"
            storage.save_checkpoint(pacing_summary=pacer.summary())
            print(
                f"[{utc_now_iso()}] Browser egress verified via {args.route} ({proxy_meta['proxy_kind']}): "
                f"exit IP={browser_ip} (differs_from_direct={storage.state['egress_check']['differs_from_direct']})",
                flush=True,
            )

            processed = 0
            interrupted = False
            try:
                for target in surfaces:
                    if target.status in ("completed", "skipped"):
                        continue
                    if args.max_surfaces is not None and processed >= args.max_surfaces:
                        break
                    if processed > 0:
                        t_ev = pacer.sample_transition_pause()
                        pacer._record(t_ev)
                        if t_ev.seconds >= 15.0:
                            print(
                                f"[{utc_now_iso()}] [transition] {t_ev.regime}: pausing {t_ev.seconds:.1f}s before {target.surface_id} ...",
                                flush=True,
                            )
                        if t_ev.seconds > 0:
                            await asyncio.sleep(t_ev.seconds)

                    target.started_at = utc_now_iso()
                    brand_slug = target.surface_id.rsplit(":", 1)[-1]
                    city_page = await context.new_page()
                    print(f"[{utc_now_iso()}] Opening [{processed + 1}]: {target.url}", flush=True)

                    try:
                        nav_resp = await city_page.goto(target.url, wait_until="domcontentloaded", timeout=45000)
                        doc_status = nav_resp.status if nav_resp else None
                        await asyncio.sleep(args.settle_seconds)

                        title = await city_page.title()
                        dom_info = await city_page.evaluate(
                            "() => ({h1: document.querySelector('h1')?.innerText || '', "
                            "domStoreCount: document.querySelectorAll('a[href*=\"/store/\"]').length, "
                            "bodyHead: (document.body?.innerText || '').slice(0, 1200), "
                            "redux: document.getElementById('__REDUX_STATE__')?.textContent || ''})"
                        )
                        intr = detect_ubereats_pickup_interruption(
                            adapter,
                            url=city_page.url,
                            title=title,
                            h1=dom_info["h1"],
                            body_head=dom_info["bodyHead"],
                            doc_status=doc_status,
                            feed_status=None,
                        )
                        if intr is not None:
                            shot = storage.raw_dir / "interruption.png"
                            try:
                                await city_page.screenshot(path=str(shot))
                            except Exception:
                                shot = None
                            storage.state["status"] = f"interrupted_{intr.kind}"
                            storage.state["interruption"] = {
                                **intr.to_dict(),
                                "surface": target.surface_id,
                                "screenshot": str(shot) if shot else None,
                            }
                            target.status = "interrupted"
                            target.error = f"{intr.kind}: {intr.detail}"
                            interrupted = True
                            print(
                                f"[{utc_now_iso()}] STOPPED cleanly on {intr.kind}: {intr.detail} (never bypassing challenges).",
                                flush=True,
                            )
                            break

                        if doc_status == 404 or "nothing to eat here" in title.lower() or "page not found" in title.lower():
                            target.status = "skipped"
                            target.skip_reason = f"http_{doc_status}_not_found"
                            print(f"[{utc_now_iso()}]   [{target.surface_id}] skipped (HTTP {doc_status})", flush=True)
                            processed += 1
                            continue

                        stores = extract_ubereats_brand_city_stores(
                            dom_info["redux"],
                            surface_label=target.surface_id,
                            brand_slug=brand_slug,
                        )
                        if not stores:
                            target.status = "failed"
                            target.error = (
                                f"no_brand_city_stores (redux_len={len(dom_info['redux'])}, "
                                f"dom_stores={dom_info['domStoreCount']})"
                            )
                            print(
                                f"[{utc_now_iso()}]   [{target.surface_id}] failed: {target.error} ({dom_info['h1'][:55]!r})",
                                flush=True,
                            )
                            processed += 1
                            continue

                        if not args.no_raw_responses:
                            # Save compact extracted SEO markers/links receipt rather than full 3MB Redux blob
                            receipt = {
                                "url": city_page.url,
                                "h1": dom_info["h1"],
                                "stores": [s.to_dict() for s in stores],
                            }
                            storage.save_raw_receipt(
                                url=city_page.url,
                                content_type="application/json",
                                body_bytes=json.dumps(receipt).encode("utf-8"),
                                surface_label=target.surface_id,
                            )

                        new_total, new_rest = storage.upsert_stores(stores)
                        target.api_responses = 1
                        target.total_cards_seen = len(stores)
                        target.new_stores_added = new_total
                        target.status = "completed"
                        target.error = None
                        counts = storage.counts()
                        print(
                            f"[{utc_now_iso()}]   [{target.surface_id}] +{new_total} stores (+{new_rest} rest) "
                            f"from {len(stores)} branches -> total={counts['restaurants']} ({dom_info['h1'][:55]!r})",
                            flush=True,
                        )
                    except Exception as exc:
                        target.status = "failed"
                        target.error = f"{type(exc).__name__}: {exc}"
                        print(f"[{utc_now_iso()}]   [{target.surface_id}] error: {target.error}", flush=True)
                    finally:
                        try:
                            await city_page.close()
                        except Exception:
                            pass
                        target.finished_at = utc_now_iso()
                        adapter.reconcile_stores(storage.state["stores"])
                        storage.update_surface(target)
                        storage.save_checkpoint(pacing_summary=pacer.summary())
                        storage.export_derived()

                    if interrupted:
                        break
                    processed += 1
            finally:
                if not interrupted:
                    remaining = [
                        s for s in storage.state["surfaces"] if s.get("status") in ("pending", "interrupted")
                    ]
                    storage.state["status"] = "completed" if not remaining else "partial_bounded"
                adapter.reconcile_stores(storage.state["stores"])
                storage.save_checkpoint(pacing_summary=pacer.summary())
                outputs = storage.export_derived()

        counts = storage.counts()
        print(
            f"[{utc_now_iso()}] Finished status={storage.state['status']} restaurants={counts['restaurants']} "
            f"(with_coords={counts['restaurants_with_coords']}) total={counts['total_stores']}",
            flush=True,
        )
        return {
            "status": storage.state["status"],
            "counts": counts,
            "outputs": outputs,
            "pacing": pacer.summary(),
            "interruption": storage.state.get("interruption"),
        }


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--route", required=True, help="Datacenter proxy route ID (e.g. webshare-static-05)")
    p.add_argument("--cities", nargs="+", default=list(DEFAULT_BRAND_CITIES), help="City slugs like southgate-mi")
    p.add_argument("--brands", nargs="+", default=list(DEFAULT_BRANDS), help="Brand slugs like mcdonalds")
    p.add_argument("--run-slug", default="brand-city-test-5x3")
    p.add_argument("--pool", type=Path, default=ROOT.parent / "proxy-pool.local.json")
    p.add_argument("--secrets", type=Path, default=ROOT / "external-data" / "raw-untracked" / "proxy-secrets.env")
    p.add_argument("--allow-residential", action="store_true")
    p.add_argument("--raw-root", type=Path, default=ROOT / "external-data" / "raw-untracked" / "marketplace-discovery")
    p.add_argument("--derived-dir", type=Path, default=ROOT / "external-data" / "derived-untracked" / "marketplace-discovery")
    p.add_argument("--profile-dir", type=Path, default=None, help="Optional existing cleared Camoufox profile directory")
    p.add_argument("--resume", action="store_true")
    p.add_argument("--locale", default="en-US")
    p.add_argument("--headful", action="store_true")
    p.add_argument("--max-surfaces", type=int, default=None)
    p.add_argument("--settle-seconds", type=float, default=2.5)
    p.add_argument("--pacing-scale", type=float, default=0.25)
    p.add_argument("--seed", type=int, default=None)
    p.add_argument("--no-raw-responses", action="store_true")
    return p


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    result = asyncio.run(run_ubereats_brand_cities(args))
    print("\n=== SUMMARY ===")
    print(json.dumps(result, indent=2))
    return 0 if result["status"] in ("completed", "partial_bounded") else 2


if __name__ == "__main__":
    raise SystemExit(main())
