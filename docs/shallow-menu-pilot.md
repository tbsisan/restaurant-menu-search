# Shallow pickup menus

Use this mode to find who lists a dish. Each visit looks for a pickup menu
and any metadata available in the same flow. It skips additional item detail
and modifier requests. A successful inventory covers the menu the provider
returned for that visit. Breakfast, special dates and other service windows
can have different menus.

See [Menu browser challenges](menu-challenge-monitoring.md) for the visit
log, the headed check after a timeout and how to resume a paused provider.

## Build and inspect a sample

Run from the repository root with the project environment. This example
creates a fresh roster and previews the queue. The planner refuses to replace
an existing roster.

```bash
p=external-data/raw-untracked/shallow-example
scripts=external-data/scripts
mkdir -p "$p"
.venv/bin/python "$scripts/plan_shallow_pilot.py" --output "$p/pickup.jsonl"
.venv/bin/python "$scripts/orchestrate_menu_harvests.py" \
    --shallow --shallow-manifest "$p/pickup.jsonl" --output-dir "$p" \
    --order-mode pickup --average-concurrency 3 --max-per-provider-concurrency 1 \
    --continuous --balance-providers --poll-seconds 2 --max-unproductive-attempts 1
```

The roster contains 50 different locations, one provider per location.
The quota for each provider gives less common adapters a chance to run.
Active branches with a Google listing, a usable direct link, coordinates
and a street address qualify. Flagged links, repeated names and addresses,
and the sealed holdout roster are excluded. Keep the holdout manifest in
place when sampling from the project registry.

Add `--run` to the supervisor command for a live run. Use the official
Camoufox REST service and configured datacenter profiles. Each browser must
verify its egress before navigating to a listing. A native provider workflow
can make multiple requests, repeat a read or follow a verified redirect.
No orders are submitted. The usual detail sampling flags are incompatible
with this mode.

## Check the results

```bash
.venv/bin/python "$scripts/report_shallow_pilot.py" \
    --manifest "$p/pickup.jsonl" --output-dir "$p/shallow" \
    --csv "$p/coverage.csv" --dishes "$p/dishes.csv"
```

The supervisor owns `$p/shallow/state.json`. Each branch has its own
`shallow/<provider>/<canonical_id>/` folder. Each attempt keeps its target,
worker log, native artifacts and receipt. Only a validated inventory becomes
`menu.json`. The report and resume logic verify the target and raw artifact
digest. Partial and failed visits do not count as menus. A verified subset
of a partial Toast visit can supply flagged search rows as described below.
A full detail run uses separate checkpoints and cannot resume from a shallow
inventory.

Use the original manifest to resume. With a one-attempt limit, exit code 2
can mean all remaining branches need review. For a targeted retry after a
fix, copy only those original JSONL rows to a smaller manifest, keep the
output directory and pass `--clear-blocked-work`. This releases only the
selected shallow jobs. To retest immediately, set
`--same-restaurant-cooldown-hours 0` for that invocation. Generate the
report against the original full manifest so all prior attempts are counted.

## Interpreting the exports

- In the coverage CSV, compare `name` and `street` from the manifest with
  `provider_name`, `provider_street` and `provider_address` from the menu.
  Missing provider fields stay blank. A street disagreement adds
  `provider_street_differs` for review. The scraper keeps the menu and
  leaves the registry unchanged. Grubhub's observed values come from
  `listed_name` and `listed_address` because its other fields repeat the inputs.
- DoorDash uses the verified store header and can fill gaps from a single
  Restaurant JSON-LD entry on the same page. Toast uses the ordering
  record for the selected branch GUID and URL slug. Both keep the source
  of each extracted field in the shallow menu's `restaurant` object.
  Older captures can lack these fields.
- A DoorDash popup saying the store “is not active” gives
  `status=ordering_unavailable` and `ordering_status=inactive_listing`.
  The attempt retains the notice and discovery evidence. A menu visible
  behind the popup cannot establish pickup availability. A normal closed
  store with a Browse menu button still follows the usual capture path.
- BeyondMenu recognizes both “Not accepting orders” and “Not accepting
  online orders” in visible store notices. If the menu validates and the
  notice stays visible, the dishes remain searchable as `catalog_only`.
