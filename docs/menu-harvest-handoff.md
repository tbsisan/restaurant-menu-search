# Downriver menu harvest handoff

**December 19, 2026 · Detroit time · `doordash-harvest-hardening`**

**Resume here.** The December 16 midday run ended at 3:10 p.m. No scraper was running at handoff. The next useful step is a small, supervised pickup run that retests the repaired cases alongside fresh restaurants. Rebuild the roster for the actual day and time. Six of the twelve unsuccessful jobs still have listing holds. No later fleet run has validated the full set of fixes.

## Why we started collecting more menus

The [product idea](../brief.md) is to help someone find a particular dish nearby and buy it for pickup at a fair price. To compare what a restaurant charges on its direct ordering site with DoorDash, Uber Eats or Grubhub, we need the **same branch, dish, size, included choices and fulfillment mode**. A base price can omit a required protein or size charge. A matching dish name can describe a lunch portion on one site and dinner on another. Direct online prices are useful evidence, but they don't establish the in-store price.

We had already made price comparisons. The immediate research question was whether embeddings could fix mistakes or omissions in the hand-designed dish matcher. The proposal was to optimize assignments over both menus, allow unmatched dishes and send ambiguous cases for review. Reproducing the hand matcher's easy pairs tells us little about the hard ones.

Cheezy's medium pizzas exposed the problem with tuning on one restaurant. Similar names, missing descriptions, repeated promotional shelves and different offerings can all change the apparent nearest match. Category names can change, and one restaurant may completely reorganize its menu between providers. We left category penalties, centering and automatic acceptance thresholds open.

The local [11-restaurant pilot](../artifacts/menu-matcher/category-pilot/summary.md) compared 2,096 direct listings with 1,900 DoorDash listings, excluding Cheezy. On 79 provisionally identified hard pairs, the hand matcher's top five contained 75 expected counterparts, Qwen3-Embedding-8B's top five contained 74, and the union contained 78. The union allowed up to ten candidates. These numbers measure whether the expected dish was available for review, **not automatic match accuracy**. All 58 likely new different-name matches in a separate review came from just two restaurants.

That concentration prompted the switch to harvesting. We need broader cuisines, different layouts, and fresh paired menus with modifiers before deciding which matching approach generalizes. Keep dish identity and price comparability as separate review questions.

## How restaurants were selected

1. **Start with the physical branch.** The [queue planner](../external-data/scripts/plan_downriver_harvest_queue.py) uses the Downriver master registry, which links local place catalogs, Google ordering discovery and marketplace listings. Require a supported direct-ordering URL plus at least one usable Big Three URL for a ready pair. Check branch address, city and store ID before using a derived or redirected URL.
2. **Rank for useful comparisons.** The [December 15 queue snapshot](../external-data/derived-untracked/harvest-queues/downriver-direct-plus-big3-447/summary.md) had 447 candidate venues, 347 ready for paired work. Of those, five already had one side started and 342 were new on both sides. The remaining 100 needed a direct URL (68), a marketplace URL (8), or support for a direct platform (24). The later offline rebuild in [the project brief](../brief.md) found 359 ready. It did not rewrite the original queue. Within readiness groups the planner favors independents, first-party ordering, observed URLs, DoorDash detail coverage and more provider overlap. Closure conflicts lower priority.
3. **Use complementary cohorts.** [Wave 0](../external-data/derived-untracked/harvest-queues/wave0-quick-wins/summary.md) targeted the five quickest pairs — La Pita, Paradise Street Eats & Biryani, Avenue American Bistro, Malek Al-Kabob Taylor and Benito's Pizza. [Wave 1](../external-data/derived-untracked/harvest-queues/wave1-crown-jewels/summary.md) covered 36 independents with URLs for all three marketplaces. Primary direct channels were Toast (20), Clover (12) and BeyondMenu (4). La Pita and Paradise appear in both waves, giving 39 distinct venues across the two.
4. **Filter by actual service window and test value.** Of 49 breakfast-tagged candidates, seven appeared in Wave 1 and four had early listed openings. We ran Rocky's, Corner Brunch House, Great Commoner and AlTayeb. The [midday plan](../external-data/raw-untracked/midday-20261216/plan.md) later mixed nine venues new to the fleet with known cases. It put both Yoshi Grubhub retests and short lunch windows first, then covered different direct platforms and resumed partial menus. Held listings, suspect branch links and recently completed catalogs were excluded individually.

