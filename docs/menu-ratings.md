# Ratings in menu captures

DoorDash, Uber Eats, Grubhub, Slice, BeyondMenu and Menufy read feedback during
normal menu visits. Toast uses the local discovery catalog. These fields require
no additional network requests and are optional in older files. Missing feedback
is unknown.

## Restaurant

The menu's `restaurant` object contains `rating` (stars on a five-point scale),
`rating_source` and `rating_observed_at` (UTC). When a vote count is available,
`rating_count` is numeric and `rating_count_kind` is `exact`, `lower_bound`
or `rounded`. Keep `rating_count_text` for display. A new observation can
contain a more precise number than the public label.

| Source | Example | Interpretation |
| --- | --- | --- |
| DoorDash Apollo store header | 34,215 and `(30k+)` | Exact count and original display label |
| DoorDash rendered header | `4k+` | At least 4,000 |
| Uber Eats store response | `4000+` | At least 4,000 |
| Grubhub restaurant JSON-LD | 1,224 ratings, 290 reviews | `rating_count` counts votes. `review_count` counts written reviews. |
| Slice shop data | 4.75 from 2,488 ratings | Use the current shop's precise score and honor `rating_should_display`. |
| BeyondMenu restaurant header | 4.72 from 118 ratings | Read both values from the same header. |
| Toast Local discovery | 4.86 from 28 ratings | The timestamp belongs to the catalog observation. |

Only compare ratings within a provider and branch. Different stores can
share names. Keep older sources and their dates separate from a new visit.
An explicit zero vote count suppresses placeholder scores.

### Slice visibility

When Slice sets `shouldDisplayRating` to false, the menu retains
`rating_should_display: false` and the observation source and date. It omits
the score and count. The original page remains in the raw evidence. The menu
parser requires an affirmative flag before exposing a score. It never substitutes
the rounded JSON-LD score. Parsed Slice menus keep the existing `source.restaurant`
and also expose the same record under `restaurant`. Count it once.

Slice browse discovery keeps the flag in `raw_extra.rating_should_display`.
Existing exports from before this change may contain scores Slice withheld.
Refresh or replay those exports before using them for display.

### Menufy approval and Google stars

Menufy's restaurant JSON-LD uses a 100-point scale. A menu with 90% approval
from 52 votes has `approval_percent: 90`, `approval_count: 52`,
`approval_source` and `approval_observed_at`. Never divide this value by 20.

In new Menufy discovery exports, only Google supplies `rating` and
`rating_count`. The source is `raw_extra.rating_source` (`google`). Use
`raw_extra.google_place_id` to identify the same Google rating from other
catalogs. Menufy's own `menufy_rating_pct` and `menufy_votes` remain in
`raw_extra`. Treat these as an alternative observation of the native score.
Older exports could convert approval into stars when Google data was absent.

### Toast restaurant IDs

The menu capture reads the active restaurant GUID from the ordering page and
matches it to `store_id` in
`external-data/derived-untracked/marketplace-discovery/toast-*-restaurants.jsonl`.
The latest dated observation wins across overlapping areas. Missing, ambiguous
or unrated matches leave stars absent. The parser preserves an existing
observation and can enrich an older menu when its same-page option receipts
identify exactly one GUID. A discovery refresh is independent of menu capture.

## Dishes

Use native item IDs within the store. A dish's `like_percent` and
`like_review_count` measure approval. The count has matching `_text` and
`_kind` fields. Zero percent is valid. Keep these signals separate from
`is_best_seller`, `is_popular`, `featured_rank` (the explicit “most liked”
rank) and DoorDash's `shelf_positions` (placement within each shelf).
`feedback_source` and `feedback_observed_at` describe the observation.

DoorDash harvests and parsed menus include an `item_feedback` map keyed by
item ID. It covers cards seen before detail sampling, including cards with
no option page. Use the map alongside detailed menu items. A feedback-only
entry supplies no price or option completeness guarantee. Daypart price
variants use the same suffixed IDs as the merged menu.

The standalone DoorDash `items` command still writes a bare card array. A
completed visit also writes a matching `*.discovery.json` with the restaurant
rating and source URL.

To recover feedback from a saved DoorDash capture, pass its corresponding
complete discovery file to the parser and choose a new output path.

```sh
python external-data/scripts/parse_doordash_itempage.py \
    store-harvest.json store-parsed-with-ratings.json \
    --ratings store-harvest.discovery.json
```

The parser checks store ID and source URL. The older bare array input
still relies on the caller to supply cards from the correct menu.
Historical captures can lack timestamps and exact display labels.
