#!/usr/bin/env python3
"""CLI for multi-platform marketplace restaurant browse discovery.

Runs official Camoufox through a configured datacenter proxy with browser egress
verification, browser-level network interception (no DOM card scraping),
multi-regime human pacing, and atomic checkpoint/resume.

Recommended runtime:
    ~/.local/opt/camoufox-venv/bin/python \
      external-data/scripts/scrape_marketplace_discovery.py \
      --platform doordash \
      --address "Southgate, MI, USA" \
      --route webshare-static-05
"""
from __future__ import annotations

import argparse
import asyncio
import json
import re
import sys
from pathlib import Path

SCRIPTS_DIR = Path(__file__).resolve().parent
ROOT = SCRIPTS_DIR.parents[1]
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

from marketplace_discovery.beyondmenu import BeyondMenuBrowseAdapter  # noqa: E402
from marketplace_discovery.chownow import ChowNowBrowseAdapter  # noqa: E402
from marketplace_discovery.doordash import DoorDashBrowseAdapter  # noqa: E402
from marketplace_discovery.eatstreet import EatStreetBrowseAdapter  # noqa: E402
from marketplace_discovery.engine import (  # noqa: E402
    MarketplaceBrowseEngine,
    resolve_datacenter_proxy,
)
from marketplace_discovery.fivestar import (  # noqa: E402
    ActiveMenusBrowseAdapter,
    TakeoutStarBrowseAdapter,
)
from marketplace_discovery.gohalalfood import GoHalalFoodBrowseAdapter  # noqa: E402
from marketplace_discovery.grubhub import GrubhubBrowseAdapter  # noqa: E402
from marketplace_discovery.menufy import MenufyBrowseAdapter  # noqa: E402
from marketplace_discovery.pacing import BrowsePacer  # noqa: E402
from marketplace_discovery.slice import SliceBrowseAdapter  # noqa: E402
from marketplace_discovery.storage import DiscoveryStorage  # noqa: E402
from marketplace_discovery.toast import ToastBrowseAdapter  # noqa: E402
from marketplace_discovery.ubereats import UberEatsBrowseAdapter  # noqa: E402
from resolve_proxy_env import DEFAULT_POOL, DEFAULT_SECRETS  # noqa: E402


ADAPTERS = {
    "beyondmenu": BeyondMenuBrowseAdapter,
    "chownow": ChowNowBrowseAdapter,
    "doordash": DoorDashBrowseAdapter,
    "eatstreet": EatStreetBrowseAdapter,
    "fivestar": ActiveMenusBrowseAdapter,
    "gohalalfood": GoHalalFoodBrowseAdapter,
    "grubhub": GrubhubBrowseAdapter,
    "menufy": MenufyBrowseAdapter,
    "slice": SliceBrowseAdapter,
    "takeoutstar": TakeoutStarBrowseAdapter,
    "toast": ToastBrowseAdapter,
    "ubereats": UberEatsBrowseAdapter,
}


