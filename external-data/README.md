# External Data for Restaurant Menu Search

This directory contains external source data and derived external-data outputs for the restaurant-menu-search project.

Shared convention: `~/Projects/PROJECT_DATA_CONVENTIONS.md`.

## Layout

- `raw-untracked/` — raw external downloads. Git-ignored.
- `derived/` — small curated/reproducible outputs that may be tracked.
- `derived-untracked/` — large derived outputs or intermediates. Git-ignored.
- `scripts/` — scripts used to generate derived files.

The `artifacts/` paths in these notes point to local run evidence. Saved website
captures and the full reproducible Overture extracts are also kept locally.
Checks that use captured data need the corresponding local fixtures.

## Proxy configuration

The scraper and fleet defaults load Webshare endpoints from the shared
`~/Projects/proxy-pool.local.json` file. The project keeps its browser profile
assignments in `raw-untracked/proxy-profile-map.local.json`. The previous
project-local pool path links to the shared file for older invocations.

## Current source data

### Downriver Foursquare food-business catalog

`derived/downriver-foursquare-food-businesses.jsonl` contains reviewed,
operating locations discovered through Foursquare that are absent from the
project's Google Maps, OSM, and Overture inventories. The November 25, 2026
review found existing Overture records for all four initial candidates.
The follow-up batch added Shatila Bakery and Mama Lade Bakery after review.
The original findings and match IDs are in the
[cross-check report](../artifacts/provider-discovery-foursquare-100-20261125/catalog-cross-check.md).
The source queue was the revised, deduplicated Foursquare CSV from
`~/Projects/land-ownership-viewer`, frozen for the batch at
`artifacts/provider-discovery-foursquare-100-20261125/revised/source.csv`
relative to the project root.

Each line describes the current business at a reviewed address and retains
the original `foursquare.fsq_place_id`, listing name, and relationship to the
current business. A `previous_listing_at_address` relationship means that the
Foursquare ID identifies the prior listing. Before adding a location, verify
that it operates and check for the same business at that address in all three
inventories. Same-name businesses at other addresses are separate locations.

### Downriver Google Maps food businesses

`derived-untracked/downriver-google-maps-food-businesses.jsonl` consolidates the
completed neighborhood and keyword sweeps within the saved Downriver bounds.
It uses one record per Maps listing ID and links each record to its saved
capture receipts. Primary and secondary Maps food and drink categories,
explicit boba and bubble tea names, food pin evidence, and individually
reviewed listing IDs qualify listings. Retail and mixed-use locations can
qualify through their food categories. Fish and seafood markets and coffee
stores also qualify. Coffee stores receive a Cafe category with its inference
recorded in `inferred_categories`, alongside the original Google categories.
The inventory excludes standalone
catering listings, airport terminals, and Canadian addresses.

Rebuild from the saved receipts with
`python3 external-data/scripts/build_google_maps_food_businesses.py`.

### Overture Places — same OSM export boundary

Retrieved 2026-11-13 from Overture release `2026-10-21.0`, the latest release
returned by its STAC catalog at retrieval. Exact bounds from `downriver.xml`:
west -83.4453, south 42.0529, east -83.1088, north 42.3332 (WGS84).

- `raw-untracked/overture/2026-10-21.0/downriver-places.parquet`: 26,769 place
  points in that box, with native Overture properties and source attribution.
- `derived/downriver-overture-restaurants.jsonl` and `.csv`: 1,777 records whose
  primary taxonomy hierarchy contains `restaurant` or `fast_food_restaurant`.
  Status: 1,465 open, 88 permanently closed, 224 unspecified.
- `derived/downriver-overture-food-places.jsonl` and `.csv`: 2,970 broader food
  places, including cafes, bakeries, bars, desserts and other food/drink venues.
  Includes all 2,967 `food_and_drink` records plus 3 seafood-market food stores.
  Status: 2,387 open, 132 permanently closed, 451 unspecified.
- `derived/downriver-overture-extraction.json`: profile definitions, category
  and status counts, hashes, release and boundary provenance.

JSONL files contain one GeoJSON Feature per line, preserving all native
properties, GERS IDs, aliases, source IDs/licenses and confidence values. No
confidence, closure, brand or name filter was applied. Alternate categories are
retained but do not expand selection. This is a separate source extract, not
merged into OSM or the discovery register and not deduplicated against OSM.
The narrower taxonomy view does not include cafes/bakeries/diners/sandwich shops
unless their primary hierarchy also qualifies; use the broad file for those.
Counts are source records, not verified distinct operating establishments.

The original XML boundary is used, rather than the extent of manually added
OSM-directory entries or complete way geometries that may extend beyond it.
The underlying OSM export was saved in June 2026; this Overture release is newer.
Audit, boundary GeoJSON, pinned dependencies and validation:
`artifacts/overture-downriver-20261113/README.md` at the project root.

### `raw-untracked/downriver.xml`

OpenStreetMap XML export for the Downriver-ish area, downloaded from OpenStreetMap/Overpass.

- Size: about 511 MiB
- Local-only by default because it is raw external data and large
- OSM data is made available under ODbL; preserve attribution if outputs are published

