# Check a pickup calendar

[The standalone runner](../external-data/scripts/pickup_lookahead.py) visits one branch for one Detroit date. It never runs a menu harvester, scrolls a catalog, opens item details, touches the cart or submits an order. A provider may load its regular storefront as part of opening the scheduler. The receipt stores scheduling evidence only. The final viewport screenshot can include whatever else was visible.

From the repository root, use a fresh private output directory, a configured static datacenter route and a current or future date. For example, this checks the Dec 25 calendar at Red Lobster in Southgate.

```sh
~/.local/opt/camoufox-venv/bin/python external-data/scripts/pickup_lookahead.py check \
  grubhub 2026-12-25 \
  'https://www.grubhub.com/restaurant/red-lobster-13999-eureka-rd-southgate/1055037' \
  --store-id 1055037 --route webshare-static-08 \
  --out external-data/raw-untracked/pickup-example
```

The runner opens a headless, humanized browser and checks the browser's exit IP against the configured datacenter address before opening the storefront. It has no direct or residential fallback. Missing route credentials, egress failures and existing output directories stop the check. The URL must use HTTPS. The runner strips query parameters, including any previous order mode. The optional `--store-id` asserts the URL identity described below.

| Provider | Example input URL | Identity and evidence |
|---|---|---|
| [DoorDash](../external-data/scripts/doordash_pickup_lookahead.py) | `https://www.doordash.com/store/525359/` | Store number. Verify the pickup control and explicitly request the pickup calendar in the same guest session. The native scheduler can otherwise default to delivery. Check the displayed ranges against Detroit timestamps and ignore relative ASAP estimates. |
| [Grubhub](../external-data/scripts/grubhub_pickup_lookahead.py) | `https://www.grubhub.com/restaurant/red-lobster-13999-eureka-rd-southgate/1055037` | Restaurant number. Open Later in pickup mode. Match the calendar button to the native pickup response for this restaurant. The observed horizon was seven days. Today uses a different tab, so same-day checks return unknown. |
| [Clover](../external-data/scripts/clover_pickup_lookahead.py) | `https://www.clover.com/online-ordering/3E8FSXTMQ6ZP1` or `https://hamoudieats.cloveronline.com/menu/all` | Merchant ID or slug from the URL. Verify the resolved merchant and use the pre-cart availability dialog when present. Compare the selected date and time labels to the underlying timestamps. The dialog may be absent while open. Clover can generate options from weekly hours. |
| [Toast](../external-data/scripts/toast_pickup_lookahead.py) | `https://order.toasttab.com/online/brewliganspub` | Host and slug, e.g. `order.toasttab.com/brewliganspub`. Branded `*.toast.site/order/<slug>` pages are also supported. Check the recorded restaurant GUID against the registry when matching branches. Reuse the existing takeout schedule reader with just schedule data. Keep named exceptions and service periods separate from pickup starts. |

For Clover, navigation and the initial availability check share a 180-second
budget. The adapter samples the storefront once per second. Some merchant
pages stay on `www.clover.com` and use a different dialog with Date and Time
buttons. A notice inside that dialog can describe current availability while
still offering future times. A separate unavailable banner with no picker
leaves the target date unknown. The reader never submits a schedule.

Clover counts today in its advance-order limit. A one-day picker cannot answer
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

Replay works offline, including for past dates. It recomputes the answer from saved evidence, so a parser fix can change an old result without another visit. Keep the original receipt. The receipt records the branch URL and identity, requested date, Detroit observation time with offset, evidence and original interpretation. Some providers retain only the requested day's full choices. Use the receipt for its recorded date.

| Signal | What we observed |
|---|---|
| `offered` | At least one verified pickup start on the target date. |
| `disabled` | The date was explicitly disabled for advance pickup, or Toast had a named override with zero takeout periods and no competing starts. |
| `not_listed` | The calendar skipped the date between days with pickup choices. |
| `unknown` | Evidence was missing, unverified, contradictory, beyond the horizon or limited to a service period. Inspect `reason`. |

The result reports exact local `starts`, `slot_count`, `first_start` and `last_start`. A zero count means no verified starts in this check. The optional `windows` merge touching or overlapping pickup intervals. Only `hours` reports dated takeout service periods supplied by the restaurant's scheduling system. An `end_day_offset` of 1 means a period ends the next day. Toast counts only starts on the requested service date that also fall on that Detroit calendar date. This excludes after-midnight spillover in either direction. Never infer continuous availability between the first and last starts.

## How to use the results

A slot is a lead for pickup. Dine-in, kitchen closing time and actual order acceptance each need separate verification. Keep unconfirmed positive results under **Call first**. Withhold conflicting results until resolved. Recheck before publishing, especially when the listed times look like an ordinary weekly pattern. A calendar gap, a disabled date and an unavailable picker all leave physical opening unresolved.

These checks have no fleet entry point or scheduled job. For regression tests, run the following offline.

```sh
.venv/bin/python -m pytest -q external-data/scripts/test_*pickup_lookahead.py \
  external-data/scripts/test_holiday_pickup.py external-data/scripts/test_pickup_navigation.py
```
