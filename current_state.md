# Restaurant Menu Search current state

## Built and usable

- **Discovery.** Start with the saved Downriver Maps audit and the local Foursquare recheck. Overture supplements the OpenStreetMap pool, and higher-zoom and keyword sweeps found additional listings. [Maps audit](maps-discovery-progress.md) · [Local closure recheck](artifacts/provider-discovery-foursquare-overture-unmatched-100-20261125/unresolved-recheck-20261126/results.md)
- **Menu capture.** The shared scheduler defaults to DoorDash, Toast, Grubhub, Uber Eats, Clover, and BeyondMenu. Opt-in adapters have provider-specific limits. SpotOn’s November 17 validation used saved receipts to resume a bounded item sample. [Scheduler](external-data/scripts/orchestrate_menu_harvests.py) · [SpotOn validation](external-data/menu-scraping/spoton-lifecycle-step7-20261117.md)
- **Item matching.** The prototype compares menus for the same restaurant location. The local review sheet shows competing pairs and price evidence. Its draft has two owner-confirmed labels. The menu issue register is in use. Outreach, diner search, and assisted pickup remain proposed. [Local review sheet](menu_matcher/evaluation/ground_truth_review_v1.html) · [Menu issue register](menu-quality/issues.json)

## Verification

- **November 19, 2026.** The Maps sweep audited all 1,323 planned areas, with 2,086 distinct listings and 1,620 restaurant-category listings inside the boundary. All owned browsers exited.
- **November 26.** The closure recheck covered 59 listings and found one permanent closure. Fifty-eight remained unresolved.
- **November 28.** The staged checkout passed 667 offline tests. Shared REST job shutdown remains open, and profile inventory is deferred. [Technical follow-ups](brief.md#technical-follow-ups)

## Next decision

Pick a small Downriver cohort and decide between search with direct ordering links and an assisted pickup option. For the price comparison in that pilot, label saved accepted, rejected, and ambiguous pairs with known fulfillment before tuning thresholds. [Matcher review](menu_matcher/README.md#human-review)
