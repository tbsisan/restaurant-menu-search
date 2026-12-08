#!/usr/bin/env python3
"""Proxied DoorDash /food-delivery/<city>-restaurants/{pickup,delivery}/ city-page discovery.

Visits DoorDash's server-rendered city directory pages through a configured datacenter proxy
(fail-closed egress verification off home IP, anti-bot/Cloudflare stop without bypass,
human-like pacing, and atomic checkpoint/resume via DiscoveryStorage).

Each city page embeds up to 50 structured JSON-LD `ItemList` Restaurant records (with store ID,
SEO store URL, popular menu items, and DOM card metadata such as rating/cuisines/city slug).
"""
from __future__ import annotations

import argparse
import asyncio
import json
import re
import sys
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

SCRIPTS_DIR = Path(__file__).resolve().parent
ROOT = SCRIPTS_DIR.parents[1]
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

from marketplace_discovery.doordash import DoorDashBrowseAdapter  # noqa: E402
from marketplace_discovery.engine import (  # noqa: E402
    _build_browser_env,
    fetch_direct_ip,
    resolve_datacenter_proxy,
)
from marketplace_discovery.models import DiscoveredStore, SurfaceTarget, utc_now_iso  # noqa: E402
from marketplace_discovery.pacing import BrowsePacer  # noqa: E402
from marketplace_discovery.storage import DiscoveryStorage  # noqa: E402

DOORDASH_BASE = "https://www.doordash.com"

# Default 21 Downriver-area municipalities with <50 confirmed DoorDash listings in maps-cleaned.jsonl
DEFAULT_UNDER50_CITIES: tuple[str, ...] = (
    "garden-city-mi",
    "wyandotte-mi",
    "romulus-mi",
    "wayne-mi",
    "trenton-mi",
    "brownstown-mi",
    "flat-rock-mi",
    "melvindale-mi",
    "riverview-mi",
    "inkster-mi",
    "ecorse-mi",
    "canton-mi",
    "river-rouge-mi",
    "rockwood-mi",
    "new-boston-mi",
    "gibraltar-mi",
    "carleton-mi",
    "belleville-mi",
    "van-buren-township-mi",
    "grosse-ile-mi",
    "south-rockwood-mi",
)


def extract_store_id_from_url(url: str) -> str | None:
    if not url:
        return None
    path = urlparse(url).path.rstrip("/")
    m = re.search(r"/store/(?:[^/]+-)?(\d+)$", path)
    if m:
        return m.group(1)
    m2 = re.search(r"/store/(\d+)(?:/|$)", path)
    return m2.group(1) if m2 else None


def _parse_rating_count_token(tok: str) -> int | None:
    t = (tok or "").strip().lower().replace(",", "").replace("+", "")
    if not t:
        return None
    try:
        if t.endswith("k"):
            return int(round(float(t[:-1]) * 1000))
        return int(round(float(t)))
    except ValueError:
        return None


def _parse_card_text(card_text: str) -> dict[str, Any]:
    """Extract rating, review count, cuisines, fee, distance, and ETA from DoorDash SEO card text."""
    lines = [ln.strip() for ln in (card_text or "").splitlines() if ln.strip()]
    rating: float | None = None
    rating_count: int | None = None
    cuisines: list[str] = []
    fee_str: str | None = None
    dist_miles: float | None = None
    eta_str: str | None = None

    for ln in lines[1:7]:
        if rating is None and re.fullmatch(r"\d\.\d", ln):
            rating = float(ln)
            continue
        m_rc = re.fullmatch(r"\(([\d.,]+k?\+?)\)", ln, re.I)
        if rating_count is None and m_rc:
            rating_count = _parse_rating_count_token(m_rc.group(1))
            continue
        if "•" in ln and not any(ch in ln for ch in ("$", " mi", " ft", " min")):
            parts = [p.strip() for p in ln.split("•") if p.strip()]
            for p in parts:
                if p.lower() not in ("pickup", "delivery", "takeout") and p not in cuisines:
                    cuisines.append(p)
            continue
        if "$" in ln and "delivery fee" in ln.lower() and fee_str is None:
            fee_str = ln.split("•")[0].strip()
        m_dist = re.search(r"(\d+(?:\.\d+)?)\s*mi\b", ln, re.I)
        if m_dist and dist_miles is None:
            dist_miles = float(m_dist.group(1))
        m_eta = re.search(r"(\d+(?:-\d+)?\s*min)\b", ln, re.I)
        if m_eta and eta_str is None:
            eta_str = m_eta.group(1)

    return {
        "rating": rating,
        "rating_count": rating_count,
        "cuisines": cuisines,
        "delivery_fee_str": fee_str,
        "distance_miles": dist_miles,
        "eta_str": eta_str,
    }