- A `complete` row means pickup was verified at capture time. A `catalog_only`
  row means the menu passed inventory checks but pickup was unverified or
  online ordering was explicitly disabled. Include both in dish searches.
  Filter to `ordering_status = pickup_verified` for comparisons of pickup
  offers. A provider notice applies only to that store, service and time.
- An `incomplete` Toast row can have `partial_pickup_rows` and
  `section_shortfalls`. The dish export includes those priced rows with
  `toast_partial_catalog` in `review_flags`. The latest attempt must have
  stable pickup evidence, exact item and category matches for the returned
  inventory, and a separate section index that accounts for the entire gap.
  The report checks the raw hash and rebuilds the rows from the saved
  snapshot. Keep `partial.json` separate from complete inventory. For example,
  JP's Trolley Stop showed nine of twelve Party Food Packages. Its three
  featured cards repeated dishes already counted in other sections.
- Grubhub can open a separate category view from “View more items.” Its
  cards omit section labels. The shallow scraper matches that view to the
  original restaurant, category ID and heading, reads only missing item IDs
  listed as available, then returns to verify pickup before accepting them.
  The regular inventory checks still apply.
- DoorDash checks its structured pickup menu as soon as section headings
  appear. A verified menu can finish before the first item card appears
  (`feed_verified_before_cards`). An incomplete feed keeps the usual
  12-second card wait, then gets checked again before scrolling.
- If Uber Eats, Grubhub or the DoorDash fallback starts with a scrollable
  page and no cards, the first wheel movement is capped at half a screen.
  If the next read is still empty, the scraper waits once and checks again
  before moving. Look for `initial_nudge` in the scroll trace.
- The shared browser client retries a 504 opening the IP check once after
  three seconds on the same route. Supervised runs record `egress_retry`.
  The browser must still pass all route and location checks. This retry
  happens before opening a restaurant and never repeats a store visit.
- `menu_scroll_stalled` means the document stayed in the same position
  short of the bottom, with unchanged geometry and no new or updated items.
  Uber Eats, Grubhub and DoorDash's scrolling fallback can reload the same
  verified tab once. The scraper checks the restaurant and ordering context,
  drops cards from the stalled pass and uses the remaining scroll budget.
  A reload cannot resolve an access challenge. Static and structured menu
  reads have no scroll trigger. Inspect `scroll_reload` in traversal evidence
  for the first stall's geometry and the recovery outcome. Uber Eats records
  it under the affected menu when the store has several menus.
- Clover and BeyondMenu shallow workers request `--keep-unavailable-menu`.
  On the regular capture path, the worker checks a disabled menu in the same
  tab without selecting a service or adding an item. The native pickup
  receipt retains the unavailable result. A separate `*.unavailable.json`
  file holds the catalog evidence. Only a successfully validated catalog
  becomes a shallow `menu.json` with `scope=catalog_only`,
  `order_mode_verified=false` and the provider's notice. Missing controls
  alone never qualify. These jobs count as done when resuming the same
  shallow roster. Use a fresh output directory to check a later date.
- Clover prefers the modern storefront even for a disabled menu. If the
  browser service returns 502 or 504 while switching to that host and the
  usual retries are exhausted, the shallow worker can revisit the original
  storefront once. It requires a visible notice naming the business and
  explicitly disabling online orders on both visits. A plain “Closed” label
  is insufficient. The worker verifies the merchant and compares the
  structured menu with the rendered item IDs, names and prices. It stores
  the evidence in `clover.legacy-unavailable.json`. These rows have
  `price_type_unknown` in the review flags and never qualify as pickup.
- When the storefront disables ordering, each catalog item has
  `available=false` and `ordering_status=ordering_unavailable`. An explicit
  Uber Eats banner may also establish unavailability without a menu. An
  absent pickup switch alone provides no such evidence.
- When pickup cannot be verified, a complete Toast or Clover catalog can
  have `available=null` and `ordering_status=pickup_unverified`. Toast
  requires a matching branch GUID and stable, complete menu evidence.
  Clover can use a standalone catalog check or the stable menu recorded
  before opening the cart. The latter requires matching hashed snapshots,
  a matching observation from the final attempt, and confirmed cart cleanup
  after an unverified pickup selection or browser service 504. Review flags
  retain the cause. These menus do not support claims about pickup prices,
  holiday hours or closure.
