# Downriver shallow menu campaign

These tools run offline. They read the master registry, local URL evidence
and verified [shallow pickup captures](shallow-menu-pilot.md). Planning and
database imports never open a browser or dispatch work.

## Rebuild and search the catalog

From the repository root, with the archived pilots present, run the following.

```bash
scripts=external-data/scripts
out=external-data/derived-untracked/shallow-production
db="$out/catalog.sqlite"
.venv/bin/python "$scripts/shallow_catalog.py" --db "$db" seed
.venv/bin/python "$scripts/shallow_catalog.py" --db "$db" search "almond chicken"
.venv/bin/python "$scripts/shallow_catalog.py" --db "$db" export "$out/dishes.csv"
```

Use a fresh export filename on each run. The seed command uses the reviewed
50- and 150-location indexes as pointers to the selected runs. It matches
the actual target in the saved receipts and rechecks the publication, raw
evidence hash, item count and any Toast partial replay before importing.
Keep the archives under `external-data/raw-untracked`. The database and CSV
exports are generated locally and stay out of Git.

For future batches use the exact manifest the worker received, with
`--root` pointing to the directory directly above the provider folders.

```bash
.venv/bin/python "$scripts/shallow_catalog.py" --db "$db" import-run \
  --manifest "$run/pickup.jsonl" --root "$run/shallow"
```

An import is transactional. Pending targets add nothing. Repeating an
unchanged import adds no rows. If a published inventory fails checks or a
listing would be credited to two branches, the import fails and rolls back.
Investigate the target and source artifacts before retrying.

- `visits` keeps outcomes, target, source folder, evidence path and digest,
  store metadata, observed provider address and capture time in UTC. The
  seed records the reviewed outcome for each branch. Earlier attempts are
  available in its archive. New imports retain earlier outcomes.
- `items` preserves each provider row and its original item JSON, including
  dayparts, promotions, options indicators and rating evidence. Provider
  IDs can repeat across sections. Row counts are not unique dish counts.
- `current_menus` selects the latest searchable observation per registry
  branch and provider. `dishes` joins those menus to the corresponding rows.
  SQLite FTS5 searches name, description and section by word prefix.
  A later failed visit leaves the last usable menu searchable. Check
  `observed_at` and `visits` before interpreting pickup availability.
- `complete` means pickup inventory was verified during the visit.
  `catalog_only` preserves unavailable or unverified ordering status.
  `partial` means a verified subset of Toast items, with missing sections
  recorded in the menu metadata. All three count toward search coverage.
  Keep `availability_note` and provider price labels when presenting results.

## Generate a campaign

```bash
.venv/bin/python "$scripts/plan_shallow_campaign.py" --db "$db" --output "$out/plan"
```

Use a fresh plan directory. Regenerating after importing additional runs
takes account of their outcomes. Existing rosters remain unchanged.

- `locations.csv` accounts for every resolved registry location, including
  those needing review, with past results and planned providers in order.
- `queue.csv` lists each scheduled provider listing once, in phase order.
  `excluded.csv` records prior visits, missing links, disputed destinations,
  duplicate claims with the selected owner ID, and other review reasons.
  Multiple candidates can produce several review rows for one location.
- `summary.json` contains the counts and SHA-256 digest of each manifest.
  Each nonempty phase has a separate JSONL manifest with at most one job
  per location. Phase files are planning inputs. The pilot supervisor
  still has its 500-target limit and six-hour runtime limit.

The planner uses the existing full URL resolver for Toast, Clover,
BeyondMenu, DoorDash, Uber Eats and Grubhub. Branch IDs and blind-test
listing keys are sealed. A provider-backed listing remains eligible with
incomplete registry details or a closure conflict. Operator-reviewed
exceptions are pinned to exact registry and storefront identities. Other
unresolved links remain visible for inspection. A registry Toast app link
backed by a branch GUID takes precedence over name-based enrichment.

When records share a listing, prefer its previous target, then a store ID,
fewer matching concerns and a stable ID tie-break. Keep competing claims
for review. No menu is copied across locations. An unresolved prior failure
can use another provider. Retrying that same listing is a separate decision.

1. `breadth` interleaves independent locations, alternatives for earlier
   failures and up to two branches per chain. Favor different towns when
   available. Existing searchable branches count toward the two.
2. `branches` covers the remaining branches separately.
3. `depth-1` and later phases visit additional providers. If a later
   supervisor promotes a job for fallback, it must consume its listing
   key so the depth phase skips that job.

Within each phase assign constrained locations first. Prefer Toast,
Clover and BeyondMenu in that order. For the remaining locations, choose
the marketplace with the shortest projected workload after adding the job.
The initial weights come from elapsed job medians in the Dec 29 pilot,
34 seconds for DoorDash, 56 for Uber Eats and 67 for Grubhub. These values
are scheduling estimates. Pauses, retries and live rebalancing belong to
the supervisor.
