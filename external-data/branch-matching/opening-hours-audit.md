# Opening-Hours Audit for Branch Matching & Decision Models

Date: 2026-12-14  
Scope: Downriver 15-source Master Restaurant Registry (`4` spatial catalogs + `11` marketplace provider catalogs) and the classical branch-probability model ([model.json](../../artifacts/restaurant-branch-probabilities/model.json)) plus System-One decision models ([benchmark_branch_decision_models.py](../scripts/benchmark_branch_decision_models.py)).

## Executive Summary

- **Should opening hours be added to the classical branch-probability model (`model.json`)?** **No — not worth it right now.**
  - Although our v1 Master Registry **does** run the classical `model.json` scorer across all 15 sources (both spatial catalogs and marketplace provider catalogs), `model.json` was **trained and calibrated** exclusively on the 4 spatial catalogs ([offline-pair-review.csv](./offline-pair-review.csv), `155` decided pairs).
  - Across those `155` labeled pairs, **0 / 155 (0.0%)** have opening hours on **both** sides (Overture = `0%`, Foursquare = `0%`, OSM = `26.8%`, and none of the 9 `Google ↔ OSM` review pairs had hours on both sides). There is zero calibration data in the existing review set.
  - Even when `model.json` runs across all **15** sources (including providers), **76.6%** of live ambiguous pairs still lack hours on one or both sides (`225 / 963 = 23.4%` have any hours on both sides; only `2 / 963 = 0.2%` have full 7-day schedules on both sides).
  - Worse, **86%** of the two-sided ambiguous pairs (`194 / 225`) are `Google (7-day) ↔ DoorDash (single-day next_open_time/next_close_time)`, where DoorDash timestamps have three major failure modes that would hurt a naive classical log-odds feature:
    1. When a store is **currently open**, DoorDash sets `next_open_time = NOW` (the scrape clock), not its opening time.
    2. DoorDash (`median -20m`, IQR `-35m` to `-15m`) and Grubhub (`median -16m`, IQR `-45m` to `-15m`) systematically cut off online orders **15–45 minutes before** Google's closing time.
    3. Even on obvious true matches (`White Rhino Sports Bar Inc ↔ White Rhino`, `El Asador Steakhouse ↔ El Asador`, `Firehouse Pub ↔ Firehouse Pub & Grill`), DoorDash `next_close_time` can disagree with Google by **6–11 hours** due to bar-vs-kitchen hours, lunch-vs-dinner menu windows, or stale platform settings.
- **Should opening hours be passed to System-One decision models (`liquid/d1.3-ultra`, `typesafe/jev-1.14`, `pplx-decider-v1.3`)?** **Low-priority optional add-on (behind v2 registry fixes and `phone_uniqueness`).**
  - A decision model can safely treat hours as a soft hint without brittle thresholds — useful mainly for **~20% of ambiguous pairs (`Google ↔ DoorDash`)** when two concepts at the same address serve different dayparts (e.g., a 7 AM–2:30 PM breakfast cafe vs a late-night burger ghost kitchen).
  - Same-address **agreement** is *not* strong proof of identity: `14.0%` of *different* Google venues at the exact same street address have identical 7-day hours (virtual-kitchen hubs & food courts sharing building hours).

---

## 1. Clarification: How the Classical Model Operates on Provider Catalogs

There are two separate layers in the current pipeline:

1. **Calibration / Training (`branch_probability_model.py` → `model.json`):**
   - Trained and calibrated solely on the **4 spatial catalogs** (`google`, `overture`, `osm`, `foursquare`) using the `155` decided ground-truth pairs in [offline-pair-review.csv](./offline-pair-review.csv).
   - Uses distance, name similarity, street/address compatibility, phone match, website match, chain compatibility, etc.
2. **Scoring / Inference (`external-data/scripts/master_registry/matcher.py`):**
   - Applies that same calibrated `model.json` log-odds scorer to **all 15 sources** — spatial-to-spatial, spatial-to-marketplace (`Google ↔ DoorDash`, `Google ↔ Uber Eats`, `Google ↔ Grubhub`, etc.), and marketplace-to-marketplace (`DoorDash ↔ Grubhub`, etc.) — alongside provider-aware name cleaning and threshold rules.

