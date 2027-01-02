---
name: grubhub-menu-scraper-v2
description: Extract Grubhub restaurant menus into project-standard raw JSON using Camoufox REST and DOM extraction while scrolling. Use for Grubhub menu capture without LLM canonicalization; supersedes grubhub-menu-scraper.
---

# Grubhub Menu Scraper (v2)

Full captures and full-menu traversal require a configured, browser-verified
proxy. Direct/home access is only for brief bounded discovery or manual spot
checks; a detail-item limit does not exempt full traversal. The shared policy
is `external-data/scripts/scrape_network_policy.py`, enforced at dispatch,
worker and standalone entry points. Legacy entry points without a verified
proxy adapter refuse full runs. See the route policy in
`external-data/menu-scraping/shared-harvest-dispatch.md`.


## Overview

Use this skill to extract Grubhub restaurant menus from rendered browser pages into the project menu layout. Grubhub menus are lazy-loaded and virtualized, so extract while scrolling, not from the first render alone. Pull structured data out of the page with JS (`evaluate`), not by saving and parsing full-page HTML — Grubhub HTML is large and mostly noise.

## Output Layout

Write the final menu JSON here:

```text
external-data/menu-scraping/<restaurant-name>/menus/grubhub-menu-<restaurant-name>.json
```

Write raw and intermediate artifacts here:

```text
external-data/menu-scraping/<restaurant-name>/menus/raw/
```

Use a stable restaurant slug for `<restaurant-name>` such as `camino-real-wyandotte`. Check for an existing menu storage directory (including plausible name variants) before creating one. Keep Grubhub artifacts separate from DoorDash, Uber Eats, and official-site artifacts.

## Source Resolution

Resolve the Grubhub restaurant URL in this order, cheapest/most-trusted first:

1. **Passed-in URL.** If the caller already gave you a concrete `grubhub.com/restaurant/...` URL, use it directly and skip discovery entirely.
2. **`sources.json`.** Otherwise check `external-data/menu-scraping/<restaurant-name>/sources.json` for a `platforms.grubhub.url` entry. If present, use it.
3. **Google search fallback.** Otherwise discover it yourself: navigate to a Google search for the restaurant name+city+grubhub and check the order panel/"Order online" surface first — it often surfaces Grubhub (and DoorDash/Uber Eats) URLs directly. Otherwise check for a grubhub link in the results. Fall back to a direct Grubhub search if it doesn't.