- Both kinds of catalog retain the original item flag in
  `catalog_available` when present. The dish CSV carries the ordering status,
  the notice and any additional item-level restriction, including hidden
  sections. Listed prices and weekly hours may be stale.
- Count item IDs within each store. One dish may appear in several sections
  or promotional shelves. Equivalent dishes across providers still need
  matching.
- Keep displayed prices as labels. A plus sign, zero price or missing price
  may require an option choice. A promotion is separate from the base price.
- A hidden, sold-out or unavailable flag describes the capture. A blank
  availability note leaves orderability unverified.
- Weekly schedules, a displayed service window, a status and pickup slots
  for a particular date have different meanings. None confirms holiday
  dining hours. A failed browser check is inconclusive.
- Restaurant ratings, dish approval, bestseller labels and promotional
  placement are separate signals. Toast ratings come from the discovery
  catalog when the branch GUID matches.

## December 29 pilot before the Toast update

The local run in `external-data/raw-untracked/shallow-pilot-20261229/`
used `pickup.jsonl` as the full roster. Its first six branches also served
as the smoke test. Two more attempts tested specific parser fixes. All 52
attempts took about 20 minutes of elapsed time, including development pauses.
The median successful worker took 52 seconds.

| Provider | Verified / requested | Median success | Store ratings | Item IDs |
| --- | ---: | ---: | ---: | ---: |
| DoorDash | 12 / 14 | 36 s | 10 | 1,293 |
| Uber Eats | 10 / 10 | 86 s | 6 | 1,018 |
| Grubhub | 8 / 9 | 70 s | 8 | 643 |
| Toast | 0 / 7 | — | — | — |
| Clover | 1 / 5 | 40 s | 0 | 119 |
| BeyondMenu | 3 / 5 | 27 s | 2 | 548 |
| Total | 34 / 50 | 52 s | 26 | 3,621 |

Two Grubhub visits passed after offline verification of an empty footer
against the captured menu and category counts. Uber Eats at Nicky D’s
passed on a second visit after matching a promotion to an existing item.
The second Clover visit to Coastal Thai verified its redirected listing and
found an explicit notice that online ordering was unavailable.

The 16 locations without verified pickup inventories included seven Toast
and two DoorDash challenge timeouts. Three Clover stores explicitly reported
unavailable ordering. Four other visits encountered a Grubhub order control
timeout, a Clover page load failure, missing BeyondMenu pickup controls at
Lucky Dragon and an unrecognized BeyondMenu scheduling layout at Beirut
Restaurant. Beirut already showed pickup and ASAP.

A separate check at Eureka Eatery on a fresh browser profile and a seventh
datacenter route also timed out at the 60-second Toast challenge limit.
This check is outside the 52 pilot attempts.

Of 3,633 exported rows, 125 were hidden or unavailable, 32 showed a zero
price and seven had no price. Dish feedback covered 171 store-specific IDs.
Eleven stores supplied weekly hours and 11 had a service window. One had
dated slots only, one had a status only and ten had no recorded hours.

## Toast follow-up

New shallow rosters keep a direct `https://toast.app/r/<slug>` listing on
that host and use its public `/order` page. The scraper checks the pickup
control and compares the rendered menu with the branch's embedded catalog
at the beginning and end of the visit. It preserves sold-out flags, menu names
and dated pickup hours. A real category named Featured Items has a section ID.
The separate promotional shelf has none. Existing full-detail jobs and
standalone ordering checks keep their current URLs. Old manifests retain
their original destinations. Build a new manifest to select the new route.

The seven-store recheck lives under the pilot's `toast-app/` folder with
its own `pickup.jsonl` and `shallow/` directory. All seven ordering pages
loaded with their original profile and route assignments. Four inventories
passed immediately. Eureka Eatery, Mickey's Pizza and Top Shawarma passed
after handling a same-name category, an OFFER badge and a duplicate menu
for a scheduled pickup. The median successful attempt took 15.2 seconds.

These visits contributed 801 store-specific item IDs across 819 menu rows.
Of those rows, 777 had a displayed price and 32 were sold out. All seven
had dated pickup schedules. Four had matching catalog ratings. Combining
the follow-up with the 43 other locations gives 41 verified menus and
4,422 store-specific item IDs. The original observations remain available.