So the classical model **does** score provider pairs in production, which is why `23.4%` (`225/963`) of live ambiguous pairs have hours on both sides (vs `0%` in the 4-catalog calibration set). However, adding an opening-hours weight to `model.json` would require:
- Extracting and normalizing raw Google sweep 7-day hours (`82.2%`) and filtered DoorDash/Grubhub/Slice/ActiveMenus hours into the registry loader,
- Hand-labeling a new provider-pair review set (mostly `Google ↔ DoorDash` and `Google ↔ OSM`) to calibrate log-odds weights honestly, and
- Handling asymmetric formats (7-day Google schedule vs single-day DoorDash/Grubhub cutoff timestamp), early online-order cutoffs, and kitchen-vs-bar divergence — all for a feature that is missing on **76.6%** of ambiguous pairs and **97.6%** of Uber Eats listings.

---

## 2. Coverage Across All 15 Sources

### Spatial Catalogs (4)

| Source | File | Derived Coverage | Raw Coverage | Format & Notes |
|---|---|---:|---:|---|
| **Google Maps** | `external-data/derived-untracked/downriver-google-maps-food-businesses.jsonl` (`n=2,040`) | **0.0%** (`0/2,040`) | **82.2%** (`1,676/2,040`) 7-day `opening_hours`; **88.2%** (`1,800/2,040`) `hours_status` | Clean structured 7-day schedules exist in `external-data/raw-untracked/google-maps-sweep/areas/*.json` (`1,837/2,086` cards = `88.1%`) and `pin-details/*.json` (`212/218` = `97.2%`), joined by `listing_id == card["key"]`. Also note some sweep cards use Canadian `a.m.` / `p.m.` formatting. Raw `google-maps-provider-discovery` `snapshot.txt` files only show the collapsed summary button (`Closed · Opens 7 AM Mon`), not the 7-day table (the `Monday..Sunday` radio buttons in `snapshot.txt` are the Popular Times selector). |
| **Overture** | `external-data/derived/downriver-overture-food-places.jsonl` (`n=2,970`) | **0.0%** (`0/2,970`) | **0.0%** | Overture schema has no opening-hours field (`properties` has no hours key). |
| **Foursquare** | `~/Projects/land-ownership-viewer/external-data/raw-untracked/foursquare-os-places/2026-11-17/downriver-food-places.csv` (`n=5,604`) | **0.0%** (`0/5,604`) | **0.0%** | Foursquare OS Places CSV has no opening-hours column. |
| **OSM** | `external-data/derived/downriver-restaurants.jsonl` (`n=1,324`) | **26.8%** (`355/1,324`) | **4.4%** (`355/7,986`) of wider `osm-comparison-pois.jsonl` | Free-form `tags.opening_hours` (e.g., `Mo-Sa 10:30-23:00; Su 10:30-22:00`). |

### Marketplace Provider Catalogs (11, deduplicated by `store_id`)

| Platform | Unique `store_id` | Any Hours | % | Full 7-Day | Single-Day `next_open_time` | Single-Day `next_close_time` | Other / Notes |
|---|---:|---:|---:|---:|---:|---:|---|
| **DoorDash** | 3,653 | 3,570 | **97.7%** | 0 | 3,570 (`3,048` closed-at-scrape obs) | 3,570 | UTC ISO timestamps only; `next_open_time` = scrape clock (`NOW`) when `is_currently_available=True`. |
| **Grubhub** | 1,937 | 1,390 | **71.8%** | 0 | 0 | 1,390 | UTC ISO `next_close_time` only (`available_hours` null in raw responses). |
| **Uber Eats** | 5,264 | 125 | **2.4%** | 0 | 125 (`125` closed obs) | 0 | Almost completely absent. |
| **Toast** | 1,133 | 198 | **17.5%** | 0 | 0 | 0 | `raw_extra.booking_hours` (reservations/waitlist subset only). |
| **ActiveMenus / FiveStar** | 73 | 72 | **98.6%** | 72 | 0 | 0 | JSON-encoded 7-day `raw_extra.merchant_hours` (Google-Places `weekday_text` style). |
| **Slice** | 99 | 99 | **100.0%** | 0 derived (`137` raw shops) | 99 (`64` closed obs) | 0 | Raw `responses/*.json` contain 7-day `schedule_pickup` / `schedule_delivery`; derived kept `next_open_time`. |
| **Menufy** | 65 | 54 | **83.1%** | 0 | 54 (`54` closed obs) | 0 | `NextOpen` only. |
| **ChowNow** | 27 | 18 | **66.7%** | 0 | 18 (`0` closed obs) | 0 | `next_open_time` only. |
| **BeyondMenu** | 162 | 0 | **0.0%** | 0 | 0 | 0 | None. |
| **TakeoutStar** | 73 | 0 | **0.0%** | 0 | 0 | 0 | None (same underlying merchants as FiveStar). |
| **EatStreet** | 48 | 0 | **0.0%** | 0 | 0 | 0 | None. |
| **Go Halal Food** | 24 | 0 | **0.0%** | 0 | 0 | 0 | None. |