If you had to fall back to step 3, upsert what you found into `sources.json` (create it if it doesn't exist) so later runs — for this or any other platform skill — can skip discovery. Don't overwrite entries for other platforms already in the file:

```json
{
  "restaurant": {
    "name": "Camino Real Mexican Grill",
    "slug": "camino-real-wyandotte",
    "address": "3851 Fort St, Wyandotte, MI 48192",
    "latitude": 42.19351025,
    "longitude": -83.1795100375
  },
  "platforms": {
    "grubhub": {
      "url": "https://www.grubhub.com/restaurant/...",
      "found_via": "google-order-panel",
      "resolved_at": "2026-07-01T12:00:00Z"
    },
    "doordash": { "url": "..." },
    "ubereats": { "url": "..." },
    "official_site": { "url": "..." }
  }
}
```

This file is shared across platform skills (`doordash-menu-scraper`, `grubhub-reviews-scraper`, etc.) — treat it as reference data you read and extend, not something you own exclusively.

## Workflow

1. Read `~/Projects/camoufox-rest/README.md`. Start `camoufox-rest --headful` for a visible browser or `camoufox-rest` for headless. The scraper checks that `/health` identifies `backend: "official-camoufox"`. Use `--user` for a fresh service-owned profile; set `CAMOUFOX_PROXY_HOST`, `CAMOUFOX_PROXY_PORT`, `CAMOUFOX_PROXY_USERNAME`, and `CAMOUFOX_PROXY_PASSWORD` together when proxied. The client verifies browser egress before target navigation; proxy location settings are derived from that route. Direct Detroit-area runs use en-US, America/Detroit and the supplied coordinates.
2. Resolve the Grubhub restaurant URL per Source Resolution above.
3. Navigate to the Grubhub restaurant page and let it render. Save one screenshot as evidence. Do not save full HTML as the default artifact — only capture it if JS extraction below fails and you need to debug selectors by hand.
4. Extract category tabs (`li[role="tab"]`) once, up front. Each item card already carries its own category name via the wrapper's `impressionid` (see Extraction Snippet), so this is a completeness cross-check — confirm every tab you saw here also shows up as a `category_name` on at least one extracted item — not the primary way of labeling items.
5. Extract mounted item cards through `/evaluate`, accumulate them per category and item ID, and scroll through `/scroll` using 70% of the current viewport height. For options, use the browser-loaded menu-item API as the primary source, not accordion expansion. Reuse the site's observed request query (including menu version, order time, location and delivery/pickup mode). A fresh page may need one native humanized item opening to seed that request template; the scraper scrolls the seed card into view with native wheel input, dismisses recognized scheduling blockers, and closes the warm-up dialog with Escape. Subsequent API reads do not open option groups. Require a stable bottom and category coverage for complete inventory, and a validated structured tree for every item before declaring full option coverage.
6. Save the accumulated raw JSON to `menus/raw/`.
7. Reshape into the final schema below and write it to `menus/grubhub-menu-<restaurant-name>.json`. Do not run LLM canonicalization in this skill.

## Executable scraper

```bash
python .agents/skills/grubhub-menu-scraper-v2/scripts/scrape_grubhub_menu.py \
  --restaurant-slug camino-real-wyandotte --restaurant-name "Camino Real Mexican Grill" \
  --url "https://www.grubhub.com/restaurant/camino-real-mexican-grill-3851-fort-st-wyandotte/6882728" \
  --latitude 42.19351 --longitude -83.17951 --user grubhub-camino-real-rest
```

The CLI reads a passed URL or `sources.json`; it does not implement the interactive Google fallback itself. Use the discovery workflow above to resolve missing URLs. Health/backend failures stop before browser work. The output includes category coverage, stop reason and explicit completeness metadata; an empty options field must not be interpreted as captured modifiers.

Option capture now defaults to `menu_item_api`, using official Camoufox REST to read `/restaurants/<restaurant-id>/menu_items/<item-id>` in the verified browser context. Responses are saved under `menus/raw/grubhub-options-api/` with content hashes. Restaurant/item identity and tree structure are validated before marking success. The recommendation/feed endpoint is not scraped, so “Often bought with” cards are excluded.

The normalized output preserves:

- Every returned size/crust branch and nested option group. `group_key`, `parent_group_key`, `parent_option_id`, `context_path` and `child_group_keys` retain ancestry even when platform IDs are reused.
- Nominal per-option prices, delivery/pickup prices, `price_changes`, and currency. `price_basis: api_price_component` avoids assuming every displayed amount is an extra charge on top of the already-configured headline price. `options_item_pricing` retains the API's actual item base and price-variation fields separately.
- Required/minimum/maximum selections, quantity settings and totals, display settings, `included_choice_options`, `free_settings`, and option `defaulted` flags. Preserve these rules; do not try each option or infer that a missing selected UI price label makes an option free.
- `options_request_context` records the observed request mode/time/version. Do not hard-code a delivery flag for pickup work. Both price fields remain available as returned.

Structured captures have `scope: all_returned_configurations` and `option_tree_complete: true`: this means the complete returned tree, not proof of unavailable or unreturned configurations. `conditional_options_captured: true` records the nested data coverage; `conditional_choices_explored: false` records that the scraper did not click through all combinations.

If the API read fails, native DOM capture remains a limited fallback. It reads initial/default groups with bounded interactions, preserving each group's contents before another accordion can collapse it. It records `method: dom_fallback`, the API failure reason, `scope: initial_configuration` and `option_tree_complete: false`. A fallback does not satisfy full option completeness and is retried on the next run. A collapsed parent may contain actual choices, so it must be inspected rather than skipped as a guessed structural container. DOM capture does not reliably recover free-choice allowances or all variant prices.

Successful structured captures resume from `menus/raw/grubhub-options-checkpoint.json`; raw artifact hashes are checked. The capture-key version changed so earlier DOM checkpoints are recaptured. Use `--max-option-items N` to bound item captures per run, `--no-resume` to ignore prior checkpoints, or `--no-options` for card inventory only. Pending/failed/limited fallback items keep option-enabled runs incomplete.

For shared-fleet integration, use `orchestrate_menu_harvests.py --providers grubhub` or the standalone `orchestrate_grubhub_harvests.py`. `--incremental-mean-per-section` on the scraper first completes discovery, then persists a Poisson-sampled detail queue in `menus/raw/grubhub-harvest-state.json` before requests begin. Interrupted sessions resume the same queue using existing successful item checkpoints. `--output-dir` selects the restaurant directory. Incremental mode requires options and resumption to remain enabled. The fleet supports `--order-mode delivery|pickup|both` for both Grubhub and DoorDash. Each Grubhub scraper invocation performs one mode, selects and settles the actual page radio before discovery, clears old mode request templates, and verifies every detail response's `locationMode`. Pickup menus, snapshots and checkpoints live under an additional `pickup/` directory; delivery keeps its existing paths. Never use one mode's completion/cache to satisfy the other. Partial discovery writes a candidate and retains the last accepted discovery/menu. See `external-data/menu-scraping/grubhub-harvest-orchestration.md`.


Before extending support, inspect and save concrete examples. API fixtures from Papa Johns, Camino Real and Wingstop live in `external-data/scripts/fixtures/grubhub-options-api/`; tests cover included toppings, size-dependent prices, portion ancestry, quantities, request-context retention, warm-up cleanup, raw artifacts and resumability. The earlier seven saved DOM cases remain fallback tests. See `artifacts/grubhub-options-investigation/structured-api-validation.md` for the implementation and live checks.

## Closed stores and pickup availability

Grubhub can expose prices and item options while pickup is closed. The worker
waits up to 90 seconds for fulfillment controls before the 16-second mode
selection check. A blank loading page alone gives no evidence about hours.
The scheduler and order settings can appear in sequence with the same close
button. The worker waits for the controls and button position to settle,
closes each distinct screen once, and leaves the proposed time unconfirmed.
The first item request and its dialog can arrive in either order. Both must
be observed before leaving the warm-up step.

A visible delivery-only notice prevents pickup capture even when the profile
remembers a previous pickup request. The fleet blocks only that listing's
pickup work when the restaurant ID and run ID match. A missing mode control
or a timeout alone cannot establish that a restaurant is delivery-only.

Some pickup-only locations have no fulfillment radio buttons. When Grubhub
shows the pickup-only dialog, use its “Switch to pickup” button once. Wait
for the dialog and any scheduling overlays to close. Verify a fresh pickup
request for that restaurant and the visible pickup-only header. After hours,
the same header can change to “Closed” with “Next pickup at” and a time.
The header can appear while the current request still specifies delivery.
Treat the time as a future pickup opportunity. It gives no assurance that
pickup is available now.

Check the selected method with each group of mounted items and each scroll
position, even when there are no cards. Stop on a conflicting selection
before saving any further prices. Radios can disappear during scrolling.

The standalone delivery address button `switch-to-pickup-btn` is distinct
from the pickup-only dialog. Switching does not change the restaurant URL.
Before reading prices, use that button once if actionable and wait for a
settled pickup radio. During collection, stop if the prompt returns, even
above the viewport or with a previous pickup request still in the timing
buffer. In shallow mode with no radio selected, also stop if a card matches
the same branch’s distinct delivery price for that section, ID and name.
Only compare explicit pickup and delivery amounts.

During the main shallow pickup scroll with full-catalog collection enabled,
the first loss of verified pickup or branch identity after a good frame can
trigger one clean restart. The scraper records the interrupted pass as
incomplete, returns to the header, verifies the exact store and a new pickup
request, and fetches a fresh pickup catalog before starting from the top.
After this reset, even a selected pickup radio cannot override a card that
matches the distinct delivery price. A second reset ends the attempt.
Inspect `pickup/menus/raw/grubhub-pickup-reset.json` for the previous frame,
address presence changes, and control evidence. A successful restart is
reported as `inventory_context.pickup_reset`.

For failed shallow pickup visits, check the attempt's
`pickup/menus/raw/grubhub-order-failure.json` and optional sibling PNG.
Use the JSON only for the same store and run. A country restriction,
missing controls, or an empty page gives no proof of pickup closure.
“This menu isn't available right now” in delivery mode leaves pickup
unknown. “Not available on Grubhub right now” in the storefront prompt
applies to the listing. Neither establishes permanent closure.

Give closed pickup its usual chance to schedule. Keep verified prices
with a pickup-closed observation when a future pickup menu loads. If the
pickup control stays disabled and explicitly says Closed, report current
pickup closure separately from a delivery-only location.

When the matching restaurant's “This location is delivery-only” dialog
offers “Switch to delivery”, acknowledge it once. End the pickup visit
with the delivery-only notice. Never extract delivery prices as pickup.

On an initial pickup redirect, use the requested numeric store ID in
“Switch location”. If the other store's delivery-only dialog covers
the switcher, a signed-out session can click “Switch to delivery” once
to reach it. Verify the other store's request and the unique action
first. Discard that store's fulfillment evidence and menu. Recheck
pickup on the requested branch and switch back when available. Only
the requested branch's own delivery-only notice and a fresh matching
delivery request can qualify for a separate shallow delivery catalog.

If the store is absent, a signed-out session can set
the nearby public restaurant pin and reopen the original URL once.
If Grubhub redirects again after setting that pin, check the picker once
more for the exact store. Never repeat the address change. If there is
no switch or the picker lacks the requested store, the shallow scraper
can make one isolated first visit to the original URL on the same proxy.
Check `grubhub-branch-retry.json` for the preceding redirect. The existing
setup is preserved. Reverify the same outgoing IP before navigation,
reselect pickup and require a new matching pickup request before
reading pickup prices. The same rules apply when restarting an interrupted scroll.
Never join items from the two passes.
Check `inventory_context.branch_recovery` and `redirected_from` for the
method and original redirect on a recovered shallow visit.

For shallow pickup visits, give the controls their usual 90 seconds.
If the store page is still empty or has cards without ordering controls,
the scraper can refresh the same verified tab once. It repeats branch and
pickup checks before reading prices. A scroll stall shares this refresh
budget. Keep `control_reload` as the reason for the refresh, even on a
successful capture. The campaign can schedule one subsequent visit if
the refreshed page still has a qualifying timeout.

Compare category tabs with card categories after collapsing whitespace.
Keep the original labels in the captured menu and observation history.

The shallow adapter enables `--adaptive-inventory` for long pickup menus.
It can extend the main traversal once and reserve a separate allowance for
expanded sections. Use `--max-scrolls` alone for a fixed budget. Keep a
disputed price out of search until the same placement can be verified.
Review the [inventory checks](../../../docs/shallow-campaign.md#grubhub-inventory-checks)
for footer evidence, retail review and empty pickup menus with preorder times.

## Extraction Snippet

Run this via Camoufox REST `/evaluate` after each scroll stop. It returns only mounted sections/items, not the page HTML:

```js
(() => {
const mode = document.querySelector('input[name="orderMethod"]:checked')?.value;
const deliveryAddressPrompt = [...document.querySelectorAll('button[data-testid="switch-to-pickup-btn"]')]
  .some(el => !el.closest('article,dialog,[role="dialog"],[data-testid="modal-backdrop"],[hidden],[aria-hidden="true"]')
    && el.getClientRects().length && getComputedStyle(el).visibility==='visible'
    && /^switch to pickup$/i.test(el.innerText.trim().replace(/\s+/g,' ')));
return Array.from(document.querySelectorAll('article.restaurant-menu-item')).map(article => {
  const btn = article.querySelector('button.restaurant-menu-item__button') || article;
  const wrapper = article.closest('[data-testid^="Item"]');
  const testid = wrapper ? wrapper.getAttribute('data-testid') : '';
  // Category segment isn't always numeric (e.g. "popularItems", or a name-slug) —
  // capture whatever follows the item id instead of requiring digits.
  const [, wrapperItemId, categorySegment] = /^Item(\d+)-(.+)$/.exec(testid || '') || [];
  const text = btn.innerText.trim();
  const nameNode = article.querySelector('[data-testid="menu-item-name-container"] h6, h3, h4');
  // "Best Sellers"/pinned cards use simpler markup with no dedicated name
  // container at all — fall back to the first line of the button text.
  const name = (nameNode ? nameNode.innerText : '') || text.split('\n')[0] || '';
  // Pinned "Best Sellers" items report impressionid="popular_items" (a
  // technical value, not a display label) — map the known category_id to the
  // real label instead of surfacing the raw token as a section name.
  const categoryName = categorySegment === 'popularItems'
    ? 'Best Sellers'
    : (wrapper ? (wrapper.getAttribute('impressionid') || '') : '');
  return {
    selected_mode: mode,
    page_url: location.origin + location.pathname,
    delivery_address_prompt: deliveryAddressPrompt,
    // The button's own impressionid is the item id directly — prefer it over
    // parsing the wrapper's data-testid, and fall back only if it's missing.
    id: btn.getAttribute('impressionid') || wrapperItemId || '',
    category_id: categorySegment || '',
    // The wrapper's impressionid is the human-readable category name (e.g.
    // "Tortas & Mexican Sub") — no separate tab-to-id mapping needed.
    category_name: categoryName,
    name: name,
    description: (article.querySelector('[data-testid="menu-item-description"]') || {}).innerText || '',
    button_text: text,
    // Prefer the dedicated price node — a full-button-text regex can mismatch
    // if a description happens to mention a dollar amount (e.g. an accidental
    // in-store price). Only fall back to the regex if that node is missing.
    price: (article.querySelector('[data-testid="menu-item-price"]') || {}).innerText
      || (text.match(/\$[\d.]+\+?/) || [''])[0],
  };
});
})()
```

Category ids for "Best Sellers"-style pinned sections, and possibly others, may not be numeric (`popularItems`, or a name-slug) — capture whatever string is there rather than requiring digits, since a strict numeric regex silently drops the item id too, not just the category. `impressionid` means different things depending on which element you read it from (item id on the button, category name on the wrapper) — don't assume it's the same field everywhere on the page. Confirm selectors on the live page before depending on them; see `references/grubhub-virtualized-menu-layout.md` for the layout this was learned from and how to re-derive it if Grubhub's markup has changed.

Use Camoufox REST `/scroll` and verify `window.scrollY` and newly mounted cards through `/evaluate`. Browser input is humanized by the official Camoufox service.

Scale the step off the live `window.innerHeight` rather than a fixed pixel amount, since viewport size varies by profile and launch configuration. `0.7` leaves ~30% overlap between consecutive extraction windows; re-evaluate `window.innerHeight` on every step rather than caching it once, since it also self-corrects if the page reflows mid-run.

All capture paths now use shared menu observation history, including ordinary
and `--no-options` captures. `menus/raw/grubhub-discovery-history.json` preserves
distinct inventories and timestamped discovery windows; pickup has its own
history. Partial, empty or uncertain observations cannot establish absence.
Native IDs retain all category memberships, including Best Sellers. New batch
discovery receipts are compact pointers: use `grubhub_observation_history.read_discovery`
to read either them or older full snapshots, rather than assuming inline items.
Older snapshots seed the new history without being rewritten. No automatic
daypart inference or database insertion is performed. See
`external-data/menu-scraping/grubhub-observation-history-20261114.md`.

The shared discovery loop uses a 0.65–1.3s regular settling range for Grubhub.
If successive visible item-ID sets do not overlap, it tries up to two native
30%-viewport backtracks with longer 1.6–2.6s waits, retains intermediate items,
and returns to the saved forward position before continuing. Unresolved gaps
are saved as `overlap_review_required` / `traversal.overlap_gaps`; offscreen
pinned cards cannot establish overlap. These numeric defaults await empirical
validation. Record unexplained cross-scraper differences in
`external-data/menu-scraping/scraper-policy-review.md` for later human review.

## Final JSON Shape

```json
{
  "source": "grubhub",
  "captured_at": "2026-06-30T19:25:02Z",
  "restaurant": {
    "name": "Camino Real Mexican Grill",
    "slug": "camino_real_wyandotte",
    "platform_name": "Camino Real Mexican Grill",
    "url": "https://www.grubhub.com/restaurant/...",
    "address": "3851 Fort St, Wyandotte, MI 48192"
  },
  "menu": {
    "sections": [
      {
        "name": "Tacos",
        "platform_section_id": "23089111485",
        "items": [
          {
            "platform_item_id": "23089111566",
            "name": "Hard Shell Taco Dinner",
            "description": "3 hard shell taco served...",
            "price_text": "$13.59",
            "raw_text": "Hard Shell Taco Dinner ... $13.59",
            "source_category_id": "23089111485"
          }
        ]
      }
    ]
  },
  "raw_artifacts": [
    "external-data/menu-scraping/camino_real_wyandotte/menus/raw/grubhub-scroll-extracted-menu-raw.json"
  ],
  "extraction_notes": {
    "method": "Grubhub scroll extraction",
    "canonicalized": false
  }
}
```

Keep prices as strings — Grubhub uses modifiers such as `$10.99+`. Preserve typos and marketplace wording in raw extraction; don't clean up names/descriptions here.

## Helper Script

If a raw extraction already has `sections[].items[]` but doesn't exactly match the shape above (missing fields, different key names, needs dedup), reshape it conservatively instead of hand-editing:

```bash
python .agents/skills/grubhub-menu-scraper-v2/scripts/normalize_grubhub_scroll_raw.py \
  --raw external-data/menu-scraping/<restaurant-name>/menus/raw/grubhub-scroll-extracted-menu-raw.json \
  --restaurant-slug <restaurant-name> \
  --restaurant-name "Restaurant Name" \
  --url "https://www.grubhub.com/restaurant/..." \
  --address "street, city, state zip" \
  --out external-data/menu-scraping/<restaurant-name>/menus/grubhub-menu-<restaurant-name>.json
```

It does not infer missing descriptions, normalize names, parse option groups, or canonicalize prices — it only reshapes and dedupes.

## Pitfalls

- Do not use the Grubhub search page as the menu source.
- Do not treat first-render content as complete — Grubhub keeps only part of the menu mounted at a time.
- Do not save full-page HTML as the primary artifact or extraction input; use `evaluate` to pull structured data directly. Full HTML is a debug-only fallback.
- Do not merge Grubhub output into aggregate DoorDash/Uber Eats/official-site files.
- Do not canonicalize with an LLM here; this skill produces raw source-specific menu JSON.
- "Best Sellers" (or similarly pinned) sections stay mounted across every scroll stop and legitimately duplicate items that also live in their real category (confirmed: 6 of 120 entries in the Camino Real capture are exactly this). Dedupe *within* each category/section by `(platform_item_id, name, price_text)`; do not dedupe globally across sections, or you'll wrongly drop the Best Sellers copy (or its real-category copy) of each of those items.
- A stale `sources.json` URL that 404s, redirects to a generic search page, or otherwise fails to render a real menu is not proof the restaurant has no Grubhub listing — fall back to a fresh Google discovery search (step 3 of Source Resolution) before concluding that, and correct the file with what you find.
- Do not derive price by regexing the full button text as the primary method — a description can legitimately contain a `$` amount (e.g. an accidentally-included in-store price), which the regex can't tell apart from the real price. Use the dedicated `[data-testid="menu-item-price"]` node first; only regex the button text if that node is missing.
