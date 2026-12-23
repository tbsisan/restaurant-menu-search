# Downriver branch-match experiment

The scorer estimates whether two catalog listings represent the same public-facing operation at the same physical branch. The inputs are the saved Google Maps, Foursquare, Overture and OpenStreetMap catalogs. Google is the preferred third source when assigning a reference label to a pair. The trial runs offline and writes its results to `artifacts/restaurant-branch-probabilities/`.

From the project root, using Python with NumPy and SciPy installed, run

```bash
OPENBLAS_NUM_THREADS=1 python3 external-data/scripts/calibrate_branch_probability.py
```

Read `report.md` for held-out results and the previously discussed examples. `signal-probabilities.csv` gives the observed fractions and counts for each name, phone, street, house number, whole-address, pin-distance and website range. `offline-review-predictions.csv` pairs each offline judgment with its held-out estimate and underlying evidence. `queue-scores.jsonl` contains one row for every candidate in the existing rule-based discovery queue. A withheld probability has an explicit status. To inspect an individual pair, use its source-prefixed identifiers, for example

```bash
python3 external-data/scripts/calibrate_branch_probability.py --score \
  overture:13243719-118c-4fd9-b8d8-b15126678bd3 osm:way/442983057
```

## Checking an address against its pin

Run the offline parcel audit on the 18 reviewed distant pairs, or pass one or more pairs of catalog IDs.

```bash
uv run --no-project external-data/scripts/audit_branch_locations.py
uv run --no-project external-data/scripts/audit_branch_locations.py --pair \
  foursquare:6290cdc800b98a19a2449513 google:0x883b35b358a0967d:0xb9ed7e174d992104
```

Each JSON line gives both listings, the pin gap and the distance from **each** pin to each known address. The reference is the Wayne County assessment parcel footprint. A pin inside the parcel has distance zero. Multi-parcel sites use the closest matching footprint. Parcel IDs and snapshot filenames are included. The default inputs live in `~/Projects/land-ownership-viewer/external-data/raw-untracked/parcels`. Use `--parcel-dir` for another copy.

The lookup requires a house number, street name and municipality. It allows omitted street types and directions but rejects explicit conflicts. A missing parcel, missing number or municipality outside the snapshots leaves the distance unknown. Parcels establish the physical site. They do not establish which tenant operated there or when.

The audit also lists differently named catalog records at the same numbered address, retaining suite numbers and source IDs. A successor restaurant can be a clue to a move when the same distinctive business appears elsewhere. Dates, a move announcement or comparable evidence are needed to establish succession. A food hall, a gas station hosting a truck, and successive tenants can all produce the same address pattern. These diagnostics support review. The fitted score still uses the original catalog pins.

## Population and labels

The candidate search includes cross-source food listings within 500 m, plus exact normalized name, phone, complete street name and house number, or a full website page unique in each source at any distance in the local catalog. Named OSM buildings and host stores qualify through an identifier or address match. Chain screening uses all three CSVs in `~/Projects/outputs/michigan-restaurant-chains-20261201`, aliases, source brand tags, and names observed at three distinct numbered sites in one catalog. Linked records inherit that exclusion. This conservative screen can remove independent businesses that share a name. It can also miss chains recorded under unfamiliar aliases. Overture rows with Foursquare lineage are excluded from this trial.

For a reference label, both listings must independently link to a third catalog. Google is preferred when available. An unambiguous link to the same third listing supports “same.” Two third listings must have evidence of distinct businesses for “different.” A direct match between the two records under test cannot establish its own reference label. References are provisional, and catalogs can share upstream information. Labels and witness IDs are in `reference-pairs.csv.gz`.

The checked-in `offline-pair-review.csv` contains **assistant judgments from saved evidence**. It covers a reproducible sample of 24 pairs in each of eight strata. The review used names, addresses, contacts, nearby Google listings and dates of closure when available. Ambiguous ownership changes, host/tenant relationships and poorly documented locations can remain unknown. To draw a blank sample after changing inputs or screening, use `--draw-review NEW.csv`. After completing it, fit using `--audit NEW.csv`. The draw creates a new file without overwriting earlier judgments.

## Interpreting probabilities

The shared name scorer reports text agreement and a rarity-weighted name score. It finds the least frequent eligible word shared by the aligned names, using the bundled counts from 5,521 local Foursquare listings and the existing compound-word adjustments. Fillers, city words, numbers and words shorter than three letters cannot supply the rarity credit. Unseen words receive the same credit as words observed once. Half the name score comes from text agreement. The other half scales that agreement by the shared word’s normalized inverse frequency. This score describes the names alone.

