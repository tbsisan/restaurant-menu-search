---
name: doordash-menu-scraper
description: Capture and parse DoorDash restaurant menus into structured raw artifacts, including full modifier/option data (sizes, toppings, required-vs-optional groups, per-size pricing). Use when scraping DoorDash, DoorDash-backed order.online/custom.order.online pages, or recovering better menu data from saved DoorDash HTML; covers the graphql/itemPage route for options and the older JSON-LD route as fallback.
---

# DoorDash Menu Scraper

Full captures and full-menu traversal require a configured, browser-verified
proxy. Direct/home access is only for brief bounded discovery or manual spot
checks; a detail-item limit does not exempt full traversal. The shared policy
is `external-data/scripts/scrape_network_policy.py`, enforced at dispatch,
worker and standalone entry points. Legacy entry points without a verified
proxy adapter refuse full runs. See the route policy in
`external-data/menu-scraping/shared-harvest-dispatch.md`.


## Overview

There are two routes. **Prefer the itemPage GraphQL route.** The JSON-LD route
is the fallback, kept because it still works on saved HTML and on
`order.online`-style surfaces.

| | storepageFeed + itemPage GraphQL | JSON-LD |
|---|---|---|
| Modifier groups / options | yes, complete | **none at all** |
| Per-size topping pricing | yes, in one response | none |
| Category coverage | checked against the live menu | can drop whole categories |
| Needs a live browser | yes | no (works on saved HTML) |

JSON-LD carries only `name` / `description` / `offers.price`. It also silently
dropped four whole categories on a sampled restaurant. If the task needs options
or trustworthy categories, JSON-LD is not sufficient.

## Route A: itemPage GraphQL (preferred)

Endpoint, called same-origin from an already-open store page so cookies and
fingerprint come along:

```
POST https://www.doordash.com/graphql/itemPage?operation=itemPage
```

**Only `storeId` + `itemId` matter.** The real page also sends a base64
`cursorContext.itemCursor`, a `consumerId` and an `x-csrftoken` - all omissible,
and no sign-in is needed. `storeId` is the numeric id in the store URL;
`itemId` comes from the embedded `storepageFeed`. On Mosaic pages, use the
numeric part of `props.item-id` after checking the item action. The title's
`data-cc-component` links one rendered placement to the feed and can change
between loads. Older cards expose `data-item-id` directly.

Query captured verbatim at
`external-data/menu-scraping/doordash_spike/itempage-query.graphql`.

### Workflow

1. Launch official Camoufox using the `official-camoufox` skill and the project's
   route/profile policy. Keep the intended restaurant profile and location.
2. Open the store page with Playwright. Dismiss recognized app-install or
   closed-store modals through browser controls and verify disappearance.
   Recheck late-appearing modals even when cards are already mounted.
3. Both `items` and `harvest` default to the embedded store feed.
   `external-data/scripts/doordash_store_feed.js` reads the React Flight JSON.
   Check the store, selected menu and fulfillment mode. Compare Apollo's item
   lists with its category manifest, headings and mounted cards. On Mosaic,
   compare the ordered navigation, grid and shelf counts, and mounted cards.
   A verified inventory records `live_structured` and `structured_verified`.
4. Inspect `discovery.structured.error` on fallback. The legacy scroll pass
   discovers cards independently. Mosaic cards without trustworthy item IDs
   leave discovery incomplete. Never fill a gap with an older daypart.
5. Fetch the same-origin itemPage response for each selected item. The feed
   alone does not establish modifier choices or the minimum buyable price.

The existing `spike_doordash_network_capture.py` browser client uses the
Camoufox REST compatibility service at `~/Projects/camoufox-rest`, which owns
official Camoufox browsers. Start `camoufox-rest --headful` for a headed run
or `camoufox-rest` for headless; the client requires `/health` to report
`backend: "official-camoufox"`. Do not start the deprecated Node service.

#### Camoufox REST CLI workflow

The existing scraper and its orchestrator use the compatibility service:

```bash
python external-data/scripts/spike_doordash_network_capture.py \
  --user dd-<store>-spike open "https://www.doordash.com/store/<storeId>/"
python external-data/scripts/spike_doordash_network_capture.py \
  --user dd-<store>-spike items
python external-data/scripts/spike_doordash_network_capture.py \
  --user dd-<store>-spike harvest <storeId> path/to/<store>-itempage-harvest.json
python external-data/scripts/parse_doordash_itempage.py \
  path/to/<store>-itempage-harvest.json path/to/<store>-itempage-parsed.json
python external-data/scripts/spike_doordash_network_capture.py \
  --user dd-<store>-spike close
```

`harvest` takes roughly 15-20 min for a ~116-item store under default pacing.
Run it in the background rather than in a foreground call that will time out.

### Response shape

`data.itemPage.optionLists[]` - `name`, `subtitle`, `isOptional`,
`minNumOptions`, `maxNumOptions`, `numFreeOptions`, `selectionNode`
(`single_select` / `multi_select`), and `options[]` with `name`, `unitAmount`
(**integer cents**), `nestedExtrasList`.

