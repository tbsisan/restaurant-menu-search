#!/usr/bin/env python3
"""Proxied Uber Eats /pickup/<city>-<state> city-page discovery.

Visits Uber Eats city pickup pages through a configured datacenter proxy (fail-closed
egress verification off home IP, anti-bot/challenge stop without bypass, BrowsePacer
human-like pacing, and atomic checkpoint/resume via DiscoveryStorage).

Intercepts `ubereats.com/_p/api/getFeedV1` JSON directly (100 un-deduped nearby pickup
stores with exact lat/lon & UUIDs in a single request per city, zero scrolling).
"""
from __future__ import annotations

import argparse
import asyncio
import json
import re
import sys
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
from marketplace_discovery.models import PageInterruption, SurfaceTarget, utc_now_iso  # noqa: E402
from marketplace_discovery.pacing import BrowsePacer  # noqa: E402
from marketplace_discovery.storage import DiscoveryStorage  # noqa: E402
from marketplace_discovery.ubereats import (  # noqa: E402
    UberEatsBrowseAdapter,
    extract_ubereats_stores,
)

UBEREATS_BASE = "https://www.ubereats.com"

# Top 10 Downriver cities ranked by remaining confirmed Uber Eats misses in maps-cleaned.jsonl
DEFAULT_TOP10_CITIES: tuple[str, ...] = (
    "taylor-mi",
    "dearborn-mi",
    "allen-park-mi",
    "lincoln-park-mi",
    "romulus-mi",
    "westland-mi",
    "dearborn-heights-mi",
    "woodhaven-mi",
    "southgate-mi",
    "wyandotte-mi",
)


def detect_ubereats_pickup_interruption(
    adapter: UberEatsBrowseAdapter,
    *,
    url: str,
    title: str,
    h1: str,
    body_head: str,
    doc_status: int | None,
    feed_status: int | None,
) -> PageInterruption | None:
    """Detect Uber Eats anti-bot / 'One more step' / HTTP 403/429 gates cleanly."""
    base = adapter.detect_interruption(url, title, body_head, doc_status)
    if base is not None:
        return base
    if feed_status == 429:
        return PageInterruption(
            kind="rate_limited",
            detail="HTTP 429 on Uber Eats getFeedV1",
            url=url,
            status_code=429,
        )
    if "one more step" in (h1 or "").lower() or "one more step" in (body_head or "").lower():
        return PageInterruption(
            kind="challenge",
            detail=f"Uber Eats verification gate ('One more step', feed_status={feed_status})",
            url=url,
            status_code=feed_status or doc_status,
        )
    if feed_status == 403:
        return PageInterruption(
            kind="blocked",
            detail="HTTP 403 on Uber Eats getFeedV1",
            url=url,
            status_code=403,
        )
    return None


_FUSION_UNESCAPE_MAP: dict[str, str] = {
    "\\u0022": '"',
    "\\u003C": "<",
    "\\u003c": "<",
    "\\u003E": ">",
    "\\u003e": ">",
    "\\u0026": "&",
    "\\u002F": "/",
    "\\u002f": "/",
    "\\u005C": "\\",
    "\\u005c": "\\",
    "\\u0027": "'",
    "%5C": "\\",
    "%5c": "\\",
    "%25": "%",
}
_FUSION_UNESCAPE_RE = re.compile(r"\\u(?:0022|003[CcEe]|0026|002[Ff]|005[Cc]|0027)|%(?:5[Cc]|25)")


def extract_ubereats_redux_stores(raw_redux: str, *, surface_label: str) -> list[Any]:
    """Decode Uber Eats Fusion.js `#__REDUX_STATE__` SSR JSON and extract stores."""
    if not raw_redux or not raw_redux.strip():
        return []
    decoded = _FUSION_UNESCAPE_RE.sub(lambda m: _FUSION_UNESCAPE_MAP[m.group(0)], raw_redux.strip())
    try:
        parsed = json.loads(decoded)
    except Exception:
        return []

    by_id: dict[str, Any] = {}

    def walk(node: Any, *, is_delivery_cache: bool = False) -> None:
        if isinstance(node, dict):
            if isinstance(node.get("feedItems"), list) and node["feedItems"]:
                for st in extract_ubereats_stores({"data": node}, surface_label=surface_label):
                    if not is_delivery_cache:
                        st.pickup_available = True
                    prev = by_id.get(st.store_id)
                    if prev is None or (prev.is_restaurant and not st.is_restaurant):
                        by_id[st.store_id] = st
            for k, v in node.items():
                child_delivery = is_delivery_cache or (
                    isinstance(k, str) and "/DELIVERY/" in k.upper() and "/PICKUP/" not in k.upper()
                )
                walk(v, is_delivery_cache=child_delivery)
        elif isinstance(node, list):
            for v in node:
                walk(v, is_delivery_cache=is_delivery_cache)

    walk(parsed)
    return list(by_id.values())