## BeyondMenu and location review

Two targeted pickup rechecks are in `beyondmenu-recheck/`. At Lucky Dragon the
header and cart explicitly said online ordering was unavailable. Menu prices
were still visible. Missing pickup controls alone remain inconclusive. At
Beirut Restaurant the settings editor showed ASAP and “Future orders not
allowed.” The committed pickup cart and the server document agreed after
saving settings. The recheck recovered 138 distinct items and a restaurant
rating of 4.72 from 118 ratings. ASAP provides no hours or future slots.

That brings the pilot to 42 verified inventories with 4,560 distinct item IDs
in 4,590 rows. Four storefronts reported ordering unavailable
(three Clover and one BeyondMenu). The four failed visits were the two
DoorDash challenges, Simit House's Clover 502 and the Prime Eats Grubhub
timeout. The original pilot and Toast receipts are unchanged.

Manual checks found Palms Cafe open on DoorDash while Clover had ordering
disabled. DoorDash showed closed for Simit House and Spicy Bangkok Cafe.
These observations describe individual providers at the time of the check.
They do not establish holiday breaks or a permanent switch of provider.

The reviewer found the Prime Eats Food Truck Grubhub page missing. The
Uber Eats listing for Prime eat too llc has the same phone and street
address as the Google listing for the truck. The identity check is in
`beyondmenu-recheck/prime-identity.json`. No alternate pickup menu was
counted for any of these branches.

## Menus visible while ordering is disabled

The four-store follow-up in `unavailable/` checked the same branches again.
All four menus passed identity and inventory checks. All 456 rows had a
displayed price. Six rows repeated an item in another section.

| Restaurant | Provider | Distinct item IDs | Menu rows |
| --- | --- | ---: | ---: |
| Lucky Dragon | BeyondMenu | 233 | 233 |
| Coastal Thai | Clover | 56 | 56 |
| Palms Cafe | Clover | 66 | 70 |
| Spicy Bangkok Cafe | Clover | 95 | 97 |

Including these catalogs gives the pilot 46 menus across 50 locations,
5,010 distinct store-specific item IDs and 5,046 menu rows. The pickup
count stayed at 42 until the DoorDash retries.

## DoorDash retries and Prime Eats name check

The two challenge timeouts were retried once each in `doordash-recheck/`
using their original datacenter routes and profiles. Kaak Station returned
77 distinct items and EZ Burgers And Subs returned 34. All 111 had prices.
Both validated against the requested pickup menus. Kaak Station showed a
closed-store dialog and EZ Burgers displayed “Closed” for its service window.
The combined export records those observations separately from pickup mode.

The revised total is 48 menus at 50 locations, including 44 verified pickup
menus and four catalog-only menus. The 5,157 rows represent 5,121 distinct
store-specific item IDs. Simit House and Prime Eats still lack menus.

The December 29 Maps check in `doordash-recheck/prime-maps-identity.json`
still showed Prime Eats Food Truck. The combined report preserves Prime eat
too llc as the alternate Uber Eats listing name. The matching street address
and phone establish a shared location. The listings do not establish a rename.

## Provider follow-up on December 29

The latest roster is `provider-followup/roster.jsonl`. It keeps the original
50 locations and uses Uber Eats for Prime Eats Food Truck in place of the
missing Grubhub listing. The Uber Eats pickup menu under Prime eat too llc
had 21 distinct item IDs and 54 priced rows. The registry retains the
original Grubhub ID as inactive.

The combined exports in `provider-followup/` include 45 verified pickup
menus and four menus with ordering disabled. The 5,211 rows in
`dishes-combined.csv` represent 5,142 store-specific item IDs. The three
marketplaces supplied all 33 requested menus after the substitution.

Simit House's original Clover page returned HTTP 200 on the original
datacenter route. It displayed an online ordering unavailable banner and
39 priced cards. All 39 IDs matched the original pilot and retry snapshots.
The scraper constructed a second URL on `cloveronline.com` to verify the
inventory. The browser reported `connectionFailure` before receiving an
HTTP response there. The local browser service returned 502. See
`simit-nav.json` and `simit-first.json` in the follow-up directory. The
39 cards were excluded from that export. The later DNS comparison found
that the generated Simit House hostname did not resolve.