## Last completed run

One job meant one restaurant, provider and mode. The 71 jobs covered **22 restaurants**. Most workers discover inventory and then collect a sample of item details. Clover can collect its structured catalog in one job. A finished batch can leave many option trees pending.

| Provider | Finished | Unsuccessful | New item details |
| --- | ---: | ---: | ---: |
| DoorDash | 21 | 1 | 451 |
| Grubhub | 13 | 2 | 267 |
| Uber Eats | 14 | 4 | 250 |
| Toast | 7 | 2 | 163 |
| BeyondMenu | 3 | 0 | 108 |
| Clover | 1 | 3 | 95 |
| **Total** | **59** | **12** | **1,334** |

Only Spicy Bangkok Cafe's Clover job reported a complete artifact in this run. The 1,334 details count provider observations. Several can describe the same dish. Blue Agave's Uber Eats process exited zero with no new details and correctly counted as unsuccessful.

## Changes leading into the run

| What went wrong | What changed and what we know |
| --- | --- |
| Google discovery pulled unrelated links from page-wide HTML, including out-of-region DoorDash stores. | Restrict discovery to the matched ordering picker and organic results. Reject conflicting DoorDash identities. Old catalog links still need separate review. |
| DoorDash layout changes made rendered cards unreliable for inventory discovery. Promotional shelves can duplicate regular listings. | Prefer the structured store feed after store, menu, mode and coverage checks. Sample regular sections, retain shelf evidence and fall back to traversal if the feed fails validation. Seven Apollo and four Mosaic pickup examples matched 1,203 and 714 saved IDs respectively. |
| Grubhub controls appeared late, moved under dialogs, or reported delivery during a pickup transition. Virtualized cards could disappear as the browser tried to open them. | Wait for clear, stable controls, verify pickup against the restaurant response, and wait for a stable first item before clicking. The two Yoshi retests produced 19 and 9 new details. |
| A failed listing could pause a healthy profile. Some Uber Eats controls also differed by profile on the same proxy. | Separate listing holds from explicit profile or egress failures. Replace the two affected profiles on their existing routes. Verify browser location, English and Detroit time before navigation. The exact cause of the old profile behavior remains unknown. |
| Uber Eats pickup could be disabled during loading, obstructed by a dialog, or already selected. Some stores had multiple menus and only the first was scanned. | Allow up to 60 seconds for pickup readiness, verify selection separately after clicking, check whether a panel actually obstructs the control, and reconcile regular item IDs across declared menus. |

## December 16 failures and the next check for each

The job IDs below locate the original logs under `external-data/raw-untracked/midday-20261216/logs/`. **Held** refers to the shared scheduler state checked December 19. A hold applies to the listed provider and mode. It does not exclude that restaurant everywhere.

