# Check a pickup calendar

[The standalone runner](../external-data/scripts/pickup_lookahead.py) checks one branch for a target Detroit date. DoorDash and Toast can retain extra dates from that same visit. It never runs a menu harvester, scrolls a catalog, opens item details, touches the cart or submits an order. A provider may load its regular storefront as part of opening the scheduler. The receipt stores scheduling evidence only. The final viewport screenshot can include whatever else was visible.

From the repository root, use a fresh private output directory, a configured static datacenter route and a current or future date. For example, this checks the Dec 25 calendar at Red Lobster in Southgate.

```sh
~/.local/opt/camoufox-venv/bin/python external-data/scripts/pickup_lookahead.py check \
  grubhub 2026-12-25 \
  'https://www.grubhub.com/restaurant/red-lobster-13999-eureka-rd-southgate/1055037' \
  --store-id 1055037 --route webshare-static-08 \
  --out external-data/raw-untracked/pickup-example
```

The runner opens a headless, humanized browser and checks the browser's exit IP against the configured datacenter address before opening the storefront. It has no direct or residential fallback. Missing route credentials, egress failures and existing output directories stop the check. The URL must use HTTPS. The runner strips query parameters, including any previous order mode. The optional `--store-id` asserts the URL identity described below.

If the storefront displays an automatic Cloudflare check, the [navigation helper](../external-data/scripts/pickup_navigation.py) waits in the same tab for up to 75 seconds. Providers with a shared loading deadline count elapsed navigation time against it. The helper never reloads the page or interacts with the challenge. A successful main document must still pass the branch and pickup checks below. A hard refusal, rate limit or unresolved challenge leaves availability unknown. Where recorded, `navigation_wait` preserves the initial and final document statuses, elapsed seconds and outcome.

| Provider | Example input URL | Identity and evidence |
|---|---|---|
| [DoorDash](../external-data/scripts/doordash_pickup_lookahead.py) | `https://www.doordash.com/store/525359/` | Store number. Verify the selected ordering mode on a restaurant or convenience storefront and request the matching calendar in the same guest session. Check the displayed ranges against Detroit timestamps and ignore relative ASAP estimates. |
| [Grubhub](../external-data/scripts/grubhub_pickup_lookahead.py) | `https://www.grubhub.com/restaurant/red-lobster-13999-eureka-rd-southgate/1055037` | Restaurant number. Open Later in pickup mode. Match the calendar button to the native pickup response for this restaurant. The observed horizon was seven days. Today uses a different tab, so same-day checks return unknown. |
| [Clover](../external-data/scripts/clover_pickup_lookahead.py) | `https://www.clover.com/online-ordering/3E8FSXTMQ6ZP1` or `https://hamoudieats.cloveronline.com/menu/all` | Merchant ID or slug from the URL. Verify the resolved merchant and use the pre-cart availability dialog when present. Compare the selected date and time labels to the underlying timestamps. The dialog may be absent while open. Clover can generate options from weekly hours. |
| [Toast](../external-data/scripts/toast_pickup_lookahead.py) | `https://order.toasttab.com/online/brewliganspub` | Host and slug, e.g. `order.toasttab.com/brewliganspub`. Branded `*.toast.site/order/<slug>` pages are also supported. Supply the independent registry GUID as described below. Keep named exceptions and service periods separate from pickup starts. |

## Compare dates or diagnose a missing control

Use one `--compare-day YYYY-MM-DD` per additional date for DoorDash or Toast.
The receipt keeps the target in `result` and the other dates in `comparisons`.
All requested dates must be distinct and current or future at capture time.
Use the same ordering mode across dates. For example, the following checks
only delivery at a DoorDash store with delivery service.

```sh
~/.local/opt/camoufox-venv/bin/python external-data/scripts/pickup_lookahead.py check \
  doordash 2026-12-25 'https://www.doordash.com/store/25287519/' \
  --store-id 25287519 --mode delivery --compare-day 2026-12-24 --compare-day 2026-12-28 \
  --route webshare-static-08 --out external-data/raw-untracked/delivery-example
```

Pickup is the default. DoorDash delivery requires a separate explicit visit,
a verified selection and a delivery calendar. Delivery results carry
`mode=delivery` and `advisory=true`. Keep them out of pickup reports. Look for
breaks in `windows` and compare with recurring hours only for the same channel.

DoorDash records the rendered store header, visible controls, supported modes,
viewport and relevant status lines in `evidence.storefront`. An explicit reopening
can supply `reopens_on`. A calendar starting beyond the target can supply
`first_available`. Neither field alone establishes closure on a missing date.

