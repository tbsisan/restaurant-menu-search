# Can we trust the challenge log?

**December 29 pilot.** This audit exercises changes to the
[monitor](menu-challenge-monitoring.md) since `0126fc5`. The shallow
worker and roster tooling are local.

The audit compares what the browser displayed with what the monitor
recorded, then checks the alerts, pauses and releases against the supervisor
timeline. Twenty-five selected visits cannot establish a dependable
challenge rate.

## Live results

**Every job was accounted for. The detector missed one of the two
independently confirmed security prompts.** Use the journal to reconcile
jobs and review incidents. Keep independent checks on unexplained failures,
especially Uber Eats redirects and visits with long gaps between readings.

On December 29, 2026, the run lasted from 9:01:02 to 9:21:39 p.m.
Michigan time. All 25 distinct branches had one launch, verified browser
egress, a worker receipt and a finish record. The final report found
zero accounting errors after one catalog status correction. The Uber
prompt was recorded separately as an audit finding. Neither correction
overwrites what the worker originally reported.

| Provider | Visits | Pickup verified | Catalog only | No validated menu | Validated menu rows |
| --- | ---: | ---: | ---: | ---: | ---: |
| DoorDash | 5 | 4 | 0 | 1 | 382 |
| Uber Eats | 4 | 3 | 0 | 1 | 361 |
| Grubhub | 4 | 3 | 0 | 1 | 277 |
| Toast | 4 | 4 | 0 | 0 | 474 |
| Clover | 4 | 1 | 3 | 0 | 342 |
| BeyondMenu | 4 | 2 | 1 | 1 | 462 |
| **Total** | **25** | **17** | **4** | **4** | **2,298** |

Rows count item placements, so the same dish can appear more than once.
The four catalog-only menus had ordering disabled. Three jobs failed
and one produced a partial menu. The [restaurant-level audit](menu-challenge-pilot.csv)
includes the original automated observations, independent findings and
coverage for each job. Times in the CSV are UTC.

The independent observer collected 537 samples and 141 screenshots.
All screenshots went through local text recognition. There were also
25 read errors. One visit, Palms Cafe, had only loading screens in its
independent sample. Busy tabs could delay both observers, so an absence
of recorded prompts is weaker evidence than a visible prompt.

### Recovery timeline

Both visible follow-up visits were part of the 25. Each used a different
eligible datacenter route from the affected visit.

| Provider | How the pause began | Earliest next visit | Visible visit started | Provider released |
| --- | --- | --- | --- | --- |
| Uber Eats | Manual audit at 9:04:45, ten minutes counted from worker exit at 9:02:57 | 9:12:57 | Brickhouse at 9:12:58 | 9:14:33 |
| DoorDash | Automatic timeout at 9:10:54 | 9:20:54 | Senate Coney Island Restaurant at 9:20:54.942 | 9:21:39 |

The supervisor received a termination signal at 9:18:49 while idle.
The restart note identifies SIGTERM. The sender was not recorded.
The driver had been running for about 14 minutes since the review pause,
well within its 55-minute limit. Its last messages show ordinary cooldown
polling. There was no traceback or recorded out-of-memory kill in the
launcher's control group. After verifying 24 finished jobs and no active
workers, I restarted it with the same state at 9:19:06. The DoorDash
deadline survived the restart. Both visible checks returned complete
menus. No provider holds, active jobs or pilot tabs remained at the end.

## Historical comparison

I compared the saved December 29 worker timeout messages with the scheduler
history and replayed the current shallow failure classifier against those
same attempt directories.

| Saved attempts | Explicit timeouts in worker logs | Original scheduler labels | Current fallback labels |
| --- | ---: | ---: | ---: |
| Original 52 attempts across 50 restaurants | 9 | 7 | 9 |
| 10 subsequent Toast app attempts | 0 | 0 | 0 |

Eureka Eatery on Toast was recorded as `CalledProcessError` and Kaak Station
on DoorDash as `RuntimeError`. Both workers explicitly reported a timeout.
The fallback now recognizes both. These files cannot tell us about a prompt
that the worker never saw. The seven original Toast timeouts were on
`order.toasttab.com`. Keep observations from `toast.app` separate.

A synthetic check also exposed a reporting gap. With one complete visit,
one missing its finish event and one missing entirely, the report counted
two observed visits and zero unobserved. That version only counted entries already in the journal.

I simulated four prompt timelines with the committed watcher, a fake
clock and a mocked desktop notification. Two behaved as expected. A
prompt cleared after eight seconds, and a persistent prompt timed out.
Two exposed problems in the original watcher.

- **False timeout.** A prompt disappearing at 59.5 seconds triggered the
  alert at 60 seconds. The last page read was at 59. Require a final
  observation at the deadline and distinguish an unreadable page from a
  prompt still on screen.
- **Missed prompt.** A prompt visible from seconds 2 to 8 left only
  `page_seen` when browser calls occurred at 0 and 10 seconds. The original
  one-second interval limits how often probes run during browser activity.
  It does not schedule independent observations. Test an independent
  observer during idle periods and measure the longest gap between reads.

## Local validation

The revised background observer detected the two-to-eight-second dialog in
an idle Camoufox tab. On another local tab the dialog was hidden after
59.501 seconds and the worker recorded clearance after 59.56 seconds.
Separate clock-controlled tests forced a clear result, a persistent prompt,
a timeout and an unreadable page on the final boundary read. A failed
read goes to review without claiming a prompt is still present.

