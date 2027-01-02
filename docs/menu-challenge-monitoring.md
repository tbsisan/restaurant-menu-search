# Menu browser challenges

The shared supervisor watches DoorDash, Toast, Grubhub, Uber Eats, Clover
and BeyondMenu visits in both shallow and full runs. The policy belongs to
the scheduler state file. Restart with the same state to retain incidents.
Independent runs with different state files do not share holds.

A **setup** is a browser profile and its assigned proxy route together.
The **profile** holds browser identity and storage. The **route** is the
proxy connection. A **session** is one running instance. With one profile
assigned per numbered proxy, “setup 18” means the usual profile on route
18. A fresh profile on that same route is a different setup.

## Inspect a run

Point the command at the original scheduler state. These commands work
without launching a scrape or loading a manifest.

```bash
state=external-data/raw-untracked/shallow-example/shallow/state.json
runner=external-data/scripts/orchestrate_menu_harvests.py
.venv/bin/python "$runner" --state "$state" --challenge-report
tail -f "${state%.json}.access/challenges.jsonl"
```

For full runs, set `state` to the path passed to the scheduler with `--state`.
The log is in a sibling folder named after the state file with its
extension replaced by `.access`. Keep this folder with the state file.
It also holds per-visit signals and `launches.jsonl`, a separate list of
worker launches written by the scheduler. Normal `--status` output shows
current provider holds.

The report checks launch IDs against scheduler jobs, history and the
challenge log. It lists missing visits, missing or duplicate finishes,
unreadable entries and conflicting results, and exits with code 2 on
accounting errors. Wait for the supervisor to process completed workers
before doing a final audit. Older states without a launch file can only
be checked against the scheduler's retained history.

The report counts distinct visits per provider, route ID, profile ID and
browser pool. A challenge can change from a spinner to a verification
prompt on the same visit. The report counts it once. A visit can also
clear one challenge and later hit another. Unobserved visits, including
failures before reaching a page, are outside the observed denominator.
The `audit_only` column counts independently confirmed challenges missed
by the automated detector. These count toward challenged visits. They
do not imply a measured timeout. The ledger preserves the original
observations and any subsequent corrections separately. Check the
worker outcome for capture success.

After a timeout the report shows the next observed visit on the same
combination and the elapsed time. That interval is an upper bound on
recovery only if the later visit is clear and the underlying conditions
stayed the same. A different restaurant, a changed profile mapping or a
different time of day can change the outcome. A successful check in the
separate headed pool tells us nothing conclusive about the original profile.

The append-only log uses UTC timestamps, visit IDs, provider, branch,
fulfillment mode, browser pool, route and profile IDs. Worker observations
include the actual headless setting and browser version when reported by the
service. The `headed` field marks the designated review pool. It records detected
signals and changes, available HTTP status, time spent waiting, terminal
outcomes, provider transitions and manual releases. It omits raw pages,
cookies, network addresses and proxy credentials. Look for
`notification_failed` if a desktop alert was missing. A `notification_sent`
event means the desktop service accepted it. The log starts with new
supervised visits and has no automatic expiration.

Uber Eats menu visits log `cookie_notice` when the observed state
changes. A `passive` panel leaves the checked menu controls accessible.
The menu scraper dismisses it even in that position. It prefers **Opt out**
and uses **Got it** for a notice with only that acknowledgement. It checks
for disappearance after one click. A covered control or a persistent
notice stops the interaction instead of triggering more clicks.
Other states are `blocking`, `obscured` (the notice control itself cannot
be reached) and `absent` after disappearance. These entries record what
the scraper saw during its usual checks. They never change the access
signal, trigger a hold or establish which privacy choice was made.

## What happens during a challenge

The following sequence applies to attended runs.

1. A worker observes its verified tab independently about once per second,
   including when the scraper is idle. A busy browser can delay reads.
   The `observation_finished` record includes the longest gap between
   successful reads. The worker waits passively for 60 seconds after
   detecting a challenge and takes one final read at the deadline. If it
   clears, the visit continues. An unreadable final page needs review.
   An unresolved challenge triggers a desktop alert and holds that
   provider and route.
   Other providers continue. Already running jobs can finish. Additional
   timeouts in those jobs add held routes without restarting the cooldown.
2. Three minutes after the first unresolved challenge, the next eligible
   job on that provider runs alone
   in a visible browser on a different configured datacenter route. Normal
   eligibility and restaurant cooldowns still apply. The separate official
   Camoufox service uses port 9389 and its own persistent profiles. It starts
   on demand through the user systemd service `restaurant-menu-headed-review`.
   The ordinary pool stays on port 9377. Both use the existing route and
   egress checks.
3. If the headed visit is clear or clears on its own, the supervisor
   releases the incident's routes, including the original one. Unrelated
   profile and work holds remain intact. A later timeout starts a new cycle.
   If the headed challenge persists for 60 seconds, the provider pauses,
   the worker exits and the tab stays open for inspection.
4. During an attended shallow batch, the supervisor checks that retained
   tab every five seconds. Two consecutive clear readings must show the
   expected provider listing and visible menu evidence such as prices or
   “Browse menu”. The supervisor then records a `provider_released` event
   with reason `headed_late_clear` and closes only the verified review tab.
   A page you clear yourself qualifies. The monitor cannot tell who cleared
   the page. It never clicks, reloads or opens a new page. The original
   timeout stays in the audit and uses the ordinary retry rules.

An uncertain reading resets the count. A closed or replaced tab, missing
verification, explicit denial or rate limit still requires an operator.
Monitoring is scoped to the current batch. If the only work left is paused,
the supervisor allows up to the existing 15-minute idle limit for a retained
tab to recover, subject to earlier batch deadlines and operator stops.

A plain refusal, authentication requirement or rate limit goes directly to
manual review. A failed headed service, missing alternate route or
inconclusive headed check also requires review. An ordinary parser error or
network timeout alone does not count as a challenge. Access holds do not
use up the listing's ordinary failure budget.

### Unattended shallow batches

With [unattended mode](shallow-campaign.md#unattended-batch), the same
60-second passive wait and alerts apply. No visible checks launch.
Existing requests for a visible review wait for an attended batch.

- An unresolved challenge ends the visit. The scheduler logs
  `profile_held` and excludes the affected profile and aliases of its
  route for that provider. Other providers can still use the profile.
  The provider can continue ordinary queued work at its usual spacing.
  There is no extra check or retry of the challenged listing.
- A completed visit with a new clear page or automatic clearance on
  that provider logs `challenge_streak_reset`. Prior profile holds remain.
  A missing page or an older observation from an overlapping job cannot
  reset the streak.
- Two consecutive unresolved challenges on different profiles pause the
  provider until an operator resumes it. An outright refusal, rate limit,
  inconclusive access check or exhausted pool still requires immediate review.
  Other providers continue.

Profile restrictions survive restarts and batch changes. The existing
`--resume-provider` command can release them after review. A release
request for a profile restriction cannot release a later provider pause.

## Resume a provider

After reviewing the incident, close the retained window when done with
it. To release a manual Toast hold for this run, use

```bash
.venv/bin/python "$runner" --state "$state" --resume-provider toast
```

The command releases only this incident. If the scheduler is running it
consumes the request on its next poll. Otherwise the command updates the
saved state without launching any work. With `--once`, workers still log
and alert directly, but the supervisor needs its next invocation to
process new worker results. A resume does not close inspection tabs,
unpause unrelated profiles, or clear ordinary work blocks.
