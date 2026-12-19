# Menu item matcher

First working implementation for linking two source menus at one confirmed restaurant location. It produces explainable proposed links, review candidates and unmatched records. It does not modify source captures. `accepted` is a policy decision, not a human-verified label.

Run from the repository root:

```sh
python3 -m menu_matcher \
  external-data/menu-scraping/toast_spike/brome-modern-eatery-raw.json \
  external-data/menu-scraping/doordash_spike/brome-modern-eatery-doordash-prices.json \
  --restaurant-id brome-dearborn --left-source toast --right-source doordash \
  --left-mode pickup --right-mode pickup \
  --out artifacts/menu-matcher/brome.json \
  --database artifacts/menu-matcher/links.sqlite3
```

Add `--jev --max-judgments 20` to adjudicate ambiguous shortlists. Live calls send menu names, categories, descriptions, attributes, options, source platforms, prices in cents, currencies, price bases, fulfillment modes and promotion flags to TypeSafe. Each request contains up to five candidate pairs and two independent Noul questions per pair (same underlying restaurant menu item and equivalent purchasable variant). The identity question explicitly ignores sizes, serving quantities and meal configurations while distinguishing recipes, proteins, flavors and regular versus zero-sugar products. Each question has its own answer criteria. Prices are contextual evidence; the prompt allows for platform markups and other reasons for price differences. Budget counts attempted requests, including errors. Highest-scoring unresolved items are considered first. Remaining cases stay in review when the budget is exhausted.

The API uses the shared `TYPESAFE_API_KEY` environment variable or `~/.config/typesafe/credentials.env`. The default pinned model is `jev-1.14.0`, configurable with `--jev-model`. Exact request/response caching is in `artifacts/menu-matcher-jev.sqlite3`; cached decisions include model, questions, all supplied evidence and usage. The endpoint is the documented `https://api.typesafe.ai/v1/systemone`. Failures or malformed probabilities leave pairs in review. There are no automatic network retries.

## Input contract and adapters

The provider-independent format is a JSON array (or `{ "items": [...] }`) with `id`, `name`, `category`, `description`, `options`, `price_cents`, `currency`, `price_basis`, `fulfillment`, `promotion`, and `attributes`. Names are required. The CLI supplies confirmed location and source identities. Attributes may explicitly supply `tier`, `size`, `count`, `inches`, `proteins`, or other comparable identity constraints. Missing attributes remain unknown. Prices are integer cents; currencies must agree for price modeling.

Bundled adapters also read Toast `result` captures, DoorDash `item_page` harvests and `scrape_doordash_menu_prices.py` output. Other providers should translate to the common format. Unknown mode disables price evidence; select pickup/delivery only when source evidence supports it. Request mode is not inferred from filenames. Source files, hashes and row numbers are retained.

Repeated native IDs are deduplicated, with conflicting names/prices rejected. ID-less rows get snapshot-scoped identifiers. Same-name ID-less shelves remain ambiguous rather than being silently merged. A row identifier is not a persistent source identity.

“Most Ordered” rows are excluded from candidate matching and price-model training. They are retained separately as `popularity_observations`, with a link to the regular-menu record when a unique native-ID or exact-name/price counterpart exists. An observation without a unique counterpart remains popularity metadata only; it never becomes a match candidate. The adapter preserves both shelf and regular occurrences of the same native ID so input order cannot hide the regular listing.

## Matching and price learning