**Size-dependent pricing arrives inline.** Each option in a `Sizes` group carries
its own `nestedExtrasList` holding the modifier groups priced for that size - the
entire size x topping matrix in one response, no clicking. This is the case that
forces a click-per-size on Rezku. Observed nesting is 2 levels deep; write
recursive consumers anyway.

## Route B: JSON-LD (fallback)

Extract every `script[type="application/ld+json"]` from a rendered store page and
confirm `@type: "Menu"` with `hasMenuSection`. Use for saved HTML or when options
are not needed.

```bash
python .claude/skills/doordash-menu-scraper/scripts/extract_doordash_jsonld.py \
  --html path/to/rendered-doordash-page.html \
  --response path/to/output-doordash-jsonld-response.json \
  --parsed path/to/output-doordash-parsed.json \
  --text path/to/doordash-menu.txt
```

`parse_doordash_jsonld.py` needs a `--ratings` DOM extraction to work around the
"Most Ordered" duplicate rollup and the dropped categories. Structured discovery
keeps one record per item ID. Regular sections drive sampling. One-based
`shelf_positions` preserve "Picked for you" and "Most ordered" separately.
Items found only on a shelf remain in the inventory under `Uncategorized`.

## Known pitfalls

- **App-install sheet blocks the menu.** A narrow viewport (~720px) can trigger
  DoorDash's mobile layout with a "Browse <store> in app" sheet
  (`[data-testid="LAYER-MANAGER-SHEET"]`) over the page. Left up, the virtualized
  grid may not mount and item collection can return **zero items with no error**.
  Dismiss by clicking its "Keep using web" button -
  not by removing the node or pressing Escape, since DoorDash records the choice
  and stops re-showing it. The legacy `dismiss_interstitials()` implementation
  is reusable logic, but its browser client is still REST-based.
- **Closed-store modal.** Match the closed-store dialog and click its "Browse
  menu" control (also observed as "Explorar el menú"), then verify the dialog
  is gone. It can appear after the initial render. Zero IDs at the page top
  after dismissal is not an empty-menu result: scrolling mounted items in the
  Paradise retest. Keep scrolling-based discovery separate from modifier-fetch
  completeness; pending item captures alone do not prove dayparting.
- **The menu is a virtualized grid.** Mounted cards cover only part of the menu.
  The legacy fallback scrolls top-to-bottom and accumulates stable item IDs.
- **Daypart history is observational.** Every normal harvest rediscovers the
  live menu before detail selection. The shared `menu_observation_history.py`
  stores distinct inventories once and preserves timestamped observations,
  discovery windows, context and uncertainty. Partial/empty/warning-bearing
  observations cannot establish absence. A missing item is not automatically
  retired; current-menu completion does not establish all-daypart coverage.
  Schema-1 histories remain readable and upgrade on the next observation with
  an exact legacy archive. Use `read_discovery_history` / `inventory_for` rather
  than assuming inline `snapshots[].item_ids`. See
  `external-data/menu-scraping/menu-observation-history.md`.
- **In-page fetch/XHR hooks record nothing.** DoorDash's bundle captures its
  `fetch` reference before any post-load injection can patch it. To observe real
  traffic use browser-level Playwright tracing/network observation. The old
  `POST /tabs/{id}/trace/start` endpoint belonged to the deprecated service;
  it is not an official Camoufox endpoint.
- **Cross-sell groups are not modifiers.** Groups with `type == "item"`
  ("Recommended Beverages", "Add Drinks With DoubleDash") list *other menu items*
  as upsells. Keep them out of the options/search index. `type` is the reliable
  discriminator; `nextCursor` is not.
- **`dietaryTagsList` is always empty** (checked across 1,443 options on two
  restaurants). Dietary flags must be keyword-derived from option names.
- **Card price is often not buyable.** 98 of 116 items on one store had a
  required group, so the real floor is card price + cheapest required selection.
  `parse_doordash_itempage.py` computes `price_min`/`price_max` for this.
- A Cloudflare "Just a moment" page or a search results page is not a menu.
- If extraction finds `Restaurant`/`Organization`/`FAQPage`/`BreadcrumbList` but
  no `Menu`, the page is incomplete or the wrong URL.

## Detection posture

Requests are same-origin from a real browser session, which is the part that
usually matters. Residual risk is behavioral: harvesting produces itemPage calls
with none of the telemetry a real modal-open fires, and rate is the loudest
signal. Keep `--pacing human` (the default: log-normal gaps, periodic 45-130s
breaks, shuffled fetch order), one profile per restaurant, and spread very large
stores across sessions. Nothing was rate-limited or challenged in testing, but
absence of a block is not evidence of not being logged.

## Reference

Full spike findings, validation numbers and schema rationale:
`external-data/menu-scraping/doordash-menu-scraping-notes.md`.
Older JSON-LD workflow detail: `references/doordash-jsonld-workflow.md`.
