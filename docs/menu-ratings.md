# Ratings in menu captures

DoorDash, Uber Eats and Grubhub read ratings during their normal menu visits.
The extra fields require no item-detail requests. They are optional in older
files and when the provider withholds a score. Missing feedback is unknown.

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

Only compare ratings within a provider and branch. Different stores can
share names. Keep older sources and their dates separate from a new visit.
An explicit zero vote count suppresses placeholder scores.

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
