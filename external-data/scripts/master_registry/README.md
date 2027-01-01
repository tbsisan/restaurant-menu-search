# Downriver provider discovery

Rebuild the registry from the repository root with the existing decision cache.

```bash
.venv/bin/python external-data/scripts/build_downriver_master_registry.py
```

This reads local evidence. Without `--adjudicate-panel` the builder makes no model calls. The registry, CSV, report, summary and review files are generated under `external-data/derived-untracked/master-registry/`.

## How to read the results

Some stores serve prepared food in person while their online listings show
only retail goods. Keep their records and ordering channels here. The
[prepared menu review list](../../../docs/shallow-campaign.md#stores-without-an-online-prepared-menu)
controls menu collection separately and survives registry rebuilds.

Keep confirmed closures and retired provider listings in
[`restaurant-status-reviews.json`](../../derived/restaurant-status-reviews.json).
The review date records when we checked the evidence. A permanent closure
retires that branch's ordering links without scheduling a follow-up.
An inactive listing retires only the named provider identity. Both require
a matching name and registry or source ID. The address alone never retires
a new tenant. A possible successor keeps its own providers and history.
For a confirmed duplicate, `reason: redundant_listing` identifies the
retired storefront. `duplicate_of` points to the live venue and exact
provider listing. Its ordering channels and hours remain independent.
Use `non_restaurant` for a reviewed retail business. Discovery preserves
the raw observation and marks the entry in the all-stores export. It stays
out of restaurant exports and menu queues. Existing restaurant exports
are also checked when building the master registry. A new provider ID
matches this exclusion only with the same normalized name, full street
(including any unit) and city. A different tenant keeps its own eligibility.
Discovery sweeps still collect source evidence. If a business returns,
update the review and rebuild before scheduling it again. Older frozen
campaigns apply the same exclusions when resumed.

- `ordering_channels` contains the accepted providers. A channel can lack a URL, and a URL can still require a live check. The registry does not claim a store is currently accepting pickup.
- `provider_discovery` retains observations by source key, date and receipt, including failed searches. Each finding identifies the method and, when available, the originating query, provider identity evidence and storefront URL. A `review` reason keeps that finding out of the active channel selection. A different observation can still establish the provider. A picker can also identify a provider while its destination stays in `review_url` because the link failed a storefront check.
- `provider_review_candidates` in the JSONL and `provider-review-candidates.csv` group flagged links by branch, provider and public URL across all tiers. Each candidate lists its reasons, discovery methods, last observation date and source receipts. Repeated observations of a link share a row. Unresolved provider mentions without a usable public URL have a blank URL. The history retains older name-only mentions of established providers.
- `inactive_ordering_channels` keeps marketplace records with explicit inactivity. An old Google label alone cannot reactivate one.
- The main registry CSV lists possible additional providers and counts flagged links, including alternatives for already identified providers. The report counts observations matched to in-scope branches by run.
- Christmas reporting filters and previous scrape queues are independent of the registry. Use the same restaurant population when comparing coverage across builds.

## Reviewing possible providers

In `provider-review-candidates.csv`, start with `scope = possible_provider` and a nonempty `url`. These leads could add coverage. Filter by restaurant type and operating status as needed. Some links go to a directory, another branch or an unrelated business. Check the address and menu before adding a provider to a restaurant. Review flags alone never add a provider to the harvest list.

For an established provider, `missing_store_url` means the registry needs a storefront link, `alternate_url` flags another destination, and `also_selected` highlights conflicting evidence about the selected URL. Compare against `selected_url`. A label without a recognized channel has scope `unclassified`.

## Where observations come from

The builder loads the cleaned Maps baseline and the assembled results in `external-data/raw-untracked/google-maps-provider-*/results/`. It joins by Google listing ID, including rechecks. A later search with no ordering picker does not undo a positive observation. The original fleet result remains the operating-status baseline when present. Check later closure observations separately.

November discovery records use OSM or Overture IDs. An old link without current support stays available for review. Supplement files amend their original discovery records. The December 13 and 19 comparison exports without IDs require an exact, unique restaurant name and full Maps address. Unmatched listings do not create new venues.

When Google search suggested a restaurant website by hostname alone, the saved merchant page must also match the local street address and city for that listing ID. A Paytronix directory and a Toast link with a conflicting street number remain review candidates. Check a candidate's address and menu before treating it as a successful capture.

The reviewed links and exclusions in `external-data/derived/ordering-provider-branch-reviews.json` are keyed by Maps listing ID and checked against the original name and address. Owner location IDs distinguish branches that share a domain. Recheck the underlying source before changing a decision. A native marketplace store ID and URL take precedence over secondary discovery links.

For a confirmed marketplace alias, record the storefront URL, `catalog_name`,
`verified_phone` and the evidence for the shared address and phone. The
review applies only to that Maps branch and marketplace ID, name and URL.
The matcher keeps its geographic and structural checks. A
`listing_reported_missing` hold with an ordering URL moves a matching
marketplace record to `inactive_ordering_channels`. The original URL stays
in the review history. A different slug for the same ID or a provider name
alone cannot reactivate it. Other locations and replacement store IDs
remain eligible.