| Restaurant and provider | Evidence and motivation | Change or next check |
| --- | --- | --- |
| Fisherman's Net · Clover · `00baf23bb031` · **held** | 76 legacy cards had only 75 price elements. Waiting for equality consumed the full minute. | Permit the same-slug structured storefront when one merchant is identified. Require all card IDs including repeats to match. Offline replay reached the handoff at 15.9 seconds. Verify the live catalog and pickup proof next. |
| Oyaki To Go · Clover · `81fa050f3993` · **held** | 106 items were visible, services were disabled and a separate live check showed an explicit refusal during posted hours. | Record the visible merchant-bound banner, time and service hours. Replay classified the storefront as temporarily closed. Recheck availability on another day before inferring a provider change. |
| Blue Agave · Clover · `4bd3bfede00b` · **held** | Only one item and all services disabled. No confirmed banner in the original receipt. | Recheck the restaurant's current direct link, merchant identity and ordering notice. Disabled flags alone do not establish temporary closure. |
| Bowl Appetit · Toast · `507ca586f259` | The same-slug branded page had a fulfillment panel and item card but lacked the expected script marker. | Accept the narrowly verified HTTPS Toast-hosted redirect in both target verification and discovery. Replay passed. Confirm pickup and options live. |
| Modern Greek and Salad Bar · Toast · `0abe48d8538e` | Removing Google's `rwg_token` made an existing history appear to belong to another source. | Ignore only that field for source equivalence. Preserve original URLs, other parameters and mode. Verify an actual resume without resetting history. |
| Corner Brunch House · Uber Eats · `b6adc5aed380` · **held** | HTTP 504 opening the initial IP-check tab, before reaching Uber. A same-route retry opened in 2.5 seconds. | Retry that initial 504 once if no tab remains, then verify egress again. Target navigation and failed verification get no added retries. |
| Blue Agave · Uber Eats · `abbe77b2bcb1` | Three drinks exhausted the consecutive-failure limit. The catalog flagged 139 of 140 listings as customizable. The three live dialogs and item responses showed no choices. | An explicit false item flag and valid empty tree can override the catalog hint. Missing or malformed trees still fail. Replay kept 24 fajita choices and 18 taco choices. Verify the pending batch advances past beverages. |
| ZipSauce Burger · Uber Eats · `5cd756f71a57` | Pickup looked selectable but Delivery stayed selected. The separate pickup query said “Pickup not available” during open hours. | After a failed switch, allow one store-checked status query. Record the mode restriction without publishing prices. A pickup-only restriction does not establish a general closure. |
| Stardust Lounge · Uber Eats · `46c1f34973e4` · **held** | The first menu yielded 52 listings. Preparing to click Daily Entree scrolled the page and removed the dropdown before mouse-down. Doubling the wait to 60 seconds failed. | Follow the verified same-store menu link and recheck menu, mode and order time. The link opened in 3.2 seconds and showed five Alfredo listings. Validate both menus end to end. Its ordering refusal was separate from the navigation bug. |
| Oyaki To Go · Grubhub · `20ba6516d1b6` | A dialog blocked pickup and no usable radio appeared. The Clover result cannot explain Grubhub's UI. | Inspect the saved dialog and current controls. Distinguish a scheduling prompt, delivery-only listing and actual pause. Require restaurant-specific pickup acknowledgement. |
| Beirut Restaurant, Romulus · Grubhub · `4ed7bc64a8d2` · **held** | Traversal found 155 items in 15 sections, then stalled ten times without proving it reached the bottom. | Inspect the last scroll positions, mounted cards and possible overlays. Compare remaining category IDs with the candidate. Keep the candidate incomplete until coverage is proved. |
| Golconda Nawab’s · DoorDash · `f04b633e515e` | The local browser service returned HTTP 502 during page identity evaluation in the challenge wait. The log cannot establish a permanent block. | Inspect the tab and service timeline. Check whether the page settles in the same tab and distinguish a transient read failure from a persistent challenge. Reverify store identity before collecting anything. No DoorDash challenge change was made in this batch. |

### How to interpret availability

Discovery keeps evidence when it already visits an ordering link. No extra discovery visit is needed. During Uber Eats and Clover harvest, a general “not accepting orders” notice **during listed local hours** indicates `temporarily_closed` for that storefront at that time. Preserve the timestamp and source. Unknown or outside hours do not support that inference. Do not mark the physical restaurant permanently closed or assume it switched POS providers.

A verified pickup menu can remain readable during a pause. Keep that evidence and the availability observation separately. When a refusal prevents verification, skip the affected listing and mode for the current dispatch, leave the profile available and allow a later recheck. The changes did not rewrite historical holds or captures.

## Runbook for the next session

