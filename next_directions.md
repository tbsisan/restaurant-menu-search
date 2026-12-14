# Restaurant Menu Search — Potential next directions

Reviewed November 30, 2026. The project agent recommended starting with the first idea.

Autonomy assessed December 1, 2026, for the whole proposal. **4** means AI can finish and verify it after assignment. **3** means a bounded input, access requirement or sign-off. **2** means substantive human judgment. **1** means people or fieldwork supply the evidence.

Combined autonomy scores are equally weighted averages out of 4. Scores in parentheses are in Codex, Claude, Antigravity order. The explanation below each score is from Codex.

## 1. Try a ten-restaurant Southgate dish finder

*Pilot with users*

Use saved menus to build a local search page that shows the dish, restaurant, source date, and direct pickup link where available. Ask five local diners to try a craving of their own and record whether they find something they would order. This tests the main product idea before investing in phone ordering.

**Autonomy 1.00/4 (1, 1, 1).** The local search prototype is AI-buildable. Five diners must try their own cravings and say what they would order to complete the product test.

Sources · [details.md](details.md) · [search-learning-for-restaurants.md](search-learning-for-restaurants.md) · [current_state.md](current_state.md)

## 2. Decide which price comparisons diners can trust

*Evaluate*

Label the matcher’s 20 focused review cases separately for dish identity and comparable price. Record whether portion, included sides, and pickup or delivery mode are known. Produce a short table of examples safe to display, examples to withhold, and the reason for each decision. Today only two cases have confirmed identities, and both price judgments are open.

**Autonomy 2.00/4 (2, 2, 2).** The agent can assemble side-by-side evidence. Judgments about equivalent portions, sides and fulfillment mode need human review before presenting a price claim.

Sources · [ground_truth_draft_v1.json](menu_matcher/evaluation/ground_truth_draft_v1.json) · [README.md](menu_matcher/README.md) · [price-comparison-methodology.md](external-data/menu-scraping/price-comparison-methodology.md)

## 3. Check what Foursquare adds to discovery

*Research*

Review a random ten of the 58 unresolved listings using saved evidence and the Google Maps, OpenStreetMap, and Overture catalogs. Count genuinely new operating businesses, duplicates, closures, and cases still unclear. Compare that yield with the effort spent before choosing another batch.

**Autonomy 3.67/4 (3, 4, 4).** Saved evidence is enough to classify clear matches and mark unknowns. Have a reviewer check borderline operating-status or duplicate decisions before estimating yield.

Sources · [results.md](artifacts/provider-discovery-foursquare-overture-unmatched-100-20261125/unresolved-recheck-20261126/results.md) · [downriver-foursquare-food-businesses.jsonl](external-data/derived/downriver-foursquare-food-businesses.jsonl)

## 4. Rehearse five assisted pickup orders

*Research*

Run five mock orders against saved menus, covering a straightforward order, a modifier, a sold-out dish, a changed price, and a restaurant declining the order. Record when the diner must approve a change and how long each interruption takes. Use the result to choose which cases a human could supervise in a pilot.

**Autonomy 1.33/4 (2, 1, 1).** An agent can script all five cases. Measuring real interruption time and deciding which cases an operator can supervise require a human rehearsal.

Sources · [details.md](details.md) · [brief.md](brief.md)

## 5. Prototype a restaurant-facing menu audit

*Build*

Turn one recorded issue into a one-page sample for its restaurant. The duplicate Buttermilk Ranch listing is a concrete starting point. Show the evidence, explain what a diner sees, and ask whether the duplication is intentional. This makes the proposed service tangible while preserving the distinction between an observed listing and a confirmed error.

**Autonomy 3.00/4 (3, 3, 3).** The agent can draft the sample audit from the register. Restaurant intent needs confirmation from the merchant and outreach requires your say-so.

Sources · [issues.json](menu-quality/issues.json) · [brief.md](brief.md)
