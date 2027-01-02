# Idea: Restaurant Menu Search

## Current state

Downriver discovery, provider menu capture, and cross-source item matching are working tools. The diner-facing search and pickup flow are still proposed for a pilot. [Current state](current_state.md)

The discovery fleet checks listings in the saved Google Maps food-business catalog for ordering providers and records the evidence by Maps listing ID. It recognizes provider-hosted order links and ordering software on restaurant-owned websites. It counts provider subdomains together and retains each source’s checkout URL. [Discovery fleet](external-data/scripts/google_maps_provider_fleet.py) · [Provider website formats](docs/ordering-provider-formats.md)

Google Maps provider discovery is started on request. On December 29 the old user service was stopped and its automatic startup disabled. The December 6 plan has 2,039 results and one listing held for review. Its saved profile map covers ten of the twelve configured routes. Check that mapping before resuming the old plan.

A reusable marketplace browse-discovery framework now supports 11 platforms via official Camoufox network interception, non-reflowing scroll/tab-recycling hygiene, 30s Playwright IPC timeout recovery, and resumable checkpoints: DoorDash (with composable `--doordash-cuisines` `on-page`/`all`/`top:N`/`bottom:N` modes), Grubhub (delivery + split-pane pickup pass + count-sorted cuisines, skipping redundant `/lets-eat` homepage scrolling by default), Uber Eats (vertical-verified search + sidebar retail exclusion), Toast Local (`toast.app`), Slice, BeyondMenu, ActiveMenus (FiveStar Express & TakeoutStar, with same-origin Lightning API address/coordinate enrichment), Menufy (`order.menufy.com`), ChowNow, EatStreet, and Go Halal Food, complemented by city-page and brand-city scrapers for DoorDash SEO directories, Grubhub paginated `/dinner` city pages, Uber Eats `/pickup/<city>` pages, and Uber Eats `/brand-city/<city>/<brand>` delivery-branch pages. Inside the Downriver bounding box, completed runs captured 1,489 geo-anchored DoorDash across 10 anchors (92.3% Google Maps confirmed recall, 1,108/1,200, with ~100% live independent restaurant recall and remaining misses confined to multi-branch chain deduplication, plus 116 SEO-only IDs without coordinates), 1,253 Uber Eats across 5 browse anchors plus 23 `/pickup` municipalities and `/brand-city` sweeps (97.5% Google Maps confirmed recall, 709/727, effectively saturated), 819 Grubhub across 11 anchors plus `/dinner` city pages (90.0% Google Maps confirmed recall, 638/709 within 0.15 mi; 90.1%, 639/709 with one exact-address 0.225 mi pin offset), 224 Toast Local (7-anchor saturated union, 93.2% Maps recall, 136/146), plus 7 newly saturated smaller platforms — 61 ActiveMenus/FiveStar (46/50 exact-address Maps recall), 39 Slice (6 anchors, 33/33 Maps recall), 18 Menufy (6 anchors, 16/16 Maps recall), 17 BeyondMenu (6 anchors, 14/19 Maps recall), 9 ChowNow (6 anchors, 5/6 Maps recall), 6 EatStreet (Detroit locale), and 2 Go Halal Food (2/2 Maps recall) — visualized in an 11-platform interactive MapLibre coverage map (reducing non-DTW Overture gaps from 198 DoorDash-only to 142 across all 11 platforms, with food-adjacent excluded stores flagged as provisional `hybrid_food_counter_candidate` rows in `*-all-stores.jsonl` for cross-source reconciliation). [Marketplace discovery](external-data/scripts/scrape_marketplace_discovery.py) · [Discovery adapters](external-data/scripts/marketplace_discovery/) · [Uber Eats pickup cities](external-data/scripts/scrape_ubereats_pickup_cities.py) · [Uber Eats brand-city](external-data/scripts/scrape_ubereats_brand_cities.py) · [Coverage map builder](external-data/scripts/build_downriver_coverage_map.py)

We paused targeted Maps sweeps to check what Foursquare could add. Check candidates against our Google Maps, OpenStreetMap, and Overture catalogs before counting them as fresh finds. The Foursquare catalog now includes Shatila Bakery in Dearborn and Mama Lade Bakery in Flat Rock. A November 26 recheck of 59 unresolved listings found one permanent closure. The other 58 still have unknown status. [Foursquare catalog](external-data/derived/downriver-foursquare-food-businesses.jsonl) · [Recheck results](artifacts/provider-discovery-foursquare-overture-unmatched-100-20261125/unresolved-recheck-20261126/results.md)