The scheduler now records starts separately. A copy of a four-job
journal was damaged by deleting one whole visit, deleting another finish
and duplicating a third finish. The report identified each affected job,
returned code 2 and counted the missing visit as unobserved. The intact
copy had zero accounting errors.

A local visible browser displayed a controlled prompt for the full
minute. Its tab survived worker and supervisor cleanup, the desktop
notification service accepted the alert, and the manual hold survived
a reload and window closure. Explicit resume released the hold. Whether
anyone saw the desktop banner remains unknown.

The real-time scheduler rehearsal used two local worker processes, a
simulated interstitial and a clean response. It completed in 660.85 seconds.
The hold began after the 60-second wait, lasted the full ten minutes and
released the original route only after the designated response cleared.

## Live sample

The sample used fresh state and 11 of 12 eligible datacenter profiles.
Each browser verified egress before provider navigation. I limited
concurrency to two jobs with at most one per provider. Each branch
received one shallow inventory job.

| Provider | Selected branches |
| --- | --- |
| DoorDash | Kaak Station, EZ Burgers And Subs, Mr Steve’s Pizza, Senate Coney Island Restaurant, Tiffany’s Pizza |
| Toast | Eureka Eatery, Mud and Marble Coffee House, Whiskeys on the Water, Mickey’s Pizza |
| Uber Eats | Park Restaurant, Nicky D’s Coney Island, Brazen Bagels, Brickhouse |
| Grubhub | Taza Fresh Grill, Shawarma Co Dearborn, Wishbone Broasted Chicken, Okika Hawaiian BBQ |
| Clover | Alex Kabob House, Palms Cafe, Coastal Thai, Spicy Bangkok Cafe |
| BeyondMenu | Bashar’s, Lucky Dragon, Beirut Restaurant, China House |

The observer sampled the job’s public provider tab and saved time-stamped
viewport images locally without additional restaurant visits. I checked
the samples against worker output, receipts, scheduler history, inventory
hashes and the challenge journal. The sample deliberately included earlier
challenge and ordering failures. The monitor also changed during the pilot.

Local inputs are in `external-data/raw-untracked/challenge-log-pilot-20261229/`.
The roster is `pickup-25.jsonl` and the 62-row comparison is
`historical-audit.csv`. The local `rehearsal/` folder holds the timing
checks and deliberately damaged journal. The isolated live state and
evidence use `live25/`.

## What the live audit caught

- **Brazen Bagels, Uber Eats.** A public menu loaded first. The same tab
  then moved to `def.uber.com` and displayed an automated security check
  with a visible checkbox. The original worker reported a pickup-mode
  failure. The sampler also missed that host until direct tab inspection.
  The saved image confirmed the prompt but cannot establish that it lasted
  60 seconds. The original receipt and journal are preserved. A separate
  audit entry records the miss. Both observers now recognize the verification
  page. A local test reproduces its wording. The subsequent clean Uber
  visits do not prove detection on another real challenge.
- **Coastal Thai, Clover.** A valid catalog with ordering disabled had
  been labeled `finished` before the supervisor finalized the status. The
  journal now records the final status. The historical row has an
  attributable correction linked to the original job and receipt. The
  original five visits are also preserved in `live25/pre-review/`.
- **Palms Cafe, Clover.** The worker produced a valid catalog with an
  ordering-disabled notice. Independent images only captured the loading
  screen. This visit is unverified for challenge detection.
- **Brickhouse, Uber Eats.** The operator spotted a cookie notice in
  the visible follow-up. Screenshots show the lower-right panel covering
  part of the menu while the Pickup control remained clear. The saved
  pickup inventory covered all eight categories and all 48 expected
  items with no missing occurrences. The pilot did not record the cookie
  decision. At the time, the scraper intentionally left unobstructive
  panels visible. After review the operator requested dismissal. Menu
  visits now log panel state separately from challenges, dismiss the
  notice even when Pickup is clear and check that it disappears.
- **Tiffany’s Pizza, DoorDash.** The maximum gap between monitor reads
  reached 25.31 seconds. The REST service serializes browser actions. A
  network-idle wait could prevent both observers from reading the tab.
  The supervised client now splits that wait into one-second requests
  to the local browser service within the original deadline. The next
  DoorDash inventory after the change, EZ Burgers, had a maximum gap of
  3.69 seconds. Other browser operations can still delay observations.
- **Mr Steve’s Pizza, DoorDash.** The initial interstitial had a 403
  navigation status. The worker recognized a visible challenge and waited
  60.01 seconds. The desktop service accepted the alert 13 ms later.
  Screenshots separately confirmed the visible Cloudflare check.
  When a challenge consumed the entire wait before the background observer
  started, the worker omitted its read-count summary. That path now
  records coverage too. The missing historical count remains unknown.

The pilot used local OCR as an additional check. The Uber Eats footer on
Brickhouse, Park Restaurant and Nicky D’s contained a reCAPTCHA notice.
These were informational links. The monitor correctly left ordering alone.

The other two incomplete pickups had distinct causes. Beirut Restaurant
showed an online ordering closure on BeyondMenu. Wishbone Broasted Chicken
on Grubhub produced 49 items, but the worker could not verify continuous
coverage between scrolls. Its partial inventory stays outside the validated
total. Neither failure is evidence of a security prompt.