---

## 3. Pair-Level Overlap on Review & Ambiguous Sets

### A. Labeled 4-Catalog Benchmark (`offline-pair-review.csv`, `n = 155` decided pairs)

- **Both sides have hours:** **0 / 155 (0.0%)**
- **One side only:** **65 / 155 (41.9%)**
- **Neither side:** **90 / 155 (58.1%)**
- Source-pair distribution: `foursquare–overture: 44`, `foursquare–google: 41`, `foursquare–osm: 27`, `google–overture: 20`, `osm–overture: 14`, `google–osm: 9` (none of the 9 had hours on both sides).
- Hard cases checked:
  - `01-4` (`google:HIVE` vs `overture:Ananas Cafe`): Google 7-day vs `None`.
  - `01-17` (`foursquare:Eagle Tavern` vs `overture:A Taste of History`): `None` vs `None`.
  - `01-22` (`foursquare:Eagle Tavern` vs `google:A Taste of History`): `None` vs Google 7-day.
  - `02-2` (`google:Hummus & Garlic` vs `osm:Catrina's Taqueria`): `None` vs OSM 7-day.

### B. Live 15-Source Ambiguous Pairs (`ambiguous-links-review.jsonl`, `n = 963`)

- **Both sides have ANY hours (incl. single-day `next_open`/`next_close`):** **225 / 963 (23.4%)**
- **Both sides have FULL 7-day schedules:** **2 / 963 (0.2%)** (`Google ↔ OSM`)
- **One side only:** **451 / 963 (46.8%)**
- **Neither side:** **287 / 963 (29.8%)**
- Breakdown of the `225` two-sided pairs by source pair:
  - `doordash ↔ google`: **194** (`86.2%` of all two-sided pairs)
  - `google ↔ toast`: `7`
  - `doordash ↔ ubereats`: `6`
  - `doordash ↔ grubhub`: `5`
  - `google ↔ grubhub`: `4`
  - `google ↔ osm`: `2`, `google ↔ ubereats`: `2`, plus `5` singletons (`google↔menufy`, `grubhub↔osm`, `doordash↔osm`, `grubhub↔toast`, `doordash↔toast`).
- Breakdown by ambiguity band: `50-90%: 164`, `10-50%: 54`, `90-99%: 4`, `chain_ambiguous: 2`, `conflict_veto: 1`.

---

## 4. Reliability & Discriminative Power Measurements

Measured on confirmed same-venue matches in `external-data/derived-untracked/master-registry/downriver-master-registry.jsonl` (timestamps converted from UTC to `America/Detroit`):

### Same-Venue Reliability

| Comparison | Matched `n` | Exact | ≤ 15 min | ≤ 30 min | ≤ 60 min | > 60 min | Open/Closed Conflict | Signed Diff (`platform − Google`) |
|---|---:|---:|---:|---:|---:|---:|---:|---|
| **Google vs OSM** (all 7 days) | 267 (+14 complex OSM skipped) | **22.8%** (day-mean `34.2%`) | — | **26.6%** (day-mean `39.3%`) | **49.4%** (day-mean `62.3%`) | ~50.6% | **4.5%** (`12/267`) | Stale OSM hours are common (e.g., Culver's 10 PM on OSM vs 2 AM on Google; Angelina's Mon/Sun open on OSM vs Closed on Google). |
| **Google vs ActiveMenus** (all 7 days) | 57 | **47.4%** (day-mean `62.2%`) | — | **56.1%** (day-mean `70.2%`) | **91.2%** | ~8.8% | **0.0%** (`0/57`) | Open & close p25 / median / p75 all `0m` (Google-Places-style `merchant_hours`). |
| **Google vs Slice** (raw 7-day `schedule_pickup`) | 37 | **29.7%** | **37.8%** | **48.6%** (day-mean `70.3%`) | **64.9%** | ~35.1% | — | Open `0m / 0m / 0m`; close p25 `-30m`, median `0m`, p75 `0m`. |
| **Google vs DoorDash `next_open_time`** *(all obs)* | 872 | 59.4% | 62.7% | 69.5% | 73.6% | 26.4% | 5 | p10 `-15m`, med `0m`, p75 `+30m`, p90 **`+378m`** (contaminated by scrape clock when store is already open). |
| **Google vs DoorDash `next_open_time`** *(closed-at-scrape obs only)* | 675 | **76.6%** | **80.4%** | **88.4%** | **93.0%** | **7.0%** | 5 | p10 `0m`, p25 `0m`, **median `0m`**, p75 `0m`, p90 `+30m`. Strongest single marketplace signal! |
| **Google vs DoorDash `next_close_time`** | 871 | **6.2%** | 18.4% | **64.3%** | **79.9%** | **20.1%** | 6 | p10 `-80m`, p25 **`-35m`**, **median `-20m`**, p75 **`-15m`**, p90 `+10m`. |
| **Google vs Grubhub `next_close_time`** | 540 | **0.7%** | 38.1% | **53.0%** | **81.7%** | **18.3%** | 1 | p10 `-76m`, p25 **`-45m`**, **median `-16m`**, p75 **`-15m`**, p90 `-1m`. |