## Derived files intended to keep

Generated from `raw-untracked/downriver.xml`:

- `derived/downriver-restaurants.jsonl`
  - Canonical active food-place directory used by provider discovery and
    cuisine/diet tabulation. Updated 2026-11-12 from the fresh expanded extraction.
  - 1,324 entries: all 990 existing records preserved, plus 334 additions;
    includes 96 cafes and 35 bakery shops. Fixins Soul Kitchen and existing
    manual corrections are preserved.
  - Two raw candidates are quarantined for review: Mattress Outlet (conflicting
    non-food/cuisine tags) and Beyond Juicery + Eatery (disused-tag conflict).
    Counts describe directory candidates, not verified operating businesses.
  - Provenance: `derived/downriver-restaurants.provenance.json`.

- `derived/downriver-mexican-restaurants-reviewed.jsonl`
  - Deterministic extraction plus LLM-reviewed missing-cuisine additions.

## Local-only intermediate files

These are useful audit/regeneration artifacts, but they are intermediate working files and live in `derived-untracked/` by default:

- `derived-untracked/downriver-restaurants.jsonl` — **OUTDATED**, 1,265-entry
  intermediate. Do not use as the current directory. Its `.status.json` points
  to the canonical file. Both it and the superseded 990-entry active file are
  archived with outdated status under `derived-untracked/outdated-20261112/`.

- `derived-untracked/downriver-mexican-restaurants.jsonl`
  - Deterministic Mexican/Mexican-adjacent restaurant extraction from `downriver-restaurants.jsonl`.

- `derived-untracked/downriver-restaurants-missing-cuisine.jsonl`
  - Restaurant records where no `cuisine` tag is set.

- `derived-untracked/downriver-restaurants-missing-cuisine-names.txt`
  - Tab-separated review list of missing-cuisine restaurant names/URLs.

- `derived-untracked/downriver-missing-cuisine-llm-mexican-candidates.jsonl`
  - LLM-reviewed Mexican-looking candidates among missing-cuisine records.

- `derived-untracked/downriver-missing-cuisine-llm-mexican-missed-by-deterministic.jsonl`
  - Subset of LLM candidates missed by the deterministic extractor.

## Regeneration

The OSM extractor includes cafes, bars, ice cream and selected food shops
(including bakeries). Its default output is now the staging file
`derived-untracked/downriver-restaurants.extracted.jsonl`, so it cannot silently
overwrite the canonical directory or the outdated intermediate. Review new
candidates and merge by OSM type/id, preserving existing manual corrections and
manual-only entries, before promoting changes to `derived/downriver-restaurants.jsonl`.
Discovery and cuisine/diet tabulation both read that canonical path.

The 2026-11-12 audit regenerated 1,325 raw candidates; promotion quarantined two
and preserved the manual-only Fixins entry, yielding the active 1,324. Full
comparison, raw output, quarantine and promotion receipts:
`artifacts/downriver-directory-audit-20261112/` at the project root.

From this project directory:

```
python3 external-data/scripts/extract_osm_restaurants.py
python3 external-data/scripts/extract_mexican_restaurants.py
```

The LLM-reviewed files were created by reviewing `downriver-restaurants-missing-cuisine-names.txt`; if regenerated, document any manual/LLM review decisions here.

## Tracking and backup notes

- `raw-untracked/` is ignored by git.
- `derived-untracked/` is ignored by git.
- Current files under `derived/` are the likely reusable end products: the normalized restaurant extract and the reviewed Mexican subset.
- Intermediate/audit files live under `derived-untracked/` even if small, to keep the tracked folder focused.
- The local pre-commit data-size hook rejects staged files under `external-data/derived/` above 10 MiB, so large derived outputs should move to `derived-untracked/` or use Git LFS/DVC if they must be versioned.

## Menu capture development

The shared entry point is `scripts/orchestrate_menu_harvests.py`. Cash App,
AppFront, EatStreet and HungerRush are opt-in providers, selected with
`--providers`; the default provider cohort is unchanged. Dry-run remains the
default. Live browser jobs require official headed Camoufox REST, a configured
datacenter route and verified browser egress before target navigation.

Their canonical tasks are `menu-scraping/<provider>-build-plan-20261117.md`.
Verified step logs and immutable evidence live under the project-root
`artifacts/provider-buildouts-20261117/<provider>/`. The shared recorder verifies
sequential steps, task-file hashes, evidence hashes and the complete verbatim
next-step instructions. A blocked check remains pending in its log.

Provider capabilities and usage are documented separately:

- [Cash App worker](menu-scraping/cashapp-worker-20261117.md)
- [AppFront scraper and coverage](menu-scraping/appfront-scraper.md)
- [EatStreet implementation and accepted-time limitation](menu-scraping/eatstreet-implementation.md)
- [HungerRush implementation and modifier-price limitation](menu-scraping/hungerrush-implementation.md)

Useful saved progress is distinct from completed served-menu coverage. Closed
previews, unsupported modifier prices and requested-time tests must retain their
limits. Identical source bodies are content addressed; every genuinely new read
keeps its own acquisition window, while receipt reuse preserves original age.