The offline branch matcher estimates whether two listings from Google Maps, Foursquare, Overture, or OpenStreetMap describe the same physical location. For exact names it reports what the name alone establishes and what the distance between pins adds. The saved discovery-queue comparison currently covers Overture and OpenStreetMap. [Branch matching](external-data/branch-matching/README.md) · [Opening-hours audit](external-data/branch-matching/opening-hours-audit.md)

The [Downriver Master Restaurant Registry](external-data/scripts/master_registry/README.md) combines four spatial catalogs and 11 marketplace platforms. The December 29 offline rebuild matched 5,008 observations from provider discovery and branch reviews to 2,456 of 7,229 venues. Of the 2,154 venues with identified online ordering, 587 have direct providers. Another 415 Google restaurant listings have no accepted ordering channel. The JSONL keeps source dates, methods and review reasons. After resolving a duplicate Prime Eats record and flagging its old Grubhub listing, the 13-provider menu plan has 4,093 provider links across 2,015 candidate locations. Of those, 1,862 appear in the original Christmas estimate of 2,365 records, which counted Prime Eats twice. These counts reflect saved links, including URLs reconstructed from store IDs. They still need live validation.

Passing `shared_phone_uniqueness` to the OpenRouter System-One decision models lifts both `perplexity/pplx-decider-v1.3:free` (`$0.00`, Brier `0.00048`) and `liquid/d1.3-ultra` (`$0.0049`, Brier `0.00240`) to 100.0% accuracy (155/155, 0 false positives) on the offline branch-matching benchmark versus 95.5% for the classical baseline alone; running the cached 3-model panel (adding `typesafe/jev-1.14` as a guard voice) across all 960 live v2 ambiguous pairs (`2,880/2,880 ok`, `$0.070`) merged 400 duplicate splits, dismissed 55 clear non-matches, and cut the human review queue from 960 to 460 under hard structural vetoes. [Master registry builder](external-data/scripts/build_downriver_master_registry.py) · [Master registry package](external-data/scripts/master_registry/) · [Decision model benchmark](external-data/scripts/benchmark_branch_decision_models.py)

Menu harvests and parsers now support content-addressed `option_groups_table` deduplication across DoorDash (raw harvests, `.parsed.json`, and size normalization — semantic dedup cutting large captures 17x–72x, e.g. `50.38 MB` to `715 KB` with 0/598 parser mismatches, while leaving existing `.json` files untouched on disk), Toast, Grubhub checkpoints, Uber Eats (exact lossless recursive interning), and `menu_matcher`. The offline harvest queue planner checks saved pickup and delivery captures separately. Google discovery now uses ordering pickers and organic result cards, excluding image credits. The planner rejects DoorDash URLs that conflict with the registry store ID. A December 15 offline rebuild of the 447 paired candidates found 359 ready to schedule, 61 missing a direct URL, 3 missing a marketplace URL and 24 on unsupported direct platforms. All 17 previously conflicting DoorDash links matched their registry IDs in the rebuild. Earlier queue files retain their original URLs. [Option-group storage](external-data/scripts/menu_options_storage.py) · [Harvest queue planner](external-data/scripts/plan_downriver_harvest_queue.py)