1. Compare only within one confirmed restaurant location and source pair. Normalize Unicode, casing and punctuation without discarding portions. For matching names, ignore non-Latin letters when a Latin-script word is present; retain original source names and preserve non-Latin-only names. This is script normalization, not language detection or translation. Names that become duplicates remain ambiguous. Detect explicit lunch/combo/catering/kids tiers, sizes, piece counts, inch measurements and named proteins. Conflicting known attributes block a link. Different representations can be supplied as explicit normalized attributes.
2. Generate text candidates using name and description similarity. The first version compares pairs within each restaurant (quadratic in menu size), rather than across the entire regional corpus. Name, description, category and option-text signals produce a heuristic score, not a calibrated probability.
3. Select unique exact-name anchors whose extracted attributes agree, with no conflicting description/category evidence. No price evidence participates in anchor selection.
4. Learn a median price ratio from comparable price anchors. In addition to identity anchors, an exact normalized name that appears once in the same named category on each menu can train the markup model. Explicit size, tier, or other variant conflicts exclude the pair. The name can appear in other categories. Restaurant models require six anchors and category-pair models require four. At least 85% must agree within 3.5% or eight cents of rounding tolerance. Category pairs use each source's section names, which can differ for identity anchors.
5. Evaluate each pair with its own endpoints excluded from training. Prefer a reliable category model; global fallback requires support in that category. Price currency/basis and fulfillment contexts are kept separate. Promotions, missing/zero prices and unknown modes do not train models. Required-option minima can be supplied explicitly, but the matcher does not compute configured checkout totals.
6. Price disagreement reduces the score and blocks automatic acceptance; a strong identity with an anomalous price remains reviewable. Price agreement alone never establishes identity. Irregular or additive pricing that fails the ratio test supplies no price evidence.
7. Accept unique anchors only with an adequate margin over competing pairs on **both** sides. For Jev, both judgments must be at least 0.97 with a 0.08 competition margin and no known identity/price contradiction. Explicit ties and final one-to-one collisions remain reviewable. These thresholds are conservative starting policies, not measured accuracy guarantees.

Source menus should be temporally comparable. A learned rule describes those snapshots; it is not a permanent restaurant policy and must not be reused blindly after refreshes. Cached semantic decisions are refreshed when their evidence changes.

## Output and persistence

JSON includes complete input lineage, identity anchor IDs, `price_anchors`, price models and residuals, individual signal scores, raw Jev judgments, accepted links, unresolved candidates, and unmatched IDs. Optional SQLite persistence stores immutable runs and their pair decisions, keyed by a content digest. It does not collapse or overwrite the original source items. It is suitable for a later review UI or catalogue importer.

## Validation and limits

`python3 -m unittest discover -s menu_matcher/tests -v`

Regression cases cover uniform and category markups, erratic prices, leave-one-out outliers, meal tiers, sizes/counts/proteins, duplicate names, unmatched items, promotions, currency/basis/mode isolation, Jev ambiguity/errors/budgets, restaurant scope and response validation. Real capture reports live in `artifacts/menu-matcher/`.

Initial saved-capture validation (2026-11-06; 21 regression tests passing):

| Restaurant | Source rows, left / right | Automatically accepted links | Observations |
| --- | --- | --- | --- |
| Brome | Toast 126 / DoorDash 91 | 66 | All 66 anchors support a 1.20 price ratio. |
| Cheezy | Toast 159 / DoorDash 91 | 49 | No reliable global ratio; some category ratios are usable. Five prioritized Jev requests produced no additional automatic links. |
| New Hunan | SpotOn 221 / DoorDash 91 | 0 | Five live Jev requests identified likely bilingual-name equivalents, but their probabilities stayed below acceptance thresholds. Price evidence was disabled because the SpotOn fulfillment mode was left unknown. |

These are observed policy outputs, not measured precision or recall. The DoorDash page-price captures are incomplete and can include repeated shelves. Cheezy reruns reuse the live-response cache; each report records its own live-call count. `links.sqlite3` preserves the runs, and `validation-summary.json` provides compact counts without the full pair evidence. The next evaluation step is to label representative accepted, rejected and unresolved pairs, then measure candidate recall and acceptance precision before tuning thresholds.

Version 1.1 adds Latin-script name normalization. The separate `new-hunan-v1.1.json` rerun accepts 27 links without Jev, including four of the five bilingual examples inspected earlier. The original reports above are preserved. All 24 regression tests pass, including bilingual names, non-Latin-only names and normalization collisions. Jev thresholds are unchanged.

Version 1.2 excludes Most Ordered from matching and retains its popularity observations. All 27 regression tests pass. `artifacts/menu-matcher/diversity/jev-diverse-examples.json` records eight additional live Jev shortlist requests selected to cover different unresolved cases across five restaurants. These diagnostic judgments do not alter matching thresholds or automatically approve links. The broader scan could not import Poke Poke because its saved capture contains a conflicting duplicate native ID; that input was not silently deduplicated.

Version 1.3 uses “restaurant menu item,” separates size-independent identity criteria from portion criteria, and supplies source and price context to both questions. Price/source changes invalidate cached decisions. `artifacts/menu-matcher/diversity/jev-v1.3-examples.json` records an eight-shortlist live rerun alongside original judgments. This changes multiple inputs together, so the results do not isolate the effect of any single wording or state change. Automatic-acceptance thresholds and hard variant-conflict checks remain unchanged; matching an underlying item does not itself authorize a price comparison across different portions.