def parse_doordash_seo_city_page(
    ld_blocks: list[str],
    card_hints: list[dict[str, Any]],
    *,
    city_slug: str,
    mode: str,
    surface_label: str,
) -> list[DiscoveredStore]:
    """Parse DoorDash SEO city-page JSON-LD ItemList + DOM card hints into DiscoveredStore objects."""
    hints_by_id: dict[str, dict[str, Any]] = {}
    for h in card_hints or []:
        sid = extract_store_id_from_url(str(h.get("href") or ""))
        if sid and sid not in hints_by_id:
            hints_by_id[sid] = h

    seen: set[str] = set()
    stores: list[DiscoveredStore] = []
    ts = utc_now_iso()
    is_pickup = mode == "pickup"
    is_delivery = mode == "delivery"

    for raw in ld_blocks or []:
        try:
            obj = json.loads(raw)
        except Exception:
            continue
        if not isinstance(obj, dict) or obj.get("@type") != "ItemList":
            continue
        for entry in obj.get("itemListElement") or []:
            if not isinstance(entry, dict):
                continue
            item = entry.get("item") if isinstance(entry.get("item"), dict) else entry
            seo_url = str(item.get("url") or entry.get("@id") or "").strip()
            sid = extract_store_id_from_url(seo_url)
            name = str(item.get("name") or entry.get("name") or "").strip()
            if not sid or not name or sid in seen:
                continue
            seen.add(sid)

            # Optional structured address / geo / rating from JSON-LD if supplied
            addr = item.get("address") if isinstance(item.get("address"), dict) else {}
            geo = item.get("geo") if isinstance(item.get("geo"), dict) else {}
            agg = item.get("aggregateRating") if isinstance(item.get("aggregateRating"), dict) else {}

            street = str(addr.get("streetAddress") or "").strip() or None
            city = str(addr.get("addressLocality") or "").strip() or None
            state = str(addr.get("addressRegion") or "").strip() or None
            postal = str(addr.get("postalCode") or "").strip() or None
            lat = float(geo["latitude"]) if geo.get("latitude") is not None else None
            lng = float(geo["longitude"]) if geo.get("longitude") is not None else None

            rating = float(agg["ratingValue"]) if agg.get("ratingValue") is not None else None
            rating_count = (
                int(agg["ratingCount"])
                if agg.get("ratingCount") is not None
                else (int(agg["reviewCount"]) if agg.get("reviewCount") is not None else None)
            )
            serves = item.get("servesCuisine")
            cuisines: list[str] = []
            if isinstance(serves, list):
                cuisines = [str(c).strip() for c in serves if str(c).strip()]
            elif isinstance(serves, str) and serves.strip():
                cuisines = [c.strip() for c in serves.split(",") if c.strip()]

            # Extract popular featured menu items from JSON-LD hasMenu
            featured_items: list[dict[str, Any]] = []
            menu_obj = item.get("hasMenu")
            if isinstance(menu_obj, dict):
                for sec in menu_obj.get("hasMenuSection") or []:
                    if not isinstance(sec, dict):
                        continue
                    for mi in sec.get("hasMenuItem") or []:
                        if not isinstance(mi, dict) or not mi.get("name"):
                            continue
                        offers = mi.get("offers") if isinstance(mi.get("offers"), dict) else {}
                        price_val = offers.get("price")
                        price_str = f"${price_val}" if price_val is not None and not str(price_val).startswith("$") else (str(price_val) if price_val is not None else None)
                        featured_items.append(
                            {
                                "card_id": None,
                                "name": str(mi["name"]).strip(),
                                "price": price_str,
                            }
                        )
                        if len(featured_items) >= 10:
                            break
                    if len(featured_items) >= 10:
                        break

            # Merge DOM card metadata (rating, review count, cuisines, distance, ETA)
            hint = hints_by_id.get(sid)
            parsed_hint = _parse_card_text(str(hint.get("text") or "")) if hint else {}
            if rating is None:
                rating = parsed_hint.get("rating")
            if rating_count is None:
                rating_count = parsed_hint.get("rating_count")
            if not cuisines and parsed_hint.get("cuisines"):
                cuisines = list(parsed_hint["cuisines"])

            stores.append(
                DiscoveredStore(
                    platform="doordash",
                    store_id=sid,
                    name=name,
                    store_url=f"{DOORDASH_BASE}/store/{sid}/",
                    street_address=street,
                    city=city,
                    state=state,
                    postal_code=postal,
                    latitude=lat,
                    longitude=lng,
                    distance_miles=parsed_hint.get("distance_miles"),
                    description=", ".join(cuisines) if cuisines else None,
                    cuisines=cuisines,
                    rating=rating,
                    rating_count=rating_count,
                    delivery_available=True if is_delivery else None,
                    pickup_available=True if is_pickup else None,
                    delivery_fee_str=parsed_hint.get("delivery_fee_str"),
                    eta_str=parsed_hint.get("eta_str"),
                    image_url=str(item.get("image")).strip() if isinstance(item.get("image"), str) else None,
                    featured_items=featured_items,
                    is_restaurant=True,
                    classification_reason="doordash_seo_city_itemlist",
                    is_retail_flag=False,
                    uri_prefix="store",
                    discovered_via=[surface_label],
                    first_seen_at=ts,
                    last_seen_at=ts,
                    raw_extra={
                        "seo_store_url": seo_url,
                        "seo_city_slug": city_slug,
                        "seo_mode": mode,
                        "seo_rank": entry.get("position"),
                    },
                )
            )

    # Fallback: add any DOM /store/ cards not present in JSON-LD ItemList
    for sid, h in hints_by_id.items():
        if sid in seen:
            continue
        lines = [ln.strip() for ln in str(h.get("text") or "").splitlines() if ln.strip()]
        name = lines[0] if lines else ""
        if not name:
            continue
        seen.add(sid)
        parsed_hint = _parse_card_text(str(h.get("text") or ""))
        href = str(h.get("href") or "")
        seo_url = href if href.startswith("http") else f"{DOORDASH_BASE}{href}"
        stores.append(
            DiscoveredStore(
                platform="doordash",
                store_id=sid,
                name=name,
                store_url=f"{DOORDASH_BASE}/store/{sid}/",
                distance_miles=parsed_hint.get("distance_miles"),
                description=", ".join(parsed_hint.get("cuisines") or []) or None,
                cuisines=list(parsed_hint.get("cuisines") or []),
                rating=parsed_hint.get("rating"),
                rating_count=parsed_hint.get("rating_count"),
                delivery_available=True if is_delivery else None,
                pickup_available=True if is_pickup else None,
                delivery_fee_str=parsed_hint.get("delivery_fee_str"),
                eta_str=parsed_hint.get("eta_str"),
                is_restaurant=True,
                classification_reason="doordash_seo_city_dom",
                is_retail_flag=False,
                uri_prefix="store",
                discovered_via=[surface_label],
                first_seen_at=ts,
                last_seen_at=ts,
                raw_extra={
                    "seo_store_url": seo_url,
                    "seo_city_slug": city_slug,
                    "seo_mode": mode,
                },
            )
        )
    return stores