The December 16 pickup run covered 22 restaurants (59/71 jobs succeeded, +1,334 item details) and led to DoorDash structured-menu verification, storefront-vs-profile failure separation, per-provider orchestrator scan caching, Toast GraphQL duplicate-reference/omitted-`h3` DOM heading fixes, and `finish_tail=5` proportional tail absorption. A follow-up December 19–21 supervised harvest sprint across 33 Downriver venues (26 Wave 1 venues + 7 cuisine-expansion venues for breakfast, coney, diner, coffee, seafood, and BBQ) completed **33/33 paired venues** (31 verified direct POS + Big-3 including Maruu Cafe Clover pickup after fixing `camoufox-rest` inner-scroller wheel positioning, plus 2 explicit Clover `--order-mode catalog_only` captures with `ordering_availability` flux tracking for offline storefronts `The Fisherman's Net` and `nu wayz fish & chicken`). Six additional direct providers were promoted to fleet readiness with proportional sampling, `option_groups_table` deduplication, and `menu_matcher`-ready parsing: single-shot `square`, `chownow`, and `cashapp` (live-tested on `Pink Garlic`, `Malek Al-Kabob Taylor`, and `Bangin Burger`) plus multi-pass `activemenus`, `slice`, and `hungerrush`. To prevent multi-pass scrapes from silently dropping Breakfast, Lunch, Happy Hour, or day-of-week specials across daypart transitions—and to support 24/7 after-hours/closed-store harvesting—a shared slice-ledger merger and active Big-3 daypart + closed-store capture pipeline now unifies Grubhub (`hideUnavailableMenuItems=false` single-pass full catalog plus closed-store Preorder and closed-no-preorder verified-request / 0-card API fallback), Uber Eats (`store.hours`-driven scheduled `getStoreV1`/`getMenuItemV1` sweeps plus closed-store scheduled pickup fallback), and DoorDash (`menuBook.menuList` traversal plus 8-window canonical scheduled-URL Flight probes with a Tier-A cross-provider no-dayparting short-circuit and 14d/30d recheck TTLs). By December 22, the full 33-venue Matcher Pack reached 100% completion across all reachable pickup menus and dayparts (`116/116` active pickup captures: `33/33` DoorDash across all canonical windows with `0` deferred/errors, `23/23` active Grubhub `full_catalog`, `29/29` active Uber Eats with `0` missing `store.hours` windows, `18/18` Toast, `5/5` BeyondMenu, and `8/10` Clover pickup plus `2` daytime-verified `catalog_only` storefronts). [Menu harvest handoff and retest plan](docs/menu-harvest-handoff.md) · [Daypart merger](external-data/scripts/menu_daypart_merge.py) · [Daypart policy](external-data/scripts/menu_daypart_policy.py)

[Menu captures](docs/menu-ratings.md) retain restaurant ratings on DoorDash, Uber Eats, Grubhub, Slice and BeyondMenu. Toast uses its discovery catalog by branch GUID. Slice honors withheld scores, and Menufy approval percentages stay separate from Google stars. DoorDash and Uber Eats preserve dish approval even when option pages are skipped. Popularity badges and ranks are separate signals.

The [shallow pickup pilot](docs/shallow-menu-pilot.md) validated menus at all 50 locations on December 29. The scraper verified 45 pickup menus, including Prime Eats Food Truck on Uber Eats in place of its missing Grubhub listing. Four Clover stores and one BeyondMenu store displayed menus with online ordering disabled. Their 489 distinct items are marked unavailable within the total of 5,181 store-specific item IDs.

