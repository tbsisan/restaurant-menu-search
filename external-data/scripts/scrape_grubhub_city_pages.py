#!/usr/bin/env python3
"""Proxied Grubhub /delivery/<state>-<city>/dinner paginated city-page discovery.

Visits Grubhub's city SEO dinner pages (?pageNum=1..N) through a configured datacenter
proxy (fail-closed egress verification off home IP, anti-bot stop without bypass,
BrowsePacer human-like pacing, and atomic checkpoint/resume via DiscoveryStorage).

Intercepts `api-gtm.grubhub.com/restaurants/search/search_listing` JSON directly (using
Grubhub's `orderMethod=delivery_or_pickup` + `delivery_cities:<geofence_uuid>` query,
which surfaces additional chain branches and paused storefronts invisible to single-point
/search queries) with zero scrolling and zero button clicking.
"""
from __future__ import annotations

import argparse
import asyncio
import json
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
from marketplace_discovery.grubhub import (  # noqa: E402
    GrubhubBrowseAdapter,
    extract_grubhub_stores,
)
from marketplace_discovery.models import SurfaceTarget, utc_now_iso  # noqa: E402
from marketplace_discovery.pacing import BrowsePacer  # noqa: E402
from marketplace_discovery.storage import DiscoveryStorage  # noqa: E402

GRUBHUB_BASE = "https://www.grubhub.com"

# Top 10 Downriver cities ranked by remaining confirmed Grubhub misses in maps-cleaned.jsonl
DEFAULT_TOP10_CITIES: tuple[str, ...] = (
    "mi-dearborn",
    "mi-taylor",
    "mi-westland",
    "mi-romulus",
    "mi-woodhaven",
    "mi-allen-park",
    "mi-lincoln-park",
    "mi-dearborn-heights",
    "mi-southgate",
    "mi-wyandotte",
)


def should_stop_city_pagination(
    *,
    page_num: int,
    stats: dict[str, Any] | None,
    pager: dict[str, Any] | None,
    max_pages: int,
) -> bool:
    """Return True when a Grubhub /delivery/<city>/<category> listing has no more pages."""
    if page_num >= max_pages:
        return True
    if isinstance(stats, dict):
        ps = int(stats.get("page_size") or 0)
        rc = stats.get("result_count")
        tr = stats.get("total_results")
        if ps > 0 and rc is not None:
            rc_i = int(rc)
            if rc_i == 0 or rc_i < ps:
                return True
            if tr is not None and int(tr) <= page_num * ps:
                return True
    if isinstance(pager, dict):
        cur = pager.get("current_page")
        tot = pager.get("total_pages")
        if cur is not None and tot is not None and int(cur) >= int(tot):
            return True
    return False