def slugify(text: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", text.lower()).strip("-") or "default"


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--platform", choices=sorted(ADAPTERS), default="doordash")
    p.add_argument("--address", required=True, help='Target browse address, e.g. "Southgate, MI, USA"')
    p.add_argument(
        "--route",
        required=True,
        help="Datacenter proxy route ID from ~/Projects/proxy-pool.local.json (e.g. webshare-static-05)",
    )
    p.add_argument("--pool", type=Path, default=DEFAULT_POOL)
    p.add_argument("--secrets", type=Path, default=DEFAULT_SECRETS)
    p.add_argument(
        "--allow-residential",
        action="store_true",
        help="Explicitly allow a residential route (disabled by default per home/proxy policy)",
    )
    p.add_argument("--run-slug", help="Optional run folder name (defaults to <address-slug>)")
    p.add_argument(
        "--raw-root",
        type=Path,
        default=ROOT / "external-data" / "raw-untracked" / "marketplace-discovery",
    )
    p.add_argument(
        "--derived-dir",
        type=Path,
        default=ROOT / "external-data" / "derived-untracked" / "marketplace-discovery",
    )
    p.add_argument("--resume", action="store_true", help="Resume from existing checkpoint in run folder")
    p.add_argument(
        "--profile-dir",
        type=Path,
        default=None,
        help="Optional existing warmed Camoufox profile directory (defaults to <raw_dir>/camoufox-profile)",
    )
    p.add_argument("--locale", default="en-US", help="Browser locale (default en-US so DoorDash stays in English)")
    p.add_argument("--headful", action="store_true", help="Run a visible headed browser (X11)")
    p.add_argument("--max-surfaces", type=int, default=None, help="Optional cap on surfaces processed this run")
    p.add_argument("--homepage-max-scrolls", type=int, default=160)
    p.add_argument("--surface-max-scrolls", type=int, default=90)
    p.add_argument("--stable-bottom-checks", type=int, default=3)
    p.add_argument("--pacing-scale", type=float, default=0.25, help="Multiplier on human pause durations (default 0.25)")
    p.add_argument("--seed", type=int, default=None, help="Optional RNG seed for pacing")
    p.add_argument("--no-raw-responses", action="store_true", help="Skip saving raw response body files")
    p.add_argument(
        "--no-enrich-addresses",
        action="store_true",
        help="Skip optional per-store address/coordinate enrichment (FiveStar/TakeoutStar Lightning API)",
    )
    p.add_argument(
        "--doordash-cuisines",
        action="append",
        nargs="+",
        default=None,
        help=(
            'One or more DoorDash cuisine selectors (evaluated in order, deduplicated; repeatable or comma/space-separated): '
            '"on-page" (default, live /home chips), "all" (live + all 35 observed chips), '
            '"top:N" (top N cuisines by observed card count), "bottom:N" (bottom N, rarest first), '
            'or explicit cuisine names. Example: --doordash-cuisines on-page top:10'
        ),
    )
    p.add_argument(
        "--doordash-cuisines-only",
        action="store_true",
        help="On DoorDash, skip homepage scrolling and See All carousels and visit only the selected cuisine surfaces",
    )
    p.add_argument(
        "--grubhub-include-homepage",
        action="store_true",
        help="On Grubhub, also scroll the /lets-eat homepage feed (skipped by default; 0/1,838 exclusive finds across 11 runs)",
    )
    p.add_argument(
        "--grubhub-no-supplementary",
        action="store_true",
        help="On Grubhub, skip the 24 curated supplementary cuisines and rely on live on-page facets",
    )
    p.add_argument(
        "--grubhub-no-pickup-cuisines",
        action="store_true",
        help="On Grubhub, keep search:pickup_all but skip the 12 individual pickup:<cuisine> passes",
    )
    p.add_argument(
        "--grubhub-max-cuisines",
        type=int,
        default=None,
        help="On Grubhub, cap delivery cuisines to the top N food cuisines by restaurant count",
    )
    return p


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    pw_proxy, proxy_meta = resolve_datacenter_proxy(
        args.route,
        pool_path=args.pool,
        secrets_path=args.secrets,
        allow_residential=args.allow_residential,
    )

    run_slug = args.run_slug or slugify(args.address)
    raw_dir = args.raw_root / args.platform / run_slug
    profile_dir = args.profile_dir.resolve() if args.profile_dir else (raw_dir / "camoufox-profile")
    output_prefix = f"{args.platform}-{run_slug}"

    if args.platform in ("fivestar", "takeoutstar"):
        adapter = ADAPTERS[args.platform](enrich_addresses=not args.no_enrich_addresses)
    elif args.platform == "doordash":
        dd_cuisines = (
            [tok for group in args.doordash_cuisines for tok in group]
            if args.doordash_cuisines
            else ["on-page"]
        )
        adapter = ADAPTERS[args.platform](
            cuisine_spec=dd_cuisines,
            cuisines_only=args.doordash_cuisines_only,
        )
    elif args.platform == "grubhub":
        adapter = ADAPTERS[args.platform](
            include_homepage=args.grubhub_include_homepage,
            include_supplementary_cuisines=not args.grubhub_no_supplementary,
            include_pickup_cuisines=not args.grubhub_no_pickup_cuisines,
            max_cuisines=args.grubhub_max_cuisines,
        )
    else:
        adapter = ADAPTERS[args.platform]()
    storage = DiscoveryStorage(
        raw_dir=raw_dir,
        derived_dir=args.derived_dir,
        output_prefix=output_prefix,
        platform=args.platform,
        address=args.address,
        route_id=args.route,
        save_raw_responses=not args.no_raw_responses,
    )
    pacer = BrowsePacer(seed=args.seed, scale=args.pacing_scale)
    engine = MarketplaceBrowseEngine(
        adapter=adapter,
        storage=storage,
        pacer=pacer,
        playwright_proxy=pw_proxy,
        proxy_meta=proxy_meta,
        profile_dir=profile_dir,
        locale=args.locale,
        headful=args.headful,
        max_surfaces=args.max_surfaces,
        homepage_max_scrolls=args.homepage_max_scrolls,
        surface_max_scrolls=args.surface_max_scrolls,
        stable_bottom_checks=args.stable_bottom_checks,
    )

    result = asyncio.run(engine.run(address=args.address, resume=args.resume))
    print("\n=== SUMMARY ===")
    print(json.dumps(result, indent=2))
    return 0 if result["status"] in ("completed", "partial_bounded") else 2


if __name__ == "__main__":
    raise SystemExit(main())