After the December 29 [150-branch run and follow-up checks](docs/shallow-menu-pilot.md#december-30-results), the search export contains 13,082 dish rows from 129 branches. The scraper verified 111 complete pickup menus. Another 17 branches supplied catalogs without verified pickup, and JP’s Trolley Stop supplied 182 flagged rows from a partial pickup menu. The remaining 21 branches have no searchable rows in this sample.

The [shallow production catalog](docs/shallow-campaign.md) combines the pilots, six production batches and nine verified December 31 rechecks in SQLite. As of January 1, 2027, it contains 107,875 searchable menu rows from 1,143 locations. These include 1,040 complete pickup menus, 82 catalogs without verified pickup and 21 partial menus. The original failed visits remain in the batch history. The December 30 offline plan schedules 1,342 initial visits, another 465 branches of chains, then 1,855 additional provider listings. The plan excludes the sealed test set and reserves each listing for one branch.

Batch 3 completed 236 of 325 planned visits and added 13,987 rows from 171 locations. The laptop went to sleep before the launch cutoff. Recovery imported both outstanding worker results after it woke. Batch 4 visited the remaining 78 DoorDash and 11 Uber Eats listings and added 4,072 rows from 63 locations. Together the batches visited all 325 planned listings exactly once and saved searchable menus for 234 locations.

Unattended Batch 5 made 151 visits to 149 of 300 locations, adding 14,197 searchable rows from 112 locations. Of 31 listings revisited after earlier security timeouts, 24 supplied searchable menus. Mati’s Deli and EGG BAR returned verified pickup menus. Latitudes in Wyandotte still lacked a complete Toast catalog and verified pickup.

DoorDash and Uber Eats each paused after two consecutive security timeouts on different profiles. Batch 5 left 121 DoorDash and 30 Uber Eats locations unvisited, including 41 retries from earlier batches. Five additional listings visited in Batch 5 qualified for a security retry.

Attended Batch 6 resumed both providers and visited all 151 outstanding listings, the five security retries and 177 new locations on four other providers. The 337 visits included four retries within the batch. Of 333 locations, 260 supplied 24,068 searchable rows, 21 showed ordering unavailable and 52 remained unresolved. Setup 18 remains paused for Grubhub only. No further region errors appeared in the next 83 Grubhub visits. Batch 7 will retry all six Grubhub listings that showed a region restriction on setup 18 in Batches 5 and 6. Search the dashboard for [Dialog needs review](docs/shallow-campaign.md#dialog-review) to inspect seven Batch 6 failures with visible dialogs.

Shallow visits can now keep [delivery menus](docs/shallow-campaign.md#delivery-menus-in-search) for search when Grubhub explicitly offers delivery only or Uber Eats shows “Too far to deliver” without pickup. These catalogs label delivery prices separately and skip pickup calendars. Batch 7 has one validation visit queued for Wing Fever in Trenton and one for Sunnyside in Flat Rock. The registry also records the permanent closure of Ben’s Soft Pretzels on Pardee Road in Taylor.

The supervisor interleaves [security timeout retries](docs/shallow-campaign.md#security-check-timeouts) with other visits in the active batch. An [empty DoorDash menu](docs/shallow-campaign.md#empty-doordash-menus) that stalls again after a verified refresh gets one return visit. Pending retries survive a batch cutoff. The January 1 review held Vyyybe Bistro for reopening review and confirmed permanent closures at New York Platter, $1 Hamburgers, the Romulus Big Boy, Eddy’s Family Dining in Garden City and Nautilus Sub & Pizza Shop in Westland.

[Prepared menu reviews](docs/shallow-campaign.md#stores-without-an-online-prepared-menu) keep stores with retail-only online listings in discovery while holding them out of menu collection. Ecorse Mini Mart, Sip Sip Liquor Shop and Smokey’s have branch holds. At Cosmo’s Liquor only the two retail storefronts are on hold, so Cosmos Market Kitchen remains eligible on DoorDash. A quarterly reminder prompts a fresh check of the held listings.

[Clover fixed-price variants](docs/shallow-campaign.md#clover-fixed-price-variants) retain separate item IDs and prices for sizes already named on the menu. Batch 7 saved all 33 entries at Tiliani in Dearborn. Clover's notice about immediate ordering offered scheduled pickup, which the scraper verified for 5 p.m. on January 2.

[Grubhub inventory checks](docs/shallow-campaign.md#grubhub-inventory-checks) allow extra scrolling for long menus, flag large retail inventories and record explicit closure or preorder notices. The catalog uses verified pickup prices for the 49 affected rows at Woodhaven Starbucks. A returning address prompt stopped five visits in Batch 2. If Grubhub changes branches or drops pickup during a shallow menu scroll, the worker can restart once with a fresh pickup catalog. It tries the location picker and a nearby public address for redirects. If the wrong branch persists and the requested store is missing from the picker or no picker appears, it can try one fresh signed-out session on the same proxy. Recovery requires a new pickup request for the original store. A conflicting delivery price after recovery stops the visit.

On an initial [Grubhub redirect](docs/shallow-campaign.md#grubhub-control-retries), the worker can accept delivery to uncover the location picker. It reselects pickup at the requested branch when offered. Only that branch's own delivery-only notice and a fresh matching delivery request qualify for a separate delivery catalog.

The [campaign supervisor](docs/shallow-campaign.md#supervise-a-campaign) runs in batches of up to 300 locations by default. It preserves provider-specific spacing, job limits, the final batch number and optional launch deadlines across service restarts. Attended runs can open headed reviews while enforcing a launch cutoff. It imports each audited batch into SQLite, tries unused providers for missing menus and preserves provider holds across restarts. The [local dashboard and terminal report](docs/shallow-campaign.md#check-progress) show holds, menu coverage and estimated finish time. Failure descriptions distinguish explicit ordering restrictions from technical problems. The dashboard also shows supporting evidence such as wait times and menu counts. The first live batch stopped after 252 visits. After offline recovery, 181 of those locations have searchable menus. The second batch completed all 220 visits unattended and added 168 locations, including 26 of 37 tried on another provider. If Grubhub ordering controls fail to load, a shallow pickup visit can refresh once. A second qualifying timeout allows [one retry in a later batch](docs/shallow-campaign.md#grubhub-control-retries).

The [menu challenge monitor](docs/menu-challenge-monitoring.md) records visits and access checks on six providers. During attended runs an unresolved challenge pauses new work for that provider for three minutes. If the next visible check also stalls, the provider pauses for review. During an attended shallow batch, the supervisor checks the retained tab every five seconds and resumes after two clear readings of the expected restaurant menu. Explicit refusals and rate limits still require manual review. An [unattended batch](docs/shallow-campaign.md#unattended-batch) has a fixed launch cutoff and opens no visible windows. It pauses the affected profile for that provider and escalates to a provider pause after two consecutive unresolved challenges on different profiles. The [December 29 pilot](docs/menu-challenge-pilot.md) accounted for all 25 visits and validated 21 menus. The detector caught a DoorDash challenge and missed an Uber Eats redirect. Batch 2 recorded four Uber Eats security timeouts and 15 separate HTTP failures while reading store data. An independent Burger King check returned HTTP 403 while the page showed pickup. The original HTTP codes were lost. All 15 later rechecks returned HTTP 200 on the first read, and all eight that collected complete menus passed the final read too. Future visits record the HTTP status when available.

The [shallow Clover reader](external-data/scripts/shallow_clover.py) prefers the modern storefront. If that host fails, it can save a legacy menu only when the restaurant explicitly disables online ordering. The fallback recovered 39 items at Simit House. Their pricing types remain unknown.

[Standalone pickup checks](docs/pickup-lookahead.md) read dated ordering availability on DoorDash, Grubhub, Clover, Toast and Uber Eats without harvesting menus. Shallow campaigns can also [save pickup calendars](docs/shallow-campaign.md#dated-pickup-calendars) with `--lookahead` on DoorDash, Uber Eats, Toast and Grubhub. Pickup times alone cannot confirm restaurant opening hours.

The dish matcher proposes links between menus from the same restaurant location. Two pairs have confirmed dish identities, and both still need a judgment on whether their portions and included options make the prices comparable. Label more pairs in the [local review sheet](menu_matcher/evaluation/ground_truth_review_v1.html) before tuning the matcher or relying on its price comparisons.

## Core

### Mission
Likely: Make it easier for people to find and buy the exact dish they are craving from nearby restaurants without being forced through fragmented restaurant websites, delivery-app markups, or generic cuisine search.

### One-liner
A dish-level local menu search engine where users search for specific foods nearby, choose a matching restaurant result, and have an AI phone agent place a pickup order at normal in-store prices.

### What value does this create?
Likely: The product removes the friction of hunting across many restaurant menus when the user wants a specific dish, not just a cuisine or restaurant.

Likely: It could help users avoid delivery-app price inflation by placing pickup orders through normal restaurant ordering channels.

Likely: we can literally have every restaurant that has a menu (more than doordash!), and there could be ways to even get ones that don't. (Offer a bonus for one of our users to photograph a menu.)

Tentative: We can be better about restaurant specials if we scrape frequently enough.

Tentative: Reduces "pickup surprises" (out of an item) because it can be handled over the phone.

Tentative: It creates value for restaurants by not taking a percentage cut (restaurants might love us!).

### Target user
Likely first users:
- People who know the specific dish they want and are flexible about which nearby restaurant makes it
- Price-sensitive users who want pickup rather than delivery-app markups
- Picky eaters looking for a particular item, ingredient, or preparation across nearby menus
- Early on: Local users supporting a local entrepreneur (local subreddits and facebook groups.
- Techy People that like a more powerful search interface
- People with phone phobia, hearing or speaking difficulties
- People that think it's unfair that the other apps take such a huge cut from the restaurant
- Early adopter types

### Proposed solution
A local search interface indexes nearby restaurant menus at the dish level. The user enters a dish query, sees matching menu items from nearby restaurants, selects one, and triggers an AI phone agent that calls the restaurant to place a pickup order at the restaurant's normal in-store price.

Diner search should narrow by location and search dish names and descriptions, including ingredients. Show a fast first set of results and let a more typo-tolerant pass refine it. This search design is still proposed. [Search design and evaluation plan](search-learning-for-restaurants.md)

### Business model hypothesis
Tentative: 
- Freemium model: 3 free orders a month, then require subscription
- Restaurants can pay to promote their dishes to the top, or users can (boost your fave restaurant!)
- Small upcharge (doesn't make sense unless we're doing ~1000 orders a month). Note: removes our "same price as the restaurant" marketing angle
- Users can tip us
- Delivery upcharge
- App costs $5 (one time)

Likely near-term reality: The business model should probably stay secondary to proving the core loop first: users actually want dish-level search, menu data can stay accurate enough, and the ordering flow is reliable enough to trust.

Open issue: If the main user value is avoiding delivery-app markup, the revenue model must avoid recreating the same economic downside that makes users want to bypass those apps in the first place.

### Potential moat / defensibility
Likely early moat: We're tiny and under the radar

Tentative: 
- Incumbent inertia: The main players don't want to radically change their purchase flow and interface. 
- Stay smallish enough to ignore. Even getting 1% of the market is still a lot.
- The big players like their cash cow -- switching to this system turns off most of it (we will admittedly be less profitable overall).

Potential stronger moat over time: 
- proprietary feedback loops about menu accuracy and fulfillment reliability 
- Strong "Pro mom and pop" brand and user habit

### Marketing ideas
- **Status:** Open
- Food influencers can say how much they love ordering on the app
- Put local food influencer ratings on dishes they've tried and promote their channels on dish search results
- downriver facebook and reddit communities
- Audience/channel ideas: Southgate/Metro Detroit pickup customers, food explorers, price-sensitive diners, local restaurant groups, and social posts around specific dish cravings.
- Messaging angles: find the exact dish nearby, avoid delivery-app markups, order from more restaurants than delivery apps cover, and discover local menu items hidden inside PDFs/images.
- Lead customer-facing copy with the benefits diners see, including dish discovery, price, and pickup.
- Launch/distribution experiments: small local dish-search demos, "where can I get X nearby?" posts, and comparison examples showing restaurant-menu prices versus delivery-app prices.
- Local "guy" takes on DoorDash
- when people search "doordash fees" or "reduce doordash fees", we could put up an add
- go on gig economy forums or social sites
- market to niche communities like spice-heads, give them a special "spice search" or spice explorer. For beer lovers give them beer histograms. Wild mushrooms/truffle. Also gluten-free, keto, halal. Calculate estimated macro nutrients. Happy hours & good values, eating challenges. Most kid options. Refreshers. See niche-food-communities.md and niche-food-community-marketing.md
- When doing passes over all the restaurants ask if anything may be instagrammable (see instagrammable-food-moments.md and
- Menu audits or health check (check for consistency / anomalies), also dish suggestions
- Track evidence-backed menu errors and cleanup opportunities in `menu-quality/issues.json`. Use specific, verified findings as a useful introduction when marketing other services to restaurants. First example: Avenue American Bistro lists Buttermilk Ranch twice under Sauces on Toast, confirmed by user inspection. Keep suspected issues, confirmed observations, owner-confirmed errors, and outreach status distinct.
- The [menu issue register](menu-quality/issues.json) is in use. Restaurant outreach based on those findings is still a proposal.
- Restaurant intelligence / find the differentiator. Describe where the restaurant sits in niche
- Cost per inch or sq. in.
- try to get doordash related ratings off restaurant pages
- i want to get menu intelligence for suggesting menu improvements

### Tag lines
- Search every local menu down to the single ingredient
- Skip the %30 doordash tax. The pay more for everything appa
- Zero commissions. 100% local community support.
- what are you craving?
- Find what you crave.
- The dish-level search engine for local food
- All nearby restaurants searched deep-menu technology
- every menu indexed. Even offline "dark menus" are scanned for unparalleled options.
- True pricing. No markups
- Every restaurant (27% more than doordash) You're missing some good spots.
- Cheaper prices (up to 30% cheaper than doordash)
- Powerful natural-language search over menu ingredients, dietary restrictions, and more.

---

## Shape

### MVP
A small-city or neighborhood pilot that:
1. Indexes menus for a limited set of nearby restaurants.
2. Supports search for exact or fuzzy dish names.
3. Shows dish, restaurant, price if available, store and dish-level ratings, distance, and source confidence.
4. Lets the user request a pickup order.
5. Uses a human-in-the-loop or constrained AI phone agent to place the order and confirm pickup details.

The MVP should test whether users actually search by dish often enough, whether menu data can stay accurate, and whether phone ordering through an agent works reliably.

For comparisons, match the location, dish and portion, fulfillment mode, currency, and price basis. Identify whether a figure is a base price or includes selected options, and keep promotions separate. Show dish ratings only where there is item-level evidence. Restaurant ratings and popularity badges can be useful with their own labels. [Price comparison methodology](external-data/menu-scraping/price-comparison-methodology.md)

### Weird angle
The weird edge is not just "restaurant search"; it is search-first ordering at the dish level plus an AI phone agent that bypasses marketplace ordering rails and tries to preserve normal in-store prices. The user does not start with a restaurant brand. They start with a craving: "who nearby has this dish?"

### Variants, offshoots, and complementary products
- Cuisine coverage viewer: map cities or neighborhoods with relatively few restaurants serving a selected cuisine, alongside population, restaurant counts per capita, and distance or travel time to nearby options. Start with Downriver and assess the coverage and cuisine classifications in the broader national restaurant data before expanding. Demographic data can provide context. A later model could identify promising areas using additional demand and restaurant-outcome evidence, with uncertainty and data gaps visible in the viewer.
- Dish finder only: search nearby menus for specific dishes, then hand off to the restaurant's existing ordering method.
- Pickup concierge: search plus AI/human phone ordering for restaurants without online ordering.
- Price-aware anti-markup tool: compare delivery-app-style ordering against direct pickup prices, if price data can be obtained accurately.
- Include owner profile to make the transaction more personal
- Try to get restaurants to do dynamic pricing based on their foot traffic
- Gluten free finder
- Handicap access site
- Soup daddy, soup of the day listings
- Daily specials
- Instagrammability / thumb stoppers / feed worthy
- menu audits

---

## Tensions

### Risks
- Menu data may be stale, incomplete, or inconsistent
- AI phone ordering may fail in noisy, ambiguous, high-variation restaurant calls, especially around modifications, availability, timing, and payment.
- Restaurants or users may object to automated phone agents, especially if calls are poor quality or create operational burden.
- "Normal in-store prices" may be hard to guarantee without live confirmation and could vary by channel, time, or menu source.
- Users interested in the "cheapest prices" might not be willing to pay extra for an app.
- Ordering multiple items is weird. For dish results ther should be a button to order, and a button to add to cart. When an item is in the cart we maybe switch to "restaurant mode". Or to be creative there could be some sort of "search on route" where dishes along the drive route are shown.
- Some states have laws against 3rd-party delivery apps doing orders without the restaurants consent, and some of these laws apply to pickup orders as well. So we will have to figure out how to contact restaurant owners or get there attention. maybe with a ditch doordash campaign, or perhaps getting on google "order online" button, but that will be hard without any way to do orders.

### Open questions
- What happens if the dish is unavailable, the menu price differs, or the restaurant refuses AI-agent orders?
- Which initial cuisine type, or user segment is most promising for a pilot?
- Is the strongest wedge search/discovery, price savings, pickup convenience, or restaurant access where online ordering is poor?

---

## Current thesis
This may be worth pursuing because it starts from a concrete user behavior: craving a specific dish and wanting to compare nearby offerings. The interesting twist is combining dish-level search with an AI phone ordering agent to access normal restaurant pickup prices instead of defaulting to delivery-app marketplaces. The biggest uncertainties are practical rather than conceptual: menu freshness, phone-order reliability, restaurant tolerance, business model, and whether enough users have this dish-first search habit to support a product.

## Technical follow-ups

- **Browser profiles, deferred (2026-11-28).** Trace which launchers create
  fresh profiles, which reuse existing ones, and where each keeps state. Record
  a profile ID, owning run, creation time, last launch or reuse, and disk usage.
  Use that inventory to distinguish disposable caches from session state before
  deciding what to retain. The audit found 253 saved profiles occupying about
  29.3 GiB, with some runs containing profiles last used on different dates.
  The largest components were the HTTP cache (11.7 GiB), uBlock Origin's
  IndexedDB storage (8.6 GiB), and Firefox's startup cache (5.3 GiB).
- **Shared browser shutdown, open.** The Maps workers have a bounded shutdown watchdog and owned-process cleanup. The shared REST provider workers still need progress monitoring and a way for the service to reclaim only the tabs owned by a stopped worker. Worker heartbeats and job leases are the proposed design. [Lifecycle findings](communication.md#codex-response-to-shared-orchestrator-follow-up)