DOM_EXTRACT_JS = """() => {
  const ldBlocks = Array.from(document.querySelectorAll('script[type="application/ld+json"]'))
    .map(s => s.textContent || '');
  const seenHref = new Set();
  const cardHints = [];
  for (const a of document.querySelectorAll('a[href*="/store/"]')) {
    const href = a.getAttribute('href') || '';
    if (!href || seenHref.has(href)) continue;
    seenHref.add(href);
    cardHints.push({ href, text: (a.innerText || '').trim().slice(0, 600) });
  }
  const h1 = document.querySelector('h1')?.innerText || '';
  const bodyHead = (document.body?.innerText || '').slice(0, 1500);
  return { ldBlocks, cardHints, h1, bodyHead };
}"""


async def run_city_pages(args: argparse.Namespace) -> dict[str, Any]:
    from camoufox.async_api import AsyncCamoufox

    pw_proxy, proxy_meta = resolve_datacenter_proxy(
        args.route,
        pool_path=args.pool,
        secrets_path=args.secrets,
        allow_residential=args.allow_residential,
    )
    cities = [c.strip().lower() for c in args.cities if c.strip()]
    modes = [m.strip().lower() for m in args.modes if m.strip()]

    raw_dir = args.raw_root / "doordash" / args.run_slug
    profile_dir = args.profile_dir.resolve() if args.profile_dir else (raw_dir / "camoufox-profile")
    storage = DiscoveryStorage(
        raw_dir=raw_dir,
        derived_dir=args.derived_dir,
        output_prefix=f"doordash-{args.run_slug}",
        platform="doordash",
        address=f"Downriver city pages ({len(cities)} cities)",
        route_id=args.route,
        save_raw_responses=not args.no_raw_responses,
    )
    pacer = BrowsePacer(seed=args.seed, scale=args.pacing_scale)
    adapter = DoorDashBrowseAdapter()

    with storage.lock():
        storage.load_or_init(resume=args.resume)
        discovered: list[SurfaceTarget] = []
        for city in cities:
            for mode in modes:
                url = f"{DOORDASH_BASE}/food-delivery/{city}-restaurants/{mode}/"
                discovered.append(
                    SurfaceTarget(
                        surface_id=f"seo:{city}:{mode}",
                        kind="city_seo",
                        label=f"DoorDash SEO {city} ({mode})",
                        url=url,
                    )
                )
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
            f"for doordash city pages ({len(cities)} cities x {len(modes)} modes) route={args.route} ...",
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

                    _, city_slug, mode = target.surface_id.split(":", 2)
                    target.started_at = utc_now_iso()
                    print(f"[{utc_now_iso()}] Opening [{processed + 1}]: {target.url}", flush=True)

                    try:
                        nav_resp = await page.goto(target.url, wait_until="domcontentloaded", timeout=50000)
                        status_code = nav_resp.status if nav_resp else None
                        await pacer.sleep_seconds(max(2.0, pacer.sample_nav_settle()), context="nav_settle")

                        title = await page.title()
                        extracted = await page.evaluate(DOM_EXTRACT_JS)
                        intr = adapter.detect_interruption(page.url, title, extracted["bodyHead"], status_code)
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
                                "screenshot": str(shot) if shot else None,
                            }
                            target.status = "interrupted"
                            target.error = f"{intr.kind}: {intr.detail}"
                            storage.update_surface(target)
                            interrupted = True
                            print(
                                f"[{utc_now_iso()}] STOPPED cleanly on {intr.kind}: {intr.detail} (never bypassing challenges).",
                                flush=True,
                            )
                            break

                        # Handle 404 / missing city page cleanly (try stripping/adding -township if relevant)
                        if status_code == 404 or "page not found" in title.lower():
                            alt_slug = None
                            if city_slug.endswith("-township-mi"):
                                alt_slug = city_slug.replace("-township-mi", "-mi")
                            elif city_slug.endswith("-mi"):
                                alt_slug = city_slug[:-3] + "-township-mi"
                            recovered = False
                            if alt_slug:
                                alt_url = f"{DOORDASH_BASE}/food-delivery/{alt_slug}-restaurants/{mode}/"
                                await pacer.sleep_seconds(1.5, context="slug_retry")
                                nav_resp = await page.goto(alt_url, wait_until="domcontentloaded", timeout=50000)
                                status_code = nav_resp.status if nav_resp else None
                                await pacer.sleep_seconds(max(2.0, pacer.sample_nav_settle()), context="nav_settle")
                                title = await page.title()
                                extracted = await page.evaluate(DOM_EXTRACT_JS)
                                intr2 = adapter.detect_interruption(page.url, title, extracted["bodyHead"], status_code)
                                if intr2 is not None:
                                    storage.state["status"] = f"interrupted_{intr2.kind}"
                                    storage.state["interruption"] = {**intr2.to_dict(), "surface": target.surface_id}
                                    target.status = "interrupted"
                                    storage.update_surface(target)
                                    interrupted = True
                                    break
                                if status_code == 200 and "page not found" not in title.lower():
                                    city_slug = alt_slug
                                    target.url = alt_url
                                    recovered = True
                            if not recovered:
                                target.status = "skipped"
                                target.skip_reason = f"http_{status_code}_not_found"
                                target.finished_at = utc_now_iso()
                                storage.update_surface(target)
                                storage.save_checkpoint(pacing_summary=pacer.summary())
                                print(f"[{utc_now_iso()}]   [{target.surface_id}] skipped (HTTP {status_code})", flush=True)
                                processed += 1
                                continue

                        stores = parse_doordash_seo_city_page(
                            extracted["ldBlocks"],
                            extracted["cardHints"],
                            city_slug=city_slug,
                            mode=mode,
                            surface_label=target.surface_id,
                        )
                        if stores and not args.no_raw_responses:
                            receipt_payload = json.dumps(
                                {
                                    "url": page.url,
                                    "title": title,
                                    "h1": extracted["h1"],
                                    "ld_blocks_count": len(extracted["ldBlocks"]),
                                    "parsed_count": len(stores),
                                },
                                ensure_ascii=False,
                            ).encode("utf-8")
                            storage.save_raw_receipt(
                                url=page.url,
                                content_type="application/json",
                                body_bytes=receipt_payload,
                                surface_label=target.surface_id,
                            )

                        new_total, new_rest = storage.upsert_stores(stores)
                        target.api_responses = 1
                        target.total_cards_seen = len(stores)
                        target.new_stores_added = new_total
                        target.status = "completed"
                        target.finished_at = utc_now_iso()
                        counts = storage.counts()
                        print(
                            f"[{utc_now_iso()}]   [{target.surface_id}] +{new_total} stores from {len(stores)} cards "
                            f"-> total={counts['restaurants']} ({extracted['h1'][:60]!r})",
                            flush=True,
                        )
                    except Exception as exc:
                        target.status = "failed"
                        target.error = f"{type(exc).__name__}: {exc}"
                        target.finished_at = utc_now_iso()
                        print(f"[{utc_now_iso()}]   [{target.surface_id}] error: {target.error}", flush=True)
                    finally:
                        storage.update_surface(target)
                        storage.save_checkpoint(pacing_summary=pacer.summary())
                        storage.export_derived()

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
            f"[{utc_now_iso()}] Finished status={storage.state['status']} restaurants={counts['restaurants']} total={counts['total_stores']}",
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
    p.add_argument("--route", required=True, help="Datacenter proxy route ID (e.g. webshare-static-07)")
    p.add_argument("--cities", nargs="+", default=list(DEFAULT_UNDER50_CITIES), help="City slugs like wyandotte-mi")
    p.add_argument("--modes", nargs="+", default=["pickup", "delivery"], choices=["pickup", "delivery"])
    p.add_argument("--run-slug", default="city-pages-under50")
    p.add_argument("--pool", type=Path, default=ROOT.parent / "proxy-pool.local.json")
    p.add_argument("--secrets", type=Path, default=ROOT / "external-data" / "raw-untracked" / "proxy-secrets.env")
    p.add_argument("--allow-residential", action="store_true")
    p.add_argument("--raw-root", type=Path, default=ROOT / "external-data" / "raw-untracked" / "marketplace-discovery")
    p.add_argument("--derived-dir", type=Path, default=ROOT / "external-data" / "derived-untracked" / "marketplace-discovery")
    p.add_argument("--profile-dir", type=Path, default=None, help="Optional existing warmed Camoufox profile directory to reuse")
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
    result = asyncio.run(run_city_pages(args))
    print("\n=== SUMMARY ===")
    print(json.dumps(result, indent=2))
    return 0 if result["status"] in ("completed", "partial_bounded") else 2


if __name__ == "__main__":
    raise SystemExit(main())
