# Downriver shallow menu campaign

Planning and catalog tools read the master registry, local URL evidence
and verified [shallow pickup captures](shallow-menu-pilot.md). Planning and
database imports never open a browser or dispatch work.

## Rebuild and search the catalog

From the repository root, with the archived pilots present, run the following.

```bash
scripts=external-data/scripts
out=external-data/derived-untracked/shallow-production
db="$out/catalog.sqlite"
.venv/bin/python "$scripts/shallow_catalog.py" --db "$db" seed
.venv/bin/python "$scripts/shallow_catalog.py" --db "$db" search "almond chicken"
.venv/bin/python "$scripts/shallow_catalog.py" --db "$db" export "$out/dishes.csv"
```

Use a fresh export filename on each run. The seed command uses the reviewed
50- and 150-location indexes as pointers to the selected runs. It matches
the actual target in the saved receipts and rechecks the publication, raw
evidence hash, item count and any Toast partial replay before importing.
Keep the archives under `external-data/raw-untracked`. The database and CSV
exports are generated locally and stay out of Git.

For future batches use the exact manifest the worker received, with
`--root` pointing to the directory directly above the provider folders.

```bash
.venv/bin/python "$scripts/shallow_catalog.py" --db "$db" import-run \
  --manifest "$run/pickup.jsonl" --root "$run/shallow"
```

An import is transactional. Pending targets add nothing. Repeating an
unchanged import adds no rows. If a published inventory fails checks or a
listing would be credited to two branches, the import fails and rolls back.
Investigate the target and source artifacts before retrying.

- `visits` keeps outcomes, target, source folder, evidence path and digest,
  store metadata, observed provider address and capture time in UTC. The
  seed records the reviewed outcome for each branch. Earlier attempts are
  available in its archive. New imports retain earlier outcomes.
- `items` preserves each provider row and its original item JSON, including
  dayparts, promotions, options indicators and rating evidence. Provider
  IDs can repeat across sections. Row counts are not unique dish counts.
  A [reviewed pickup price correction](../external-data/derived/shallow-pickup-price-reviews.json)
  can replace the displayed price and corresponding card text in the
  catalog. The original files remain unchanged. Keep the verified retry
  under `external-data/raw-untracked` when rebuilding. The importer checks
  the original capture hash, the retry file hash, the branch and the exact
  set of price changes. See `visits.metadata_json.price_correction` for
  the retry timestamp. The Woodhaven Starbucks correction covers 49 rows
  in visit 224 and preserves the partial menu's original 222 placements.
- `current_menus` selects the latest searchable observation per registry
  branch and provider. `dishes` joins those menus to the corresponding rows.
  SQLite FTS5 searches name, description and section by word prefix.
  A later failed visit leaves the last usable menu searchable. Check
  `observed_at` and `visits` before interpreting pickup availability.
- `complete` means pickup inventory was verified during the visit.
  `catalog_only` retains a complete catalog with unavailable or unverified
  ordering. `partial` retains individually verified rows from an incomplete
  menu. All three count toward search coverage.
- Use `ordering_status` separately to decide which menus have pickup
  evidence. A partial menu can have verified or unverified pickup.
  Preserve each item's `availability_note` and displayed price. Even a
  verified pickup visit can include sold-out items.

### Delivery menus in search

Shallow visits try pickup first. On Uber Eats, if pickup and any scheduled
fallback fail, the worker can retain a delivery catalog when the storefront
says “Too far to deliver” and offers no usable pickup control. This warning
applies to the current pin. It says nothing about the restaurant being closed.
Require the same store and delivery context, complete structured categories
and matching rendered items. A missing pickup control alone does not qualify.

On Grubhub, a delivery-only header with a matching restaurant request or an
acknowledged delivery-only dialog can start a separate delivery inventory.
The worker verifies the delivery selection and request for the same branch,
then reads the catalog and scrolls through the menu in the existing tab.
A failed pickup click, closed pickup counter or out-of-range popup alone
does not qualify. Eight visible cards in a failed visit, for example, do
not establish the size of the menu.

These menus have scope `catalog_only`, ordering status `delivery_catalog`
and price basis `delivery`. Search labels every dish with a delivery price
and unavailable pickup at observation. Skip pickup calendar collection and
keep delivery prices out of pickup comparisons.

### Searching partial menus

Keep the worker result incomplete for diagnostics and retries. The importer
can index items without creating a successful worker receipt or `menu.json`.
An absent dish on a partial menu has unknown availability. In pilot reports
`partial_pickup_rows` and `partial_catalog_rows` count these subsets separately.

For a subset, require a matching branch and attempt, original raw evidence,
native item ID, name and price label. Withhold conflicting versions of a
placement in the same section. Missing fields or uncorroborated items
only exclude those rows. Review `excluded_rows`, the original failure
and any section gaps in the visit metadata. Empty subsets stay out of search.

- Toast replays a stable store listing and its section counts. If pickup
  could not be verified, the items keep unknown availability and their
  original catalog flags. The menu cannot establish pickup hours.
- Grubhub compares section, item ID, name and price to cards actually
  rendered during the same pickup run. A supplemental catalog alone
  cannot supply items for a partial menu. A grocery section triggers
  a review flag for potential retail listings.
- DoorDash and Uber Eats can retain verified rows when only menu coverage
  is uncertain. New worker receipts record a digest of the partial file.
  Clover and BeyondMenu still require their existing adapter evidence
  before returning an inventory.