## Disabled Clover fallback

At Coastal Thai, the two formats agreed on all 56 dishes, their 10
populated categories, eight attached modifier groups and 33 attached
choices. The older format also had unused records and lacked pricing
types. See `coastal-compare/diff.json`.

The shallow fallback subsequently verified Simit House's 39 items on
the original storefront. The latest `legacy-disabled/pilot-combined.csv`
and `legacy-disabled/dishes-combined.csv` cover all 50 locations. They
contain 45 pickup menus and five unavailable catalogs, with 5,181 distinct
store-specific item IDs across 5,250 rows. Of those IDs, 489 belong to
the unavailable catalogs.

## Supervised breadth run

The December 29 second sample uses 150 new branches across the six supported
providers. It excludes the previous pilot addresses and branch IDs and the
sealed holdout. The roster lives in the private run directory as
`pickup.jsonl`. It must stay unchanged across restarts. Each branch gets
one attempt, including failures. A later retry needs a separate decision.

For a frozen roster in a new private directory, the following starts a live
run on demand. The transient service does not start on login. Two restarts
are allowed for unexpected exits, even when the original terminal goes away.
The worker processes survive a supervisor signal and keep their receipts.
Exit 2 requires review. Do not reuse a finished run directory.

```bash
r=external-data/raw-untracked/shallow-150-20261229
u=restaurant-shallow-150-20261229
systemd-run --user --quiet --collect --unit="$u" --working-directory="$PWD" \
  --property=Type=exec --property=KillMode=process --property=UMask=0077 \
  --property=Restart=on-failure --property=RestartSec=8s \
  --property=RestartPreventExitStatus=2 --property=RestartForceExitStatus=SIGTERM \
  --property=StartLimitIntervalSec=infinity --property=StartLimitBurst=3 \
  --setenv="PATH=$HOME/.local/bin:/usr/local/bin:/usr/bin:/bin" \
  --setenv="DISPLAY=$DISPLAY" --property=UnsetEnvironment=WAYLAND_DISPLAY \
  "$PWD/.venv/bin/python" -u "$PWD/external-data/scripts/supervise_shallow.py" "$PWD/$r" --run
```

Inspect with `journalctl --user -u "$u" -n 20` and `cat "$r/health.json"`.
To stop new visits and allow active workers to finish, use `touch "$r/STOP"`.
A direct service stop leaves running workers on their own. The driver checks
the attempt folders, launches, state, egress, receipts and finishes before
continuing. Unmatched attempts stop dispatch for review. The active job
ceiling alternates between four and five each minute with one per provider.
Low memory or disk can lower that ceiling. Pool session and tab counts
include any outside users of the same browser services.

The driver keeps resource measurements in `health.jsonl`, independent
read-only tab samples in `observations/`, and notification outcomes in
`alerts.jsonl`. `audit.json` compares completed jobs with the visit journal.
A missing sample is inconclusive. At normal completion or a drained stop,
check `result.json`, `summary.txt`, `coverage.csv` and `dishes.csv`. A run
with outstanding manual holds can stop with pending restaurants. Check
the review state before preparing the remaining work.

## December 30 results

The combined export covers the 150 additional branches after targeted
retries and checks of saved evidence. It excludes the first 50 locations.

| Evidence | Branches | Searchable dish rows |
| --- | ---: | ---: |
| Complete pickup menu | 111 | 10,949 |
| Catalog with pickup unverified | 10 | 1,345 |
| Catalog with ordering explicitly unavailable | 7 | 606 |
| Partial pickup menu at JP’s Trolley Stop | 1 | 182 |
| No searchable rows | 21 | 0 |
| **Total** | **150** | **13,082** |

Use the 111 complete pickup menus to measure pickup coverage. For dish
search, 129 branches supplied rows. Keep the 182 partial rows flagged
and show the ordering status for catalog items. The 21 branches without
rows include 17 failed checks, three incomplete inventories and one
delivery-only listing. These results do not establish restaurant closure.

The original run remains in `external-data/raw-untracked/shallow-150-20261229/`.
The local follow-up export in `external-data/raw-untracked/mahek-headed-20261230/`
contains `coverage-combined.csv` and `dishes-combined.csv`. Regenerating
the original run’s report alone omits the follow-up visits.