### False-Agreement Baseline (Different Venues Nearby)

| Baseline Comparison | Pairs `n` | All 7d Exact | All 7d ≤ 30m | All 7d ≤ 60m | Mean Day ≤ 30m | Open/Closed Conflict |
|---|---:|---:|---:|---:|---:|---:|
| **Different Google venues within `100 m`** | 1,574 | **1.7%** | **2.4%** | **9.7%** | 8.1% | **29.9%** (`471/1,574`) |
| **Different Google venues at the EXACT SAME street address** | 86 | **14.0%** | **15.1%** | — | **35.4%** | — |

Key contrast at the exact same address:
- **Virtual-kitchen / food-court hubs falsely agree:** e.g., at `720 Town Center Dr`, *Amo Sami's Shawarma*, *Parma*, and *So Cheesy* share **86%** of daily hours within ±30m despite being separate brands.
- **Different-daypart tenants separate cleanly:** *First Watch* vs *MrBeast Burger* (`3310 Fairlane Dr`), *Jimmy John's* vs *Gibraltar Rd. Nutrition* (`20765 Gibraltar Rd`), and *Papa Romano's Pizza* vs *WOW! Gas! Convenience!* (`27000 Fort St`) all have **0%** daily overlap.

### Reality Check on Live Ambiguous `Google ↔ DoorDash` Pairs (`n = 209` total; `187` with parsed hours)

- `next_open_time` (closed-at-scrape): `130` within ±30m, `18` in 31–60m, `30` >60m, `3` Google-closed, `6` no closed obs.
- `next_close_time`: `83` in normal cutoff window (`-45m..+15m`), `15` other ≤60m, **`76` >60m**, `13` Google-closed.
- **Warning — true matches with huge `next_close_time` mismatches:**
  - `White Rhino Sports Bar Inc` vs `White Rhino` (`p=0.88`): `open_diff = 0m`, `close_diff = -582m` (bar stays open late vs earlier DoorDash kitchen cutoff).
  - `El Asador Steakhouse` vs `El Asador` (`p=0.845`): `open_diff = 0m`, `close_diff = +666m`.
  - `Firehouse Pub` vs `Firehouse Pub & Grill` (`p=0.845`): `open_diff = +480m`, `close_diff = -401m`.
  - `The Wellness Rock Cafe` vs `The Wellness Rock Cafe - Garden City Nutrition` (`p=0.841`): `open_diff = 0m`, `close_diff = +367m`.

---

## 5. Implementation Notes If We Ever Wire Hours Into Decision Models Later

1. **Extract Google 7-day hours during registry load** from `external-data/raw-untracked/google-maps-sweep/{areas,pin-details}/*.json` keyed by `listing_id == card["key"]`, normalizing `\u202f`/`\u2009`/`\u00a0` spaces and Canadian `a.m.`/`p.m.` strings.
2. **Never pass raw `next_open_time` when `is_currently_available=True`** on DoorDash (it is just the scrape timestamp). Only pass `next_open_time` from a closed-at-scrape observation, converted to `America/Detroit` day-of-week + local time.
3. **Include explicit domain guidance in the decision-model state/prompt**:
   - Online ordering platforms (DoorDash, Grubhub, Slice) routinely close **15–45 minutes earlier** than Google's dine-in closing time, and bars/pubs frequently close online kitchen ordering hours before the bar closes.
   - Identical hours at the same address are common among virtual kitchens and food-court tenants and should **not** override distinct brand names.
   - Hours are most informative when **opening times** match to the minute (closed-obs DoorDash `next_open_time` matches Google `76.6%` exactly / `88.4%` within ±30m) or when two candidates clearly operate in completely different dayparts (e.g., morning-only cafe vs dinner-only venue).