### Clover fixed-price variants

Clover can list each size as a separate item with its own price. At
Tiliani, a half dozen oysters costs $20 and a dozen costs $40. Keep
both item IDs, names and prices. Keep the size ID and label in
`variant`. The size adds no surcharge and creates no modifier group.

This applies when a fixed-price item has exactly one variant containing
only an ID and a name that matches the end of its title. The rendered
card must still match the catalog. Multiple options, extra pricing fields
and mismatched labels remain unsupported. When checking pickup, prefer
an ordinary item for the temporary cart if one is available.

### Toast menu availability

**Toast ordering page not found** (`toast_page_not_found`) applies to the
requested Toast link. The page must finish loading and remain stable with
Toast's “We can't find that page” heading or “Page not found | Toast Local”
title. The worker checks for competing evidence such as a restaurant record,
menu data, earlier items or an ordering mode. It records a missing page under
`ordering_unavailable` and leaves the business status unchanged. The dashboard
checks older unverified takeout visits against their saved snapshots without
rewriting the original results.

An empty Toast menu can appear in delivery mode with pickup unverified.
Save the visible line “Menu items unavailable” only when no cards are
rendered. The shallow worker checks the stable branch snapshot and any
embedded menu counts before recording `menu_unavailable`. The dashboard
shows the ordering mode and keeps pickup unknown if delivery was selected.
If an earlier capture has a verified zero count but no saved notice, the
dashboard reports zero items and preserves the original receipt. Neither
result establishes that the business is closed.

### DoorDash ordering notices

The shallow worker records a visible store-level “Menu unavailable” dialog
as `menu_unavailable`. A named “is not active” notice is `inactive_listing`.
An unavailable ordering widget with no enabled method or a missing selected
menu with both pickup and delivery marked closed is `ordering_unavailable`.
These observations apply to that visit. The worker stores the evidence
without publishing menu rows or treating a restaurant as permanently closed.

Closed hours alone still allow a verified menu to be captured. A missing
selected menu ID cannot be filled in from the cards. Store, item action,
menu and fulfillment conflicts still fail validation.

### Grubhub inventory checks

The shallow worker verifies the branch and pickup mode and stops on an
explicit mismatch. It preserves the raw scroll warning when it can verify
the inventory separately. Look at `overlap_resolution.reason` in the menu.

Grubhub keeps the restaurant URL when switching between pickup and delivery.
The “Switch to pickup” button beside the delivery address prompt can replace
both method buttons. Before collection the worker tries that switch once
and waits for Pickup to settle. A failed switch is `pickup_switch_unconfirmed`.
If the prompt appears during scrolling or a category revisit, the worker
stops the visit with `pickup_mode_mismatch` and withholds the menu.

When neither control is visible, the worker also checks the branch catalog
already requested for this visit. It stops if the card exactly matches a
distinct delivery amount for a unique section, item ID and name with both
prices supplied. Missing controls alone are inconclusive. Check
`metrics.grubhub_controls.state` for `delivery_address_prompt` or
`delivery_price_match` and `price_item_id`. No older visits are rewritten.

- `empty_footer_live_menu` covers the visible menu only. The final gap
  was below the last items, the return scroll found no new cards, and
  the observed sections, item IDs and prices match the saved menu. Other
  dayparts remain unknown.
- `catalog_at_scroll_limit` requires the browser to have reached the bottom
  and every section and item ID to match that visit’s pickup catalog. Any
  additions to the visible menu must be explicitly unavailable.
- `known_footer_cards` covers a wheel movement that returned above the last
  section. The additional cards must be the immediately preceding, already
  observed items. IDs must be unambiguous and the rest of the page empty.

Shallow Grubhub visits use `--adaptive-inventory`. After 60 scroll actions,
the scraper estimates the remaining distance once, with a ceiling of 120
actions on the main page. A restaurant section with more than 50 items can
get a separate expansion allowance. On return the scraper verifies the
restaurant and pickup again. An explicit `--max-scrolls` selects a fixed
budget instead. The extension and the extra backtracking apply only to
shallow pickup visits. Check `scroll_budget` and `category_recovery` in
the capture for the limits and actual results.

After a stable empty traversal and catalog fallback, the worker can report
`pickup_closed_now`, `menu_unavailable` or `pickup_preorder_only` from a
matching branch with pickup selected. A preorder time is saved in
`metrics.grubhub_controls.state.preorder_time`. It indicates an advertised
future time. Empty pages without an explicit message remain inconclusive.

For conflicting prices, compare the displayed amounts in `price_disputes`
with the order of reads, selected mode, visibility and any explicit catalog
pickup amounts in `price_observations`. The affected placements stay out of
partial search results even if one amount matches the supplemental catalog.

Treat `oversized_retail_inventory` as a request to check prepared food
coverage. The initial rule requires 400 or more placements with a majority
in at least two retail aisles. These stores retain ordinary scroll limits.
Verified items can still enter partial results. The flag never creates a
prepared-food hold or excludes a category by itself.

Unresolved gaps, conflicting prices within a section, missing sections,
empty menus and unverified catalog items have separate failure reasons.
An incomplete visit retains its candidate even when a subset enters search.
Replaying saved evidence separately does not rewrite the live batch audit.

### Import verified rechecks between batches