Version 1.4 supplies Jev with restaurant-wide and category-pair price-reference statistics from accepted unique-identity anchors. Each shortlist excludes its left item and every candidate from these reference samples; Jev-approved links never train them. The reference reports the arithmetic mean of per-item price ratios (and its markup percentage), median ratio, mean absolute price difference, sample count, standard deviation and ratio consistency. It isolates restaurant, sources, currency, price basis and fulfillment contexts, and excludes promotions. Unlike the stricter automatic price-scoring model, it can report descriptive snapshot averages for unknown fulfillment, explicitly marked unverified; sparse/inconsistent averages are labeled weak context. These references are included in the request cache key and report evidence.

The eight-case live rerun is in `artifacts/menu-matcher/diversity/jev-v1.4-price-reference-examples.json`. Its POS fulfillment modes remain unknown, so these are snapshot comparisons rather than verified pickup-markup policies. Ranch's portion score rises from 0.19 to 0.53 with a category average markup of 29.6% from 12 anchors; bowl-versus-side pickled vegetables remains low (0.17 to 0.19). No example reaches the unchanged 0.97 acceptance threshold. These small prompt experiments are not accuracy measurements.

Version 1.5 makes text similarity symmetric: it averages the character-match ratios in both argument orders before taking the maximum with symmetric token Dice. This corrects SequenceMatcher's order-dependent tie-breaking. Review scores are replayed from the same frozen inputs under `artifacts/menu-matcher/diversity/text-score-v1.5/`; earlier score reports remain historical artifacts. This change does not alter confirmed labels, the frozen price-reference evidence, Jev prompts or acceptance thresholds.

This is a general matching framework, not proof of universal matching accuracy. The prototype's heuristics and Jev thresholds need a larger human-labeled evaluation set. Candidate generation can miss unrelated names with sparse descriptions; only the top five candidates per adjudicated item reach Jev. One listing with size choices versus multiple separately listed sizes remains review work; automatic many-to-one configuration mappings are not implemented. Option-tree compatibility is assessed by Jev on ambiguous cases, not solved exhaustively. Missing scrape coverage must never be interpreted as product absence. Cross-sells should be removed by source adapters before indexing option text.

## Human review

The local human-labeling workspace is `menu_matcher/evaluation/ground_truth_review_v1.html`, built from `ground_truth_draft_v1.json` and `review_template.html`. It presents one pair at a time with complete source descriptions, category/restaurant price references, text scores and the closest alternatives in both directions. The review currently has 37 visible pairs: 20 focused judgment cases and 17 optional controls. The historical M21 pizza discrepancy is archived after the current DoorDash JSON-LD included its 12-inch size. M01 and M02 have user-confirmed identity labels; other proposals are not confirmed ground truth. The eight added cases cover missing meal inclusions, preparation conflicts, ambiguous ingredient-size words and alternate names, rather than repeating multiple missing-size pizza examples.

Run `python3 -m menu_matcher.evaluation.add_text_evidence` to recompute text evidence and rebuild the page; `python3 -m menu_matcher.evaluation.build_review` only rebuilds presentation. Reviewer selections are stored in the browser under a dataset-specific key and bound to an evidence fingerprint. Export labels to obtain a review JSON file; this does not automatically modify the canonical draft. No model calls are made by these scripts or the review page.

Cheezy review pairs use the November 6 live card discovery (222 IDs) for current listings and prices. It has no descriptions or options; older JSON-LD records are retained in Other records as historical context. Multiple same-name current listings require review. Price-reference anchors and text candidates for these cases are rebuilt from current cards. Existing browser labels for older evidence remain exportable and require reconfirmation for changed pairs.

Each candidate table pins the selected test pair first, with identical scores in both directions, followed by three alternatives. The caption identifies which item stays fixed. Alternative records with identical source evidence are tagged as duplicates; same-name records with different fields are tagged separately. The selected test pair need not be the highest-scoring pair (the set deliberately includes mismatches).

## TypeSafe references

- https://docs.typesafe.ai/api/system-one
- https://docs.typesafe.ai/primitives/noul
- https://docs.typesafe.ai/cookbooks/entity_alignment