For a DoorDash store with a single service, the reader can verify the mode
from its displayed label and the matching store's support flags. It reads
the header across script boundaries and skips embedded text by its UTF-8
byte count. On the Mosaic layout with separate Pickup and Delivery schedule
buttons, the visible pressed button must agree with the selected method
in the store's page metadata. The store ID can come from the `storepageFeed`
query key. The requested method in that key cannot establish selection.
A current “Temporarily closed” notice can coexist with future pickup slots.
If the store asks for a delivery address, the standalone check
leaves that prompt untouched. A store-wide unavailability dialog can explain
missing controls even when the page has no header. Earlier receipts without
the original page data cannot recover missing header fields through replay.

For a DoorDash or Toast **pickup** check, `--compare-layout` starts at 1280 × 800.
Only an otherwise verified page missing an expected control can trigger one
isolated 415 × 835 check. The first browser closes before the second verifies
the same configured route. A restriction, an access warning or a navigation
challenge prevents the extra check. The second receipt and screenshot live
under `narrow/`. Inspect both separately. These widths test responsive layout,
without emulating a mobile app.

## Provider-specific evidence

For Grubhub, the page can open a scheduling dialog while the pointer is moving.
The reader checks the active control again before clicking. It never repeats an
attempted click or applies a schedule. For an unknown result, inspect `stage`,
`control`, `actions`, `displaced`, `picker_state` and `picker_sources` when present.
The last two fields contain selected control and response metadata. They exclude
request URLs and customer location data. A delivery-only notice, no pickup
selector, a current Closed status without preorder, or pickup without a schedule
control all leave future dates unknown. The resolved restaurant ID must match
the requested ID even when the page redirects.

For Clover, navigation and the initial availability check share a 180-second
budget. The adapter samples the storefront once per second. Some merchant
pages stay on `www.clover.com` and use a different dialog with Date and Time
buttons. A notice inside that dialog can describe current availability while
still offering future times. A separate unavailable banner with no picker
leaves the target date unknown. The reader never submits a schedule.

Clover counts today in its advance-order limit. On the older storefront a verified same-day limit can end a check for tomorrow even when no dialog appears. The reader keeps current order acceptance separate from pickup support. A one-day picker cannot answer
a question about tomorrow. An open storefront may expose only weekly hours.
Neither those hours nor a setting that enables advance ordering establishes a
dated offer. When a fully loaded merchant page shows hours that include
the current time and still lacks a date picker after five seconds, the
reader reports `open_no_pre_cart_picker` and keeps the merchant evidence.
A clock that says “Open today” before opening time does not shorten the wait.

The merchant time zone may be `America/Detroit` or `America/New_York`. For
New York, the reader checks that the UTC offsets agree with Detroit through
the requested date. On the newer storefront, the calendar and time list
must use the merchant zone. The reader checks enabled time labels against
their timestamps. On the older storefront it verifies the merchant, pickup
mode, selected date and visible, enabled time buttons. A missing date alone
cannot establish a closure.

For Toast, pass `--toast-guid` with the branch's
`ordering_channels.toast.store_id` from the master registry. This differs from
the URL identity checked by `--store-id`. A verified GUID can establish a
Toast-hosted `*.toast.site/order` redirect. For the merchant's own HTTPS
`/order` or `/order/<same-slug>`, also supply `--toast-host` with the exact
independently known lowercase hostname. Verify subdomains separately.
Never copy either trust value from a redirect to verify itself. The reader
requires dated takeout evidence and a matching local calendar. A live check
saves the supplied values. Replay can add missing values without changing the
file and rejects conflicting values.

Toast stores the visible timing button and ordering message under `ui`.
An ASAP-only banner or a current ordering restriction leaves future service
unconfirmed. To check an hours-only result during service, pass `--toast-guid`
and repeat `--retry-from <prior-receipt>` for **every** prior visit to the
branch. The guard accepts single-check JSON and compressed multi-date JSON
receipts. It checks the store and date before opening a browser. It requires a
current service period and no previous visit during any period of that service
date. A split service counts as one date and overnight service belongs to the
date on which it began. This guard evaluates supplied history and never
schedules a later job.

[Uber Eats](../external-data/scripts/holiday_pickup.py) has its own receipt reader and comparison command. It reads saved pickup `store-end.json` files or reduced `*.ue.json` snapshots and pairs observations by store UUID. With `--compare-with`, pass a directory of newer snapshots. The CSV flag `clock_conflict` means picker labels and timestamps disagreed. Check the original source before using the times. Neither tool runs during ordinary harvesting.