async def run_grubhub_city_pages(args: argparse.Namespace) -> dict[str, Any]:
    from camoufox.async_api import AsyncCamoufox

    pw_proxy, proxy_meta = resolve_datacenter_proxy(
        args.route,
        pool_path=args.pool,
        secrets_path=args.secrets,
        allow_residential=args.allow_residential,
    )
    cities = [c.strip().lower() for c in args.cities if c.strip()]
    category = args.category.strip().lower().strip("/")

    raw_dir = args.raw_root / "grubhub" / args.run_slug
    profile_dir = args.profile_dir.resolve() if args.profile_dir else (raw_dir / "camoufox-profile")
    storage = DiscoveryStorage(
        raw_dir=raw_dir,
        derived_dir=args.derived_dir,
        output_prefix=f"grubhub-{args.run_slug}",
        platform="grubhub",
        address=f"Grubhub city pages ({len(cities)} cities, /{category})",
        route_id=args.route,
        save_raw_responses=not args.no_raw_responses,
    )
    pacer = BrowsePacer(seed=args.seed, scale=args.pacing_scale)
    adapter = GrubhubBrowseAdapter()

    with storage.lock():
        storage.load_or_init(resume=args.resume)
        discovered = [
            SurfaceTarget(
                surface_id=f"seo_city:{city}:{category}",
                kind="city_seo",
                label=f"Grubhub SEO /delivery/{city}/{category}",
                url=f"{GRUBHUB_BASE}/delivery/{city}/{category}",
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
            f"for grubhub city pages ({len(cities)} cities, /{category}) route={args.route} ...",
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

            # Attach search_listing response listener
            page_batches: list[dict[str, Any]] = []
            pending_tasks: set[asyncio.Task] = set()
            rate_limited: dict[str, Any] | None = None

            async def _on_resp(r: Any) -> None:
                nonlocal rate_limited
                try:
                    u = r.url
                    st = r.status
                    if st == 429 and "grubhub.com" in u.lower():
                        rate_limited = {"status": 429, "url": u}
                        return
                    if st < 200 or st >= 300:
                        return
                    if "api-gtm.grubhub.com/restaurants/search/search_listing" not in u.lower():
                        return
                    raw = await r.body()
                    parsed = json.loads(raw.decode("utf-8", errors="replace"))
                    if not isinstance(parsed, dict):
                        return
                    stats = parsed.get("stats") if isinstance(parsed.get("stats"), dict) else {}
                    if int(stats.get("page_size") or 0) <= 0:
                        return
                    page_batches.append(
                        {
                            "url": u,
                            "raw": raw,
                            "parsed": parsed,
                            "stats": stats,
                            "pager": parsed.get("pager") if isinstance(parsed.get("pager"), dict) else None,
                        }
                    )
                except Exception:
                    pass

            def on_response(r: Any) -> None:
                t = asyncio.create_task(_on_resp(r))
                pending_tasks.add(t)
                t.add_done_callback(pending_tasks.discard)

            page.on("response", on_response)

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
                    print(f"[{utc_now_iso()}] Opening city [{processed + 1}]: {target.url}", flush=True)
                    city_api_hits = 0
                    city_cards = 0
                    city_new = 0
                    city_pages = 0

                    try:
                        for page_num in range(1, args.max_pages + 1):
                            if page_num > 1:
                                p_ev = pacer.sample_scroll_pause()
                                pacer._record(p_ev)
                                if p_ev.seconds >= 15.0:
                                    print(
                                        f"[{utc_now_iso()}]   [pacing] {p_ev.regime}: pausing {p_ev.seconds:.1f}s before page {page_num} ...",
                                        flush=True,
                                    )
                                if p_ev.seconds > 0:
                                    await asyncio.sleep(p_ev.seconds)

                            page_batches.clear()
                            nav_url = target.url if page_num == 1 else f"{target.url}?pageNum={page_num}"
                            nav_resp = await page.goto(nav_url, wait_until="domcontentloaded", timeout=50000)
                            nav_status = nav_resp.status if nav_resp else None

                            # Wait up to 14s for search_listing response to arrive (SPA hydrates asynchronously)
                            for _ in range(14):
                                if pending_tasks:
                                    await asyncio.wait(list(pending_tasks), timeout=2.0)
                                if page_batches or rate_limited:
                                    await asyncio.sleep(1.0)
                                    if pending_tasks:
                                        await asyncio.wait(list(pending_tasks), timeout=2.0)
                                    break
                                await asyncio.sleep(1.0)

                            title = await page.title()
                            body_head = await page.evaluate("() => (document.body?.innerText || '').slice(0, 1200)")
                            intr = adapter.detect_interruption(
                                page.url,
                                title,
                                body_head,
                                429 if rate_limited else nav_status,
                            )
                            if intr is not None:
                                shot = storage.raw_dir / "interruption.png"
                                try:
                                    await page.screenshot(path=str(shot))
                                except Exception:
                                    shot = None
                                storage.state["status"] = f"interrupted_{intr.kind}"
                                storage.state["interruption"] = {
                                    **intr.to_dict(),
                                    "surface": target.surface_id,
                                    "page_num": page_num,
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

                            if page_num == 1 and ("404" in title or "page not found" in title.lower()):
                                target.status = "skipped"
                                target.skip_reason = "http_404_not_found"
                                print(f"[{utc_now_iso()}]   [{target.surface_id}] skipped (404 page not found)", flush=True)
                                break

                            if not page_batches:
                                print(f"[{utc_now_iso()}]   [{target.surface_id}] page {page_num}: no search_listing response; stopping city", flush=True)
                                break

                            city_pages = page_num
                            last_stats = None
                            last_pager = None
                            for batch in page_batches:
                                last_stats = batch["stats"]
                                last_pager = batch["pager"]
                                stores = extract_grubhub_stores(batch["parsed"], surface_label=target.surface_id)
                                if stores:
                                    if not args.no_raw_responses:
                                        storage.save_raw_receipt(
                                            url=batch["url"],
                                            content_type="application/json",
                                            body_bytes=batch["raw"],
                                            surface_label=target.surface_id,
                                        )
                                    nt, nr = storage.upsert_stores(stores)
                                    city_api_hits += 1
                                    city_cards += len(stores)
                                    city_new += nt

                            counts = storage.counts()
                            print(
                                f"[{utc_now_iso()}]   [{target.surface_id}] page {page_num}: "
                                f"rc={last_stats.get('result_count') if last_stats else 0} "
                                f"tr={last_stats.get('total_results') if last_stats else '?'} "
                                f"pager={last_pager} -> total_rest={counts['restaurants']}",
                                flush=True,
                            )
                            storage.save_checkpoint(pacing_summary=pacer.summary())

                            if should_stop_city_pagination(
                                page_num=page_num,
                                stats=last_stats,
                                pager=last_pager,
                                max_pages=args.max_pages,
                            ):
                                break

                        if not interrupted and target.status != "skipped":
                            target.status = "completed"
                    except Exception as exc:
                        target.status = "failed"
                        target.error = f"{type(exc).__name__}: {exc}"
                        print(f"[{utc_now_iso()}]   [{target.surface_id}] error: {target.error}", flush=True)
                    finally:
                        target.scroll_steps = city_pages
                        target.api_responses = city_api_hits
                        target.total_cards_seen = city_cards
                        target.new_stores_added = city_new
                        target.finished_at = utc_now_iso()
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
    p.add_argument("--route", required=True, help="Datacenter proxy route ID (e.g. webshare-static-08)")
    p.add_argument("--cities", nargs="+", default=list(DEFAULT_TOP10_CITIES), help="Grubhub city slugs like mi-southgate")
    p.add_argument("--category", default="dinner", help="Category suffix (default: dinner)")
    p.add_argument("--max-pages", type=int, default=12, help="Max ?pageNum pages per city (default: 12)")
    p.add_argument("--run-slug", default="city-dinner-10")
    p.add_argument("--pool", type=Path, default=ROOT.parent / "proxy-pool.local.json")
    p.add_argument("--secrets", type=Path, default=ROOT / "external-data" / "raw-untracked" / "proxy-secrets.env")
    p.add_argument("--allow-residential", action="store_true")
    p.add_argument("--raw-root", type=Path, default=ROOT / "external-data" / "raw-untracked" / "marketplace-discovery")
    p.add_argument("--derived-dir", type=Path, default=ROOT / "external-data" / "derived-untracked" / "marketplace-discovery")
    p.add_argument("--profile-dir", type=Path, default=None)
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
    result = asyncio.run(run_grubhub_city_pages(args))
    print("\n=== SUMMARY ===")
    print(json.dumps(result, indent=2))
    return 0 if result["status"] in ("completed", "partial_bounded") else 2


if __name__ == "__main__":
    raise SystemExit(main())