For an exact normalized name, the branch scorer counts full names and shared words separately in the two complete catalogs, before excluding chains and source copies. It reports one of three groups: a full name and distinctive word unique in both catalogs, a full name unique in both, or a repeated full name. City words, category descriptors, fillers, numbers and words under three letters cannot establish word uniqueness. Pairs enter the population by name at any distance. Fuzzy matches continue to use the existing joint model.

The name-only probability is estimated from labeled exact-name pairs in that group. To account for the greater availability of judgments at some distances, the calculation averages the estimated rates at 0–5, >5–100, >100–500 and >500 metres using the **entire eligible group's** distance distribution. An individual pair's distance selects only its second estimate. For each distance the fit uses judgments from the same catalog pair where available. Empty cells use the same name group in other catalog pairs, counting each normalized name once, then other exact-name groups at that distance if needed. Closer bands with equal or reversed empirical success rates share one estimate. Jeffreys smoothing adds half an observation per outcome to each pooled band. Entirely unsupported bands interpolate between observed neighbors. The intervals and smoothing are modeling choices. Unresolved comparisons contribute to population counts and stay out of the labels. Estimates still assume the decided examples represent the unresolved cases within the bands.

The full exact-name estimate uses the name-and-pin log odds as an offset. A regularized logistic fit within the exact-name population estimates incremental evidence for numbered addresses, street and number conflicts, unique phones and website pages, and conflicting contacts. Missing fields contribute zero. This keeps the name evidence and the effect of the pins from being counted twice. Reported probabilities concern a physical branch, including historically closed operations.

The 11 reviewed close pairs and the 18 distant unique-word pairs, including unresolved judgments, are in `exact-name-pair-review.csv`. The 11 close examples and earlier named examples are held out of every exact-name fit with their linked names and venues. Evaluation of the other exact pairs uses five folds that hold out entire normalized names and their linked venue aliases across all source pairs. The production fit uses the remaining decided pairs. `exact-name-predictions.csv` contains held-out estimates and source counts; `--score`, `queue-scores.jsonl`, and the example table report the production fit. `validation.json` includes full cohort counts and separate checks for the close and distant reviews.

For the original joint model, reference pairs supply initial estimates. A second fit uses the independent offline review, weighted for unequal sampling rates. Review-sample intervals describe its sensitivity to the judgments; exact-name rows instead report their cohort evidence. These results apply to the saved local catalogs with the documented eligibility and source-lineage restrictions.

The offline review and previously discussed examples are held out of reference fitting by linked venue group. The reviewed-pair validation leaves out every reviewed comparison involving either linked venue of the pair being tested. Middle probability bands have relatively few judged cases. Review the evidence before choosing an automatic merge threshold.

## Hybrid grocery/convenience food-counter candidates

Marketplace discovery scrapers keep strict per-platform `is_restaurant` filtering so non-food retail (hardware, apparel, pharmacies, plain liquor/c-stores) stays out of `*-restaurants.jsonl`, while retaining every observed store in `*-all-stores.jsonl`. Some real prepared-food counters are still listed under convenience, grocery, or alcohol verticals on DoorDash or Grubhub (for example, La Bodega in Lincoln Park, Speedy Cafe, Sheetz, Smokey's Liquor/Pizza, and Snazzy Treats and Eats).

During export (`marketplace_discovery/models.py::is_hybrid_food_counter_candidate` and `storage.py::export_derived`), excluded stores in food-adjacent verticals — DoorDash `business_vertical_id` in `{67, 68, 69, 100, 168}` and Grubhub/Uber Eats convenience, grocery, or alcohol exclusions — are flagged with `hybrid_food_counter_candidate: true` in `*-all-stores.jsonl` so future cross-source matching can check `*-all-stores.jsonl` when a restaurant present in Google Maps, Overture, or Uber Eats has no match in `*-restaurants.jsonl`.

**Note:** This candidate rule is provisional and will likely need refinement. It deliberately casts a wide net inside those food-adjacent verticals (still including plain chains such as CVS, ALDI, Dollar General, and 7-Eleven as well as a few non-food `bvid=67` stragglers), so promotion to a canonical restaurant should rely on cross-source agreement (Google Maps/Overture/Uber Eats categories) together with signals like DoorDash `uri_prefix`/`is_retail_flag`, `featured_items`, or harvested menu sections rather than the candidate flag alone.