```sh
.venv/bin/python external-data/scripts/holiday_pickup.py 2026-12-25 earlier/*.ue.json --compare-with later/
```

Uber Eats refresh requires both `--refresh-into` and `--route`. The reader opens
each supplied storefront in pickup mode on a verified datacenter connection.
It checks the store UUID, pickup context and requested date in the page's
embedded calendar. A valid offer or an explicitly disabled day needs no extra
request. If the page lacks usable calendar data, the reader can make one
read-only `getStoreV1` request for that store. A wrong landing page, explicit
delivery mode or access refusal prevents that fallback. Loading a storefront
per restaurant may take longer than reusing one landing page across stores.

With an Uber Eats refresh, `--verify-picker` checks the visible picker only
when the payload has dated pickup options and an unset scheduling flag.
The [picker check](../external-data/scripts/ubereats_pickup_ui.py) verifies
the store, pickup mode, Detroit date label and one enabled matching time.
It uses Playwright's actionability trial and dismisses the dialog without
selecting a time. Only that verified option counts. An explicit refusal,
current outage or ambiguous dialog cannot promote pending times. The CSV
includes `reason`, `current_message`, `picker_status` and `pending_starts`.
Add `--compare-layout` with a single store to enable the conditional second
profile described above. Compare the separate `narrow/*.ue.json` receipt
offline using `--compare-with` when present.

New receipts record `calendar_source` as `storefront` or `api`. For a storefront
receipt, the HTTP status belongs to the document and the request fields come
from its embedded query. Both paths keep only store identity, hours and
scheduling evidence. Weekly hours alone never establish availability.

Some Uber Eats timestamps were one or two hours ahead of the dated picker.
If that shift moves a start past midnight in Detroit, the reader keeps it on
the displayed date only when the window date, start minute and visible time
label agree. It retains `clock_conflict` and the original timestamp. The report
describes displayed pickup times, without verifying order acceptance.

## Read a saved check

```sh
.venv/bin/python external-data/scripts/pickup_lookahead.py replay \
  external-data/raw-untracked/pickup-example/receipt.json
```

Replay works offline, including for past dates. It recomputes the answer from saved evidence, so a parser fix can change an old result without another visit. Keep the original receipt. The receipt records the branch URL and identity, requested date, Detroit observation time with offset, evidence and original interpretation. Replay recomputes the recorded target and all explicitly requested comparison dates. Other dates may retain only partial evidence.

| Signal | What we observed |
|---|---|
| `offered` | At least one verified start in the requested mode on the target date. |
| `disabled` | The date was explicitly disabled for advance orders in that mode, or Toast had a named override with zero takeout periods and no competing starts. |
| `not_listed` | The calendar skipped the date between days with choices for that mode. |
| `unknown` | Evidence was missing, unverified, contradictory, beyond the horizon or limited to a service period. Inspect `reason`. |

The result reports exact local `starts`, `slot_count`, `first_start` and `last_start`. A zero count means no verified starts in this check. The optional `windows` merge touching or overlapping pickup intervals. Only `hours` reports dated takeout service periods supplied by the restaurant's scheduling system. An `end_day_offset` of 1 means a period ends the next day. Toast counts only starts on the requested service date that also fall on that Detroit calendar date. This excludes after-midnight spillover in either direction. Never infer continuous availability between the first and last starts.

## How to use the results

A slot is a lead for pickup. Dine-in, kitchen closing time and actual order acceptance each need separate verification. Keep unconfirmed positive results under **Call first**. Withhold conflicting results until resolved. Recheck before publishing, especially when the listed times look like an ordinary weekly pattern. A calendar gap, a disabled date and an unavailable picker all leave physical opening unresolved.

For a comparison in an already verified browser, the DoorDash Python adapter can keep several full dates from one calendar request. Pass a tuple of `datetime.date` values as `comparison_days` to `doordash_pickup_lookahead.capture`, then call the adapter's `interpret` for each requested day. Unrequested dates retain at most one supporting interval for gap detection. The reader rejects attempts to use them for comparisons. The optional `pickup_timeout_ms` controls the pickup toggle wait and defaults to 12,000 ms.

Same-day pickup choices can disappear as the day progresses. Record the observation time, compare dates within one provider, and treat a missing day beyond the last offered date as unknown. Keep one-off batch scheduling separate from the menu harvesters.

For regression tests, run the following offline.

```sh
.venv/bin/python -m pytest -q external-data/scripts/test_*pickup_lookahead.py \
  external-data/scripts/test_holiday_pickup.py external-data/scripts/test_pickup_navigation.py
```
