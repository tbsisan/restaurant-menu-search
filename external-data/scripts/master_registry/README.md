# Downriver provider discovery

Rebuild the registry from the repository root with the existing decision cache.

```bash
.venv/bin/python external-data/scripts/build_downriver_master_registry.py
```

This reads local evidence. Without `--adjudicate-panel` the builder makes no model calls. The registry, CSV, report, summary and review files are generated under `external-data/derived-untracked/master-registry/`.

## How to read the results

- `ordering_channels` contains the accepted providers. A channel can lack a URL, and a URL can still require a live check. The registry does not claim a store is currently accepting pickup.
- `provider_discovery` retains observations by source key, date and receipt, including failed searches. Each finding identifies the method and, when available, the originating query, provider identity evidence and storefront URL. A `review` reason keeps that finding out of the active channel selection. A different observation can still establish the provider.
- `inactive_ordering_channels` keeps marketplace records with explicit inactivity. An old Google label alone cannot reactivate one.
- The CSV includes an observation count and the providers with only rejected or unresolved evidence. Use the JSONL for individual observations. The report counts observations matched to in-scope branches by run.
- Christmas reporting filters and previous scrape queues are independent of the registry. Use the same restaurant population when comparing coverage across builds.

## Where observations come from

The builder loads the cleaned Maps baseline and the assembled results in `external-data/raw-untracked/google-maps-provider-*/results/`. It joins by Google listing ID, including rechecks. A later search with no ordering picker does not undo a positive observation. The original fleet result remains the operating-status baseline when present. Check later closure observations separately.

November discovery records use OSM or Overture IDs. An old link without current support stays available for review. Supplement files amend their original discovery records. The December 13 and 19 comparison exports without IDs require an exact, unique restaurant name and full Maps address. Unmatched listings do not create new venues.

When Google search suggested a restaurant website by hostname alone, the saved merchant page must also match the local street address and city for that listing ID. A Paytronix directory and a Toast link with a conflicting street number remain review candidates. Check a candidate's address and menu before treating it as a successful capture.

The reviewed links and exclusions in `external-data/derived/ordering-provider-branch-reviews.json` are keyed by Maps listing ID and checked against the original name and address. Owner location IDs distinguish branches that share a domain. Recheck the underlying source before changing a decision. A native marketplace store ID and URL take precedence over secondary discovery links.