Use `external-data/scripts/import_shallow_rechecks.py` for complete pickup
menus from independent rechecks of failed campaign listings. Pass the
campaign's `--root`, `--db`, `--plan` and the individual published
`menu.json` paths. Stop at a checkpoint and back up both the database
and `campaign.json` first. The default validates and rolls back. Add
`--apply` to commit the group. If interrupted, rerun the same command to
finish the pending checkpoint update.

The importer verifies each original target and menu through the catalog
importer. It rejects excluded targets, unvisited listings and branches
already covered by a different menu. A new visit links back to the failed
one in the checkpoint's `rechecks` list. Batch size, throughput and original
failure evidence remain intact. The dashboard counts the saved menus and
marks their previous failures “Menu saved”.

### Offline corrections for an imported batch

With the campaign stopped between batches, preview the selected worker
attempts. Use the job IDs from the batch audit. These are the five reviewed
Grubhub menus, The Oak Barrel on Toast and the Uber Eats diagnosis for
10 Pins of Trenton in the first production batch.

```bash
root=external-data/raw-untracked/shallow-production
.venv/bin/python "$scripts/recover_shallow_menus.py" \
  --db "$db" --root "$root" --plan "$out/plan" --batch 1 \
  --jobs ae8973abbb44 5af7b98281c6 d03e705f9d9c 87564663701a 7ae1c5c13b0c \
         4446c8b8aed0 6d831ef9578e
```

The second review recovered partial menus from two Toast and six Grubhub
visits. Run the same preview command with these job IDs in place of the
first group.

```bash
--jobs f57e418cc366 bfdaa96fb9c5 3efdc6e7e493 07cf5ced4a0e \
       4cd31b0fcf50 89a48152c0b9 4ddfcf5e19b8 82dae70031cd
```

Preview rolls back the transaction. Add `--apply` to save all changes
together after review. Keep a backup of the database and campaign checkpoint.
The tool takes the campaign locks, verifies the roster, checks the original
worker audit and replays the provider checks from the same attempt. No
browser opens. A changed receipt or a menu with no verifiable rows aborts
the group unless the correction only reclassifies a failure.
Running the same correction twice adds no rows. If interrupted just after
the database commit, repeat the command to finish the matching checkpoint.

The original visit ID and import identity remain stable. The original
outcome stays in the batch audit and in `metadata_json.last_attempt`.
The catalog shows the corrected status, item rows and `metadata_json.recovery`.
The checkpoint records menu corrections separately from the supervisor's
original outcome totals. A diagnosis alone leaves the visit failed.

- Full Grubhub recovery requires a verified resolution of a scroll warning,
  the original evidence digest and identical item rows. Calendar evidence
  is read from that visit if the batch used lookahead.
- Toast can retain a menu with an initially missing store ID when the
  registered slug, restaurant record and menu query identify one branch
  and its name and address agree. A conflicting suite requires corroboration
  from the separate unit field and retains a review flag. The menu remains
  catalog-only with pickup unverified. A short section can supply partial
  rows after its counts have been checked.
- For scheduled Uber Eats pickup the URL, selected store and request
  times must agree on the same local date and minute window. A confirmed
  conflict is reported as `scheduled_pickup_time_mismatch`. The earlier
  absence of immediate pickup controls is retained in the evidence.

## Dated pickup calendars

