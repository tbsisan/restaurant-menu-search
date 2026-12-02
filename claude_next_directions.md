# Restaurant Menu Search: Claude's next directions

Written December 1, 2026. These three add to the five in [next_directions.md](next_directions.md) and don't repeat any of them.

Autonomy assessed December 1, 2026, for the whole proposal. **4** means AI can finish and verify it after assignment. **3** means a bounded input, access requirement or sign-off. **2** means substantive human judgment. **1** means people or fieldwork supply the evidence.

## 1. Build a coverage and ordering-channel ledger for each restaurant in the pilot area

**What.** Make one row for each operating Downriver restaurant, starting with the Southgate cohort. Join the discovery catalog to everything known further down the pipeline: the ordering providers seen in Google's panel or on the restaurant's website, which providers have a saved menu capture, each capture's date and completeness, and how a diner can actually order. The ordering options are first-party online pickup, marketplace only, phone only or unknown. Coverage reports already exist for each provider; this step joins them at the restaurant level.

**Why.** Two of the brief's central claims are still unmeasured. One is coverage: "every restaurant that has a menu," which is "more than DoorDash." The tagline's 27% has no recorded source. The other is that a phone agent is worth having where online ordering is poor. The ledger shows how much of the area is searchable today, gives an honest "more than DoorDash" number, and counts the restaurants that take orders only by phone. That count is direct evidence for the open decision in [current_state.md](current_state.md) between direct ordering links and assisted pickup. It also turns each gap into a queue of restaurants to acquire.

**First moves.**
- Key the rows on catalog IDs using the address matching in `external-data/scripts/menu_target_identity.py`. Load the provider-discovery results and capture receipts into one table.
- Assign each restaurant its best menu source and ordering channel. Report counts for Southgate and for all of Downriver.
- Sort the restaurants that still lack a menu by how to get one: the official website or a PDF (extractors exist for both), Google Maps menu photos, or a photo bounty for diners. Trial the most promising route on ten of them.

**Autonomy 3/4 · One checkpoint.** An agent can join the saved evidence, classify channels, produce the counts and run a website or PDF trial. Have the user review borderline phone-only, unknown and operating-status calls once before the counts inform the choice between ordering links and assisted pickup.

## 2. Collect real "where can I get X?" requests as the search benchmark

**What.** Gather 100 to 200 real posts from Downriver and Metro Detroit subreddits, Facebook groups and similar threads where people ask where to find a food nearby. Code each post by what was actually asked for: a named dish, a dish with a constraint (spicy, gluten-free, cheap), an ingredient, a cuisine or a kind of restaurant. Then check how many the saved menus could answer.

**Why.** The core bet is that people crave specific dishes, not just cuisines, and the brief still lists the pilot's cuisine or segment as an open question. Real requests show how often people search dish-first, which dishes and constraints come up, and which cuisines dominate. That is evidence for choosing the cohort. The requests can also replace the synthetic queries in the [evaluation set](search-learning-for-restaurants.md#evaluation-set) with ones local people actually ask. The threads are the community channels the brief already plans to use for marketing, and each one comes with a request the product can answer.

**First moves.**
- Define the coding sheet (request type, dish, constraints, town, date, link) and collect the first 50 requests.
- Search the saved captures for each dish-level request and record a hit, partial hit or miss. Tag each miss as a coverage gap (no captured restaurant serves it) or a search gap (the item exists under a different wording).
- Add 20 representative requests to the evaluation set with judged expected results. Tally cuisine frequency for the cohort decision.

**Autonomy 3/4 · One checkpoint.** An agent can collect public posts, code them, check them against saved menus and draft expected results. The user must grant access to members-only Facebook groups and review the judged expected results once before they become the search benchmark.

## 3. Measure how fast Downriver menus actually change

**What.** Pick a fixed panel of about 30 restaurants across providers and cuisines. Recapture them through the proxied scheduler, daily for two weeks and then weekly for a month. Report what changed: items added, removed or hidden, price changes, and specials or time-of-day items that come and go.

**Why.** Stale menu data is the brief's first-listed risk. [details.md](details.md#menu-freshness-and-update-frequency) calls freshness manageable based on reasoning, not measurement. The MVP is meant to test whether menu data can stay accurate. A measured rate of change sets how often to recapture and what that costs, decides how fresh a result must be before search shows it without a caveat, and tests the brief's tentative claim that frequent scraping can catch specials. Eight providers already record their menu observations in a shared history. Inferring missing items and scheduling checkups are still deferred, and this panel supplies the data both need.

**First moves.**
- Choose the panel from restaurants with complete existing captures. Include some with lunch menus or daily specials.
- Write a diff report over the observation history that separates real menu changes from capture noise, such as incomplete captures, hidden items and "Most Ordered" shelves.
- After the run, produce a change-rate table by provider and type of change. Propose a refresh interval for each restaurant and the freshness wording diners will see.

**Autonomy 3/4 · One checkpoint.** An agent can choose the panel, run the proxied recaptures, separate real changes from capture noise and write the report. The user must approve the weeks-long recapture schedule and its proxy cost before it starts.