1. Read [AGENTS.md](../AGENTS.md), check `git status --short --branch` and inspect any staged changes. Use the current [mixed orchestrator](../external-data/scripts/orchestrate_menu_harvests.py). The old midday directory contains dated script copies, a Wednesday schedule, a specific service port and a one-pass wrapper. Build a fresh launch command for the current run.
2. Recheck today's hours, provider URLs and physical branches. Build a new dated allowlist. Prioritize the two Toast cases, Blue Agave on Uber Eats, then held Stardust, Fisherman's Net and Corner Brunch after reviewing those specific holds. Include fresh restaurants as controls. Verify the two Yoshi Toast links separately because one pointed at BBQ Central and the other used an item URL.
3. Inspect shared state before dispatch. It held **33 work entries, zero paused profiles and zero active jobs** at handoff. Check provider-side reports too. An old Clover failure receipt can recreate a hold. Preserve the original evidence and release only reviewed targets. Avoid a blanket reset.
4. Dry-run first. For a live run use official Camoufox with humanized input, the 12 pinned datacenter profiles, verified egress before target navigation, English, Detroit time and the nearby location policy. Never route a fleet job directly or fall back to residential. Avoid disrupting other browser work.
5. Keep pickup or the provider's equivalent takeout mode. Target 4 concurrent workers within 3–5, at most 2 per provider. Space launches on the same provider by at least 120 seconds. Cool down a restaurant/provider for 15 minutes and that combination on the same profile for 2 hours, with −20% to +50% jitter. Where supported, sample 18% of items, cap at 8 per section and revisit 15% for overlap.
6. The last plan used one attempt per allowlisted row, a 15-minute closing buffer and a review after ten jobs. Reassess these for the new window. Check actual detail gains, option completeness, verified modes, outstanding holds and usable direct/marketplace pairs. Stop repeating a failing provider path while investigating it.

## Validation, Git and deferred work

- **Validation.** At `b0f2ec4`, the combined matcher, discovery, storage and harvest checks passed 975 tests in a fresh checkout with 153 skips. With local replay files restored, 1,105 passed and 23 skipped. These runs cover the same suite. A new supervised run is still needed to assess reliability across venues.
- **Git.** The branch includes Google source filtering (`4794b50`), DoorDash queue identity checks (`ee99ae1`), Grubhub pickup and item opening (`a21db2f`) and independent merchant website verification (`ec98580`). Run `git log --reverse --oneline ec98580..b0f2ec4` to review the subsequent matcher, worker and scheduler commits. Local captures, profile settings and unrelated discovery edits are outside that series.
- **Matching.** Once more branches have paired options, build an independently labeled set across cuisines. Include hand-matcher errors, withheld matches and genuinely unmatched dishes. Compare candidate recall and full-menu assignments separately. For preliminary markup estimation, start with matching names and categories and inspect size and required-choice differences before reporting prices.
- **Promotions.** Coupon, discount and deal collection was deferred. Check the Big Three and direct storefronts for item, basket, membership and time restrictions. Keep advertised base prices separate from conditional offers.

## Local evidence

These paths are relative to the repository. Most run data and the policy log are local and may be absent from another checkout.

- [Midday roster and exclusions](../external-data/raw-untracked/midday-20261216/plan.md), [allowlist](../external-data/raw-untracked/midday-20261216/jobs.csv), [settings](../external-data/raw-untracked/midday-20261216/settings.json) and [Uber Eats investigation](../external-data/raw-untracked/midday-20261216/ue-check/findings.md).
- [Shared state](../external-data/raw-untracked/wave1-breakfast-20261215/state.json) spans multiple runs. Filter by the job's `done_file` directory, not just its date. From the repository root, `python3 external-data/raw-untracked/midday-20261216/summary.py` prints the saved run totals while its jobs remain in history.
- [Scraper policy review](../external-data/menu-scraping/scraper-policy-review.md) records measurements, chosen defaults and unresolved assumptions. [Matcher overview](../menu_matcher/README.md) describes the comparison workflow.