Add `--lookahead` to the [campaign command](#supervise-a-campaign) to collect
pickup dates during complete DoorDash, Uber Eats, Toast and Grubhub visits. The
offline projection with this flag counts eligible visits by provider.
New campaigns default to off. Restarts inherit the setting. Use
`--no-lookahead` between batches to turn it off. Changing the setting
does not revisit existing menus or change provider priority.

- DoorDash makes one read in the existing verified pickup tab. It saves
  the dated windows in `doordash.pickup-calendar.json` beside the discovery
  file. It never changes the order time or sweeps scheduled menus.
- Uber Eats reads the final verified ASAP pickup response. A timestamp
  may disagree with the local time on the picker. The export flags the
  difference in minutes and preserves the local start when its label agrees.
- Toast reads the branch's takeout schedule. Dated service hours and
  override descriptions are separate from selectable pickup times.
- Grubhub uses the [Camoufox pickup observer](../tools/camoufox-rest/README.md)
  in the existing menu tab. After menu traversal, it checks the Later
  calendar against the site's own standard pickup response. The menu
  worker may already have used Grubhub's default preorder time to reveal a
  closed store's menu. The calendar check never applies another time.
  Today uses a separate tab and stays unknown. The future horizon comes
  from the picker. A missing control, absent observer or conflicting
  store or mode leaves availability unverified.
- Other providers follow their usual menu path. A missing or unreadable
  calendar leaves the menu usable. Access refusals still trigger the
  existing alerts and holds.

Each observation is available in `menu.json` and SQLite
`visits.metadata_json` under `pickup_calendar`. To export a read-only
comparison from the repository root, run

```bash
out=external-data/derived-untracked/shallow-production
.venv/bin/python external-data/scripts/shallow_catalog.py --db "$out/catalog.sqlite" \
  export-calendars "$out/new-year.csv" --replay-saved --date 2026-12-31 --date 2027-01-01
```

The CSV includes one row per visit and requested local date. Omit
`--date` to include every observed date, plus a blank date when an
attempt returned no calendar. `--replay-saved` also checks the original
files for older complete Uber Eats and Toast menus. It keeps the original
visit time, skips older DoorDash and Grubhub visits without a calendar and leaves
the catalog unchanged. Use a fresh destination filename.

Read `offered` as selectable pickup times observed during the visit.
`disabled` indicates a disabled date or an explicit Toast override without
service. A gap (`not_listed`), missing date or hours alone cannot establish
closure. First and last starts describe available slots, which can be
split into multiple periods or shortened by prep time. Confirm actual
holiday hours separately.

## Generate a campaign

```bash
.venv/bin/python "$scripts/plan_shallow_campaign.py" --db "$db" --output "$out/plan"
```

Use a fresh plan directory. Regenerating after importing additional runs
takes account of their outcomes. Existing rosters remain unchanged.

- `locations.csv` accounts for every resolved registry location, including
  those needing review, with past results and planned providers in order.
- `queue.csv` lists each scheduled provider listing once, in phase order.
  `excluded.csv` records prior visits, missing links, disputed destinations,
  duplicate claims with the selected owner ID, and other review reasons.
  Multiple candidates can produce several review rows for one location.
- `summary.json` contains the counts and SHA-256 digest of each manifest.
  Each nonempty phase has a separate JSONL manifest with at most one job
  per location. Phase files are planning inputs. The pilot supervisor
  still has its 500-target limit and six-hour runtime limit.

The planner uses the existing full URL resolver for Toast, Clover,
BeyondMenu, DoorDash, Uber Eats and Grubhub. Branch IDs and blind-test
listing keys are sealed. A provider-backed listing remains eligible with
incomplete registry details or a closure conflict. Operator-reviewed
exceptions are pinned to exact registry and storefront identities. Other
unresolved links remain visible for inspection. A registry Toast app link
backed by a branch GUID takes precedence over name-based enrichment.

When records share a listing, prefer its previous target, then a store ID,
fewer matching concerns and a stable ID tie-break. Keep competing claims
for review. No menu is copied across locations. An unresolved prior failure
can use another provider. Retrying that same listing is a separate decision.

1. `breadth` interleaves independent locations, alternatives for earlier
   failures and up to two branches per chain. Favor different towns when
   available. Existing searchable branches count toward the two.
2. `branches` covers the remaining branches separately.
3. `depth-1` and later phases visit additional providers. When a fallback uses a depth listing, the supervisor records its
   actual listing key in SQLite and skips it during depth.

Within each phase assign constrained locations first. Prefer Toast,
Clover and BeyondMenu in that order. For the remaining locations, choose
the marketplace with the shortest projected workload after adding the job.
The initial weights come from elapsed job medians in the Dec 29 pilot,
34 seconds for DoorDash, 56 for Uber Eats and 67 for Grubhub. These values
are initial scheduling estimates.

### Reviewed closures, duplicates and non-restaurants

Record branch and storefront decisions in
[`restaurant-status-reviews.json`](../external-data/derived/restaurant-status-reviews.json).
Both new plans and frozen campaign queues check these reviews. A branch
marked `permanently_closed` or `non_restaurant` leaves routine menu collection
and has no quarterly recheck. An `inactive_on_platform` review retires only
the matching storefront. A redundant listing points to its live counterpart.
Use `temporarily_closed` to hold a branch across providers until a reopening
is confirmed. Keep the original links and source statuses for discovery.
Remove the temporary review and rebuild the registry when the branch reopens.
An unavailable ordering page alone cannot establish a business closure.

Discovery can still observe these stores. The all-stores export retains
reviewed non-restaurants, while the restaurant export excludes them.
Grubhub's `FLOWERS` category also includes Edible Arrangements, so the
classifier flags named flower shops as `review_flower_merchant` pending
individual review. A flag alone leaves the listing eligible.

### Stores without an online prepared menu

Keep the business and its ordering links in discovery. Record the reviewed
branch, storefront URLs, date, evidence and decision in
[`prepared-food-reviews.json`](../external-data/derived/prepared-food-reviews.json).

- `hold` normally excludes the branch from routine menu collection across
  providers. Ecorse Mini Mart, Sip Sip Liquor Shop and Smokey’s sell prepared
  food in person. The operator found photos of Smokey’s menu, but its ordering
  platforms showed only retail goods.
- Use `"scope": "listing"` on a hold to restrict it to the exact provider and
  store IDs in `listings`. Cosmo’s Liquor has two such listings. The separate
  Cosmos Market Kitchen DoorDash menu at the same address remains eligible,
  even when its registry record also includes the held Grubhub liquor listing.
  If only one storefront starts selling prepared food, move just that link to
  a separate `listed` record and keep the other links on the review list.
- `listed` records positive evidence. One prepared item is enough. Mike’s Party
  Store has pizza under Hot Food, and Art’s Liquor Shoppe has hot pizzas.
  Keep all categories on standard restaurant menus for now.
- `layout_note` records a coverage concern without suppressing the business.
  The Southgate 7-Eleven on Grubhub has category previews linking to separate
  pages. Capturing the previews alone cannot establish full coverage.

The planners match a branch ID, a provider and store ID, or a normalized
business name, street address (including unit) and city together. A matching
name or shared address alone is insufficient. A new shallow plan records
`no_online_prepared_menu` in `excluded.csv` for each withheld listing.
Locations with an eligible alternative can still be scheduled. A location
entirely on hold gets `prepared_food_hold` in `locations.csv` when it has
no previous menu. On restart the supervisor applies current holds to pending
work, alternatives, retries and depth without changing frozen files or
deleting earlier receipts. Restart the dashboard after editing the decisions.

Run `.venv/bin/python external-data/scripts/prepared_food_reviews.py` to refresh
`external-data/derived-untracked/prepared-food-reviews.csv`. It includes
reviewed links even outside the current registry, additional registered links,
and the latest saved discovery dates and featured items for reviewed listings.
All comparisons use local files. A person checks the links for prepared food.
After confirmation, set the decision to `listed`, update the evidence and date,
and remove `next_review`. Otherwise keep the hold and advance the review date.
Neither rediscovery nor a due date releases a hold. Generate a new plan for
locations absent from the original roster.

The local timer checks at 11 a.m. Detroit time on the last day of each
quarter and sends a desktop reminder when reviews are due. To install on a
new machine from the project root, run

```bash
systemctl --user link "$PWD"/external-data/systemd/restaurant-prepared-food-review.{service,timer}
systemctl --user enable --now restaurant-prepared-food-review.timer
```

Use `systemctl --user disable --now restaurant-prepared-food-review.timer`
to stop reminders. The timer never launches a browser or a menu scrape.

## Supervise a campaign

Run this projection from the repository root. It reads the plan and catalog
without starting browsers or creating a run directory. It assumes success
on every remaining visit. It ignores active jobs and temporary holds.
Pass `--root "$root"` with an existing checkpoint to use its measured
provider times. Without it, the projection follows the original plan.

```bash
out=external-data/derived-untracked/shallow-production
runner=external-data/scripts/supervise_shallow_campaign.py
root=external-data/raw-untracked/shallow-production
.venv/bin/python "$runner" --db "$out/catalog.sqlite" --plan "$out/plan" --through depth
```

For live collection use the configured official headless Camoufox service and
the existing datacenter profiles. The same shallow worker checks egress before
store navigation. Verify the service has room for five jobs. The profile,
proxy, challenge and browser rules in [the pilot](shallow-menu-pilot.md)
still apply.

### Live start or restart

The following command **launches live visits**. Use it only for an authorized
run. The transient user service survives a terminal disconnect. It permits
two automatic restarts for unexpected exits. There is no login startup.

```bash
unit=restaurant-shallow-campaign
systemd-run --user --quiet --collect --unit="$unit" --working-directory="$PWD" \
  --property=Type=exec --property=KillMode=process --property=UMask=0077 \
  --property=Restart=on-failure --property=RestartSec=8s \
  --property=RestartPreventExitStatus=2 --property=RestartForceExitStatus=SIGTERM \
  --property=StartLimitIntervalSec=infinity --property=StartLimitBurst=3 \
  --setenv="PATH=$HOME/.local/bin:/usr/local/bin:/usr/bin:/bin" \
  --setenv="DISPLAY=$DISPLAY" --property=UnsetEnvironment=WAYLAND_DISPLAY \
  "$PWD/.venv/bin/python" -u "$PWD/$runner" --db "$out/catalog.sqlite" \
  --plan "$out/plan" --root "$root" --through branches --run
```

- `--through breadth` covers independents, early chain branches and their
  alternative providers. The default `--through branches` includes the other
  branches. Use `--through depth` to continue through other unused listings
  for locations that already have a menu. Use the same root across phases.
- Batches default to 300 distinct branches. Use `--batch-size` from 1 to
  500. A security or empty-menu retry adds a visit to an existing branch in the batch.
  `--max-batches 1` stops the invocation
  after finishing one batch, including a resumed batch. Use `--last-batch 1`
  to stop at batch 1 even if the service restarts after the first import.
  This is an absolute batch number in the campaign. The existing
  six-hour limit drains current workers and returns unstarted jobs to the
  queue. A batch with no progress stops for review.
- After a failed visit, a branch with no searchable menu gets priority
  for an unused provider in the next batch. The scheduler prefers those
  branches within each ready provider. Catalog-only and verified partial
  menus count toward breadth. See the security, empty-menu and Grubhub control retry
  rules below for repeat visits to the same listing.
- A frozen batch never changes in flight. Subsequent batches prefer
  smaller providers, then balance the Big Three using the latest available
  per-provider median worker duration from successful imports. Single-choice
  branches are assigned first. A reassignment leaves the original listing
  available for a later phase. Provider holds, profile pauses and cooldowns
  survive batch boundaries. Healthy work continues while a provider is
  waiting for manual review.

### Attended batch with a cutoff

Use `--attended-minutes 130 --last-batch 3` to limit new starts to
130 minutes on Batch 3. The cutoff starts when the roster is prepared,
survives restarts, and allows active workers to finish. Headed reviews
stay enabled. The two attendance flags are mutually exclusive.

The local Batch 3 options in `$out/batch-0003.args` also set
`--through breadth --batch-size 325 --lookahead` and reference
`$out/batch-0003-pacing.json`. The latter sets
`"provider_spacing_seconds": {"ubereats": [60, 180]}` and
`"overlap": ["grubhub"]`. Other providers inherit the 30–36 second
default. Each interval runs from the last launch on that provider.
The supervisor can wait longer for a worker, resources or a review.
Pacing persists in later batches until explicitly changed.

### Unattended batch

For the planned 90-minute absence, the batch 2 options are
`--through breadth --last-batch 2 --batch-size 220 --unattended-minutes 85 --lookahead`.
Use these in place of `--through branches` in the live command. The local
copy in `$out/batch-0002.args` has one argument per line and omits `--run`.
To load those arguments in Bash, use `mapfile -t options < "$out/batch-0002.args"`
and pass `"${options[@]}"` in that position. The campaign inherits its existing
provider spacing and job limits.

Batch 1 finished 222 visits in its first 85 minutes. Its longest job took
174 seconds. The new batch stops launching at 85 minutes or when the roster
runs out of eligible work. The five remaining minutes are an allowance for
workers to finish and the catalog to import. Completion time can vary.
Unstarted listings remain in the queue.

For another unattended run, set `--last-batch` to the next batch number.
The checkpoint fixes a wall-clock deadline when the batch is prepared.
Restarting cannot extend it or advance to a second batch. After the batch
finishes, omit `--unattended-minutes` to return to attended operation.

The regular browser service must confirm headless mode. Pending visible
reviews wait for an attended run. A first unresolved challenge restricts
the affected profile to other providers. Two consecutive timeouts on
different profiles pause that provider for review. See the
[unattended challenge rules](menu-challenge-monitoring.md#unattended-shallow-batches).
The dashboard and terminal report show the launch cutoff and distinguish
paused profiles from a paused provider.

### Security check timeouts

In new campaign batches, an audited `challenge_timeout` with an unresolved
security check puts the same listing back into the active queue. Existing
provider and profile holds, spacing and concurrency limits apply.
The supervisor authorizes only that listing
to return within the ordinary 24-hour restaurant interval. A branch can
have only one active visit. Explicit denials, rate limits, inconclusive
checks and other results end this retry sequence.

The limit is two retries per listing across the entire campaign, for
three visits total. The supervisor reconstructs the queue from receipts
after a restart. Each attempt keeps its own audit record and catalog row.
The batch checkpoint records each completed retry in `challenge_retries`.
The dashboard counts visits including retries. **Follow-up** distinguishes
pending and running retries, shows their outcome and flags exhausted retries.

The supervisor mixes pending retries with ordinary visits. It aims for one
to three ordinary starts between retries on each provider, adjusting for
the remaining work. After a retry starts, the next launch goes to ordinary
work whenever any is ready. The scheduler still draws randomly within the
eligible group. It counts starts in progress and reconstructs launch order
after restarts. If only retries are ready, they can run consecutively, one
at a time. The scheduler never adds visits just to separate retries.

A cutoff, stop or manual hold can leave a retry pending without using it.
On the next run, the planner checks the frozen target and latest receipt.
It spaces carried retries across the roster, allocating up to a quarter
of the slots rounded up when there is enough ordinary work. Either group
can fill unused slots. New timeouts can still re-enter this batch even if
it started with its full share of retries. If another provider supplied a menu, further
visits to the branch wait for depth. Older batches retain their original
audit rules and standalone pilots keep one visit per branch.

### Dialog review

Search the dashboard failures for **Dialog needs review**. A failed or
incomplete shallow visit can leave a visible dialog on the storefront.
The worker checks the verified tab before closing it, saves a local
screenshot when possible, and reports the number of buttons and known
labels. A visible dialog is a lead for review. It may be unrelated to the
failure, so the original diagnosis, provider holds and retry rules still
apply. Security checks and explicit ordering restrictions keep their own
labels. The check does not click unknown buttons or refresh the page.

### Empty DoorDash menus

If scrolling stalls, the worker tries one refresh in the verified tab.
It checks the store, pickup mode and menu URL again. A dialog, security
check or changed URL can prevent the refresh. The failure details show why
the worker skipped it. An explicit store restriction takes precedence.

When the refresh check finds a dialog, a security frame or both on the
same menu, the shallow worker saves one screenshot to the attempt's
`evidence/pickup/page.png`. The local dashboard links it as **Page**.
The presence of a frame alone does not establish a security timeout.
Older records that combined the two signals retain their ambiguous label.
If the screenshot fails, the dashboard keeps the original failure reason
and reports the missing screenshot.

If the first visit stalls with zero items both before and after that
refresh, the supervisor queues the same listing once more in the active
batch. It runs other ready work first. A partial menu, skipped refresh or
second stall does not trigger another automatic visit. The retry counts
toward the campaign limit of three visits per listing.

A cutoff leaves the retry pending for the next eligible batch. The
checkpoint records completed visits of this kind in `menu_retries`.
A human can approve an older DoorDash stall, a DoorDash inventory failure
with zero items, an unsuccessful partial Toast capture, a Grubhub branch
mismatch, region restriction or delivery-only notice, an Uber Eats inventory
failure or missing pickup control, or an unsupported Clover catalog after
verifying a parser fix against the saved page. Record the exact
visit and listing in
[shallow-menu-retry-reviews.json](../external-data/derived/shallow-menu-retry-reviews.json).
Toast, Clover, Grubhub and Uber Eats require individual review for these menu retries.
For a Grubhub region restriction, check which setup failed before approving
a retry. The six reviewed failures in Batches 5 and 6 came from setup 18,
which remains paused for Grubhub. Each approval covers one listing once.
For a Grubhub redirect, queue the originally requested store ID. The
destination of the redirect cannot supply the requested store's menu.
The approved listing takes priority over an unused provider for the same
branch when available. Searchable subsets stay in the catalog.
Any subsequent visit to that listing consumes the approval. All earlier
visits count against the three-visit limit, including security timeouts
before a reviewed menu failure.

### Grubhub control retries

If “Your order settings” says “This restaurant is not taking preorders
right now”, dismiss the matching “Ok, got it” notice. An acknowledgment
does not select a pickup time. During a redirect this notice can intercept
**Switch location**. After dismissing it, check the branch and picker again
before trying that button once more. Leave unrelated dialogs for review.

If the initial pickup page redirects to another numeric store ID, try
**Switch location** once, before reading the menu. Choose only the button
for the requested ID. A conflicting street, duplicate row or disabled
button stops the visit.

When “This location is delivery-only” covers **Switch location**, a
signed-out visit can use **Switch to delivery** once to reach the picker.
Require a matching request for the displayed store and a unique enabled
action. Discard the other store's mode and prices. After switching, select
pickup again if offered. If the requested store itself shows a delivery-only
notice, require a new delivery request for that store and save a separate
[delivery catalog](#delivery-menus-in-search). A missing control or stale
request alone cannot establish delivery-only status.

If Grubhub offers no row for the store, a
signed-out session can enter the public restaurant address associated
with the job's location, select a unique matching suggestion and reopen
the original URL in the same verified tab.

If the public pin is applied and the page redirects again, check the
picker once more. When the button or requested store is still missing,
give the original URL one fresh signed-out session on the same proxy.
Close the first browser before opening the second and verify the same
outgoing IP before navigating. Never carry over a saved pin. Do not
repeat this fallback for another redirect, a challenge, an unknown
dialog or ambiguous store controls.

Require the requested store ID and fresh pickup evidence before
collecting pickup prices. A branch
change, a switch to delivery or a “Switch to pickup” prompt during the
main shallow scroll can trigger one restart. Keep the interrupted pass
as incomplete and start over with a fresh pickup catalog. Never join the
two passes. Check `grubhub-pickup-reset.json` and `grubhub-branch-retry.json`
for the evidence that triggered each recovery. Successful shallow visits
report `pickup_reset` when applicable and `redirected_from` and
`branch_recovery` for redirects (`switch_location`, `public_address`
or `fresh_session`). Earlier failed visits keep their original diagnosis.

Grubhub can start in delivery mode. Only capture pickup prices after verifying
pickup. Give the initial page 90 seconds for ordering controls. An empty
page with no restaurant request, an empty delivery or pickup page, or a
menu without controls can trigger one refresh in the same verified tab.
The fresh page gets the usual readiness window. The attempt shares one
refresh between missing controls and scroll recovery. A delivery-only
dialog ends pickup collection. See [delivery menus in search](#delivery-menus-in-search)
for the separate catalog fallback.

A second qualifying timeout makes the listing eligible once in a later
batch. The campaign checks the original branch, failure and reload evidence
in SQLite. Explicit closure or unavailability, a region restriction, a
blocked page and branch or mode mismatches do not qualify. Older timeouts
need a matching reviewed diagnosis and an explicit
`metadata_json.grubhub_control_review.retry` decision. This is the only
exception to the reload requirement.

Try unused providers and fresh branches first. A branch that gets a menu
elsewhere keeps its Grubhub retry for the depth phase. Provider holds still
apply. Each batch assigns one provider per branch. Its checkpoint records
`control_retries` separately from alternative providers. Both visits count
in the dashboard, and the full queue still counts distinct listings. The
second visit consumes the retry even if it fails.

### Pacing a batch

The first production trial uses `--through breadth --batch-size 300
--last-batch 1 --lookahead --pacing-file "$out/first-pace.json"`. The file
holds the following settings, plus a private list of routes in the study.

```json
{
  "spacing_seconds": [30, 36],
  "job_cycle": [5, 6, 7, 6],
  "overlap": ["ubereats", "grubhub"],
  "sample_routes": []
}
```

Each launch draws one wait in the inclusive range for that provider.
The scheduler stores the next eligible start time across polls, restarts
and batches. Other providers can start during the wait. The total job cap
advances every minute through the cycle. Listed providers can have two
jobs each. A pending challenge suspends new starts for that provider.
The usual cooldowns and operator holds still apply. A review runs alone
on its provider.

An empty sample list disables the profile comparison. For listed route
IDs, 10% of ordinary visits are randomly assigned a separate browser
session for that visit. The launch ledger records `fresh_sample`. Selection
happens after route assignment and before opening the page. There are
no additional visits. Headed reviews stay outside this comparison.
Pacing settings persist on restart and can change between batches.

Batch 8 began with the Batch 7 settings. After 18 launches the operator
requested two simultaneous jobs per provider and a wider interval for
DoorDash, Grubhub and Toast. The following fields describe the new settings.
The private sample list and existing launch deadlines stayed unchanged.

```json
{
  "spacing_seconds": [24, 48],
  "provider_spacing_seconds": {"ubereats": [60, 180]},
  "job_cycle": [5, 6, 7, 6],
  "overlap": ["doordash", "grubhub", "toast", "ubereats"]
}
```

The overlap list permits a second job only once the provider's next
start is due. It does not change the global cap or allow parallel headed
reviews. Clover and BeyondMenu retain their single-job limit.

### Check progress

From the repository root, run either command. They read the catalog, plan and
saved supervisor files without starting a worker. The first prints a short
report. The second serves the [local dashboard](http://127.0.0.1:8791/).

```bash
.venv/bin/python external-data/scripts/shallow_dashboard.py
.venv/bin/python external-data/scripts/shallow_dashboard.py --serve
```

The dashboard listens on this computer only. It refreshes every ten seconds.
Closing the tab or stopping the dashboard leaves the campaign alone. Press
Ctrl+C to stop a foreground server. For a transient user service named
`shallow-progress`, use `systemctl --user stop shallow-progress`.
Use `--serve PORT` for another port, `--json` for the underlying report or
`--html progress.html` for a private, standalone snapshot at a new path.
Use the same `--db`, `--plan` and `--root` as the supervisor for nondefault
campaigns. Keep the plan unchanged while the dashboard is running.

- **Locations with menus** counts distinct branches with searchable menus
  in the selected scope, including reused pilot menus. The saved rows update
  only after a batch commits. Multiple providers can supply one location.
- **Visits** counts new visits in the campaign, including audited results
  awaiting import. An incomplete result can still become a verified partial
  menu at import. The full queue includes all planned listings through depth.
  Select a provider to inspect issues and available alternatives. Earlier
  pilot failures stay separate. A later success leaves prior issues visible
  with a “Menu saved” note.
- **Unsuccessful visits** shows the batch for each visit. Use the first
  dropdown to see the whole campaign, one batch or earlier pilots. The
  batch filter works alongside provider and search filters. It only changes
  the list below the controls. A link like [Batch 2](http://127.0.0.1:8791/#batch-2)
  opens that batch directly. Each attempt keeps its original batch number
  when the same listing is retried.
- Select a restaurant name to open the provider listing requested for that
  visit in a new tab. The link keeps pickup and storefront options and drops
  referral tokens. For a mismatched listing, the link points to the original
  request. The live dashboard also links any saved page, order controls or
  menu screenshots under **Issue**. These images come from the matching
  attempt. They stay on this computer and are omitted from standalone exports.
- **Issue** describes what the visit established. An empty page or a missing
  pickup control leaves availability unknown. “Pickup marked closed” means
  the provider explicitly showed that status during the visit. Search by
  description, code or supporting details such as `502` or `90s`. The terminal
  groups visits by the same descriptions. Imported findings take precedence
  over the original worker error. If a worker exception lacks a specific
  diagnosis, the report uses the recorded step and available exit information.
  The dashboard reads saved results and never displays raw exception messages,
  browser identifiers or logs.
- The supervisor saves its requested scope in `campaign.json`. Before launch
  the report assumes all branches. Through breadth and branches, remaining
  work counts one visit per uncovered location with a provider left to try.
  Further failures can add visits. Through depth, it counts every unused
  listing. Locations out of alternatives stay visible in the totals.
- Challenge counts refer to the current or latest batch. A visit counts
  once even when the challenge changes or clears. The denominator includes
  observed pages in flight and excludes visits without page evidence.
  A timeout and a direct refusal are reported separately in the access log.
- The finish estimate uses observed visits per hour across batches, excluding
  gaps between batches. It needs at least ten visits and a minute of batch
  time. Estimates are approximate as the provider mix changes. They pause
  during provider holds, stops, audit problems or resource warnings. An active
  batch with no health report for 30 seconds triggers a warning. Times use
  Detroit local time.

### Stop and recover

`journalctl --user -u "$unit" -n 30` shows recent launches and failures.
`$root/campaign.json` records the current batch, plan digest, catalog
checkpoint, completed batches, outcomes and timing estimates. Each
`batch-NNNN` directory holds its frozen roster, scheduler state, alerts,
health summaries, audit, coverage and reports. Completed visits enter the
shared catalog together after the batch passes its final audit. The CSV
export is a snapshot. Generate a fresh export to include later batches.

By default the supervisor alternates between four and five concurrent jobs
with at most one per provider. It samples CPU and memory every half second
and records ten-second summaries including free disk. It caps new dispatch
at four jobs below 3,584 MiB available memory and at three
jobs below 2,560 MiB available memory. Below 1,536 MiB available memory
or 4,096 MiB free disk it waits for recovery. A stalled worker or an
accounting error triggers an alert and stops dispatch for review.

Use `touch "$root/STOP"` to stop new launches and drain active workers.
Allow the supervisor to finish saving results. After reviewing the stop,
remove only that marker and repeat the launch with the same database,
plan and root. The supervisor rechecks in-flight workers and their receipts.
An interruption after a database commit can replay the import without
duplicating dishes. Missing evidence, changed plans and inconsistent
checkpoint history stop the campaign. Investigate the affected batch before
restarting. Avoid deleting the state or switching to a fresh root mid-run.

An attended batch can automatically release a [headed challenge
timeout](menu-challenge-monitoring.md) after two clear readings of the
verified restaurant tab five seconds apart. Other manual provider holds
require an operator decision. To release a reviewed Toast incident, run
`.venv/bin/python "$runner" --root "$root" --resume-provider toast`.
The signal is specific to that incident. It takes effect on the next poll
and starts no workers itself. If the process exited because only held
providers remained, repeat the live launch after requesting the release.
Exit code 2 means review or an operator stop. The service will not restart it.