async def run_ubereats_pickup_cities(args: argparse.Namespace) -> dict[str, Any]:
    from camoufox.async_api import AsyncCamoufox

    pw_proxy, proxy_meta = resolve_datacenter_proxy(
        args.route,
        pool_path=args.pool,
        secrets_path=args.secrets,
        allow_residential=args.allow_residential,
    )
    cities = [c.strip().lower() for c in args.cities if c.strip()]

    raw_dir = args.raw_root / "ubereats" / args.run_slug
    profile_dir = args.profile_dir.resolve() if args.profile_dir else (raw_dir / "camoufox-profile")
    storage = DiscoveryStorage(
        raw_dir=raw_dir,
        derived_dir=args.derived_dir,
        output_prefix=f"ubereats-{args.run_slug}",
        platform="ubereats",
        address=f"Uber Eats pickup city pages ({len(cities)} cities)",
        route_id=args.route,
        save_raw_responses=not args.no_raw_responses,
    )
    pacer = BrowsePacer(seed=args.seed, scale=args.pacing_scale)
    adapter = UberEatsBrowseAdapter()

    with storage.lock():
        storage.load_or_init(resume=args.resume)
        discovered = [
            SurfaceTarget(
                surface_id=f"pickup_city:{city}",
                kind="city_pickup",
                label=f"Uber Eats Pickup /pickup/{city}",
                url=f"{UBEREATS_BASE}/pickup/{city}",
            )
            for city in cities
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
            f"for ubereats pickup city pages ({len(cities)} cities) route={args.route} ...",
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
                    feed_batches: list[dict[str, Any]] = []
                    feed_status_seen: list[int] = []
                    pending_tasks: set[asyncio.Task] = set()

                    async def _on_resp(r: Any) -> None:
                        try:
                            u = r.url
                            if (
                                "ubereats.com/_p/api/getfeedv1" not in u.lower()
                                and "ubereats.com/_p/api/getfeedbyidv1" not in u.lower()
                            ):
                                return
                            st = r.status
                            feed_status_seen.append(st)
                            if st < 200 or st >= 300:
                                return
                            raw = await r.body()
                            parsed = json.loads(raw.decode("utf-8", errors="replace"))
                            if isinstance(parsed, dict):
                                feed_batches.append({"url": u, "raw": raw, "parsed": parsed})
                        except Exception:
                            pass

                    def on_response(r: Any) -> None:
                        t = asyncio.create_task(_on_resp(r))
                        pending_tasks.add(t)
                        t.add_done_callback(pending_tasks.discard)

                    city_page = await context.new_page()
                    city_page.on("response", on_response)
                    print(f"[{utc_now_iso()}] Opening [{processed + 1}]: {target.url}", flush=True)

                    try:
                        nav_resp = await city_page.goto(target.url, wait_until="domcontentloaded", timeout=50000)
                        doc_status = nav_resp.status if nav_resp else None

                        # Wait up to 22s for getFeedV1 (do not bail early on SSR #__REDUX_STATE__,
                        # because /pickup/<city> pages often embed a /DELIVERY/ SSR cache and still
                        # issue a client-side getFeedV1 ~5-8s later with the 100 true pickup stores).
                        for _ in range(22):
                            if pending_tasks:
                                await asyncio.wait(list(pending_tasks), timeout=2.0)
                            if feed_batches or any(s in (403, 429) for s in feed_status_seen):
                                await asyncio.sleep(1.5)
                                if pending_tasks:
                                    await asyncio.wait(list(pending_tasks), timeout=2.0)
                                break
                            await asyncio.sleep(1.0)

                        title = await city_page.title()
                        dom_info = await city_page.evaluate(
                            "() => ({h1: document.querySelector('h1')?.innerText || '', "
                            "domStoreCount: document.querySelectorAll('a[href*=\"/store/\"]').length, "
                            "bodyHead: (document.body?.innerText || '').slice(0, 1200)})"
                        )
                        worst_feed_status = (
                            429
                            if 429 in feed_status_seen
                            else (403 if 403 in feed_status_seen else (feed_status_seen[-1] if feed_status_seen else None))
                        )
                        intr = detect_ubereats_pickup_interruption(
                            adapter,
                            url=city_page.url,
                            title=title,
                            h1=dom_info["h1"],
                            body_head=dom_info["bodyHead"],
                            doc_status=doc_status,
                            feed_status=worst_feed_status,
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

                        if doc_status == 404 or "page not found" in title.lower():
                            target.status = "skipped"
                            target.skip_reason = f"http_{doc_status}_not_found"
                            print(f"[{utc_now_iso()}]   [{target.surface_id}] skipped (HTTP {doc_status})", flush=True)
                            processed += 1
                            continue

                        seen_in_city: dict[str, Any] = {}
                        source_kind = "getFeedV1"
                        for batch in feed_batches:
                            stores = extract_ubereats_stores(batch["parsed"], surface_label=target.surface_id)
                            if stores and not args.no_raw_responses:
                                storage.save_raw_receipt(
                                    url=batch["url"],
                                    content_type="application/json",
                                    body_bytes=batch["raw"],
                                    surface_label=target.surface_id,
                                )
                            for st in stores:
                                st.pickup_available = True
                                prev = seen_in_city.get(st.store_id)
                                if prev is None or (prev.is_restaurant and not st.is_restaurant):
                                    seen_in_city[st.store_id] = st

                        # Fallback: some cities render all 100 pickup stores directly from SSR `#__REDUX_STATE__`
                        if not seen_in_city:
                            raw_redux = await city_page.evaluate(
                                "() => document.getElementById('__REDUX_STATE__')?.textContent || ''"
                            )
                            ssr_stores = extract_ubereats_redux_stores(raw_redux, surface_label=target.surface_id)
                            if ssr_stores:
                                source_kind = "ssr_redux"
                                for st in ssr_stores:
                                    seen_in_city[st.store_id] = st

                        unique_stores = list(seen_in_city.values())
                        if not unique_stores:
                            target.status = "failed"
                            target.error = (
                                f"no_getFeedV1_or_ssr_stores (batches={len(feed_batches)}, "
                                f"statuses={feed_status_seen}, dom_stores={dom_info['domStoreCount']})"
                            )
                            print(
                                f"[{utc_now_iso()}]   [{target.surface_id}] failed: {target.error} ({dom_info['h1'][:55]!r})",
                                flush=True,
                            )
                            processed += 1
                            continue

                        new_total, new_rest = storage.upsert_stores(unique_stores)
                        target.api_responses = len(feed_batches) if feed_batches else 1
                        target.total_cards_seen = len(unique_stores)
                        target.new_stores_added = new_total
                        target.status = "completed"
                        target.error = None
                        counts = storage.counts()
                        print(
                            f"[{utc_now_iso()}]   [{target.surface_id}] +{new_total} stores (+{new_rest} rest) "
                            f"from {len(unique_stores)} unique cards ({source_kind}) -> total={counts['restaurants']} ({dom_info['h1'][:55]!r})",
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
    p.add_argument("--cities", nargs="+", default=list(DEFAULT_TOP10_CITIES), help="City slugs like taylor-mi")
    p.add_argument("--run-slug", default="city-pickup-10")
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
    p.add_argument("--pacing-scale", type=float, default=0.25)
    p.add_argument("--seed", type=int, default=None)
    p.add_argument("--no-raw-responses", action="store_true")
    return p


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    result = asyncio.run(run_ubereats_pickup_cities(args))
    print("\n=== SUMMARY ===")
    print(json.dumps(result, indent=2))
    return 0 if result["status"] in ("completed", "partial_bounded") else 2


if __name__ == "__main__":
    raise SystemExit(main())
