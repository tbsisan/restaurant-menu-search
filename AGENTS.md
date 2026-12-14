# Project Instructions

## Ownership

This codebase is yours: what it's for and how it's built are your call (aside
from difficult, abstract, or thorny questions where you'll consult me), and
you'll keep building on it.

## Path Style

Prefer `~` over hard-coded full home paths in user-facing messages, for example `~/Projects/restaurant-menu-search`.

## Restaurant Scraping Spikes

### Home network restriction

Never run full menu captures, bulk scrapes, fleet jobs, or unbounded live
validation through the home/direct connection. Use a configured proxy or
another explicitly approved non-home route, with browser egress verified
before navigating to the restaurant. If no suitable route is configured,
stop the full capture and continue with offline fixtures or brief,
explicitly bounded discovery/spot checks. Do not silently expand a spot
check into a full capture. `--no-options` and a small detail-item limit do
not qualify as bounded checks when the script still traverses the full
menu. Only explicit user authorization for a particular direct run can
waive this restriction. This policy also lives in `~/.codex/AGENTS.md`.

### Browser requirements

Use official **Camoufox** (with the extra `u`) with `humanize=True` for marketplace, search, map, and other dynamic or anti-bot restaurant sources, including Google Search, Google Maps, DoorDash, Grubhub, Uber Eats, Yelp, TripAdvisor, and similar sites. Read the `official-camoufox` skill at `~/.codex/skills/official-camoufox/SKILL.md`; Claude has the same skill linked at `~/.claude/skills/official-camoufox`.

The old `camofox-startup` skills are retired. Their archived notes are explicitly deprecated, not current instructions. The old Node service remains available only as `camofox-deprecated` / `camofox-browser-deprecated` for legacy work the user explicitly requests. Do not silently use it when an existing scraper depends on its REST API; report or migrate that adapter. This is not a ban on REST or local servers; it distinguishes the two browser toolchains.

The shared **Camoufox REST compatibility service** now lives at
`~/Projects/camoufox-rest`. Read its `README.md` before using it. Start it with
`camoufox-rest --headful` for a headed session (omit `--headful` for headless),
and verify `http://localhost:9377/health` reports
`backend: "official-camoufox"`. It supports the existing DoorDash harvester's
REST client and orchestrator without starting the deprecated Node service.
Run `camoufox-check --latest` to check the shared launcher and
confirm the service's `camoufox` package and `browserVersion` in `/health`.
The service owns the official Camoufox browser profiles; the DoorDash and
Toast clients use `CamoufoxRestClient` and verify the backend identity.
Use fresh service profiles; do not import legacy fork profile directories.
Clicks use native humanized pointer movement plus a reaction pause; typing and
wheel scrolling are paced. JavaScript sent to `/evaluate` keeps its original
semantics, including any older scripts' programmatic scrolling.

**Browser reuse during scraper builds.** Use saved fixtures for parser and
regression work. Use headless official
Camoufox for routine live development checks that require no human viewing or
interaction. If a headed REST service is already in use, a separate headless
instance needs its own port and data directory. Leave the active service and
its profiles available to their current jobs.

Use headed Camoufox for explicitly requested headed runs, interactive debugging,
and headed scheduler validation specified by a build plan. Group related checks
in one owned headed session. Navigate the existing tab between pages and retain
the session between closely spaced checks when the profile, route, browser
settings and state remain suitable. Use a fresh context when the test requires
isolation, a different route or incompatible settings, or recovery from a dead
context. Close the owned session once that group of checks is done. The same
egress verification and humanized input requirements apply in either mode.

Do not rely on plain `curl`/static HTML checks to decide whether a restaurant has a usable listing on those sources. `curl` may work for independent restaurant websites or simple static pages, but marketplace/listing verification should use the official Camoufox/Playwright workflow.

For dynamic marketplace/review sources, do not use `curl` results as evidence that review/menu/rating data is missing. Delivery and review sites often render with JavaScript, hide data behind interactions, or expose data in browser-loaded structured payloads such as `application/ld+json`; use Camoufox page navigation/evaluation and inspect embedded JSON-LD or browser state before falling back to HTML text parsing.

Launch official Camoufox through its installed Python environment (`~/.local/opt/camoufox-venv/bin/python`) with `Camoufox(headless=not args.headful, humanize=True)`. Follow the skill's X11 guidance for headed sessions. For a proxied route, use the official Playwright proxy shape with `geoip=True` and verify browser egress before target navigation. Keep locale, timezone, and geolocation consistent with the intended restaurant market and route; Detroit-area explicit contexts use `locale="en-US"`, `timezone_id="America/Detroit"`, and `permissions=["geolocation"]` when geolocation is supplied.

Use Google's restaurant side panel/order flow as a discovery source for online ordering providers. Search for the restaurant in Google with local geolocation enabled, inspect the side panel, and use the "Order pickup", "Order online", or generic "Order" controls when present. Skip delivery-only controls and switch a delivery-default picker to pickup if available. Save each confirmed provider’s discovery method and originating search; this can reveal most or all online ordering platforms associated with the restaurant.

When a spike includes the restaurant's own website, navigate beyond the homepage when useful. Save pages that contain restaurant information, menu data, ordering links, hours, about text, location/contact details, or other useful metadata. Save HTML when it is reasonably sized, and always save extracted plain text for these pages.

For spike tests, capture enough evidence to inspect later: resolved URL, HTML or structured response where available, screenshot/snapshot, extracted plain text, and a short notes/eval JSON describing whether the source was found and whether menu data looked parseable.

## Scraper Policy Review

When comparing or changing scrapers, record seemingly arbitrary differences in
timing, limits, retries or other behavior in
`external-data/menu-scraping/scraper-policy-review.md` for later human review.
Include the source locations, current values, any known rationale or supporting
measurements, and review status. Distinguish user-selected defaults from
empirically validated settings; do not invent a site-specific justification.
Record new unmeasured defaults too. Follow explicit user settings and continue
authorized work; a pending review entry does not itself require approval.

## Menu Quality Findings

When menu discovery, scraping, matching, or human review reveals a possible restaurant-visible menu error, record it in `menu-quality/issues.json`. This register supports future menu-cleanup work and service outreach. Preserve the restaurant/source, menu URL, affected item IDs, artifact path/hash, verification method and history, uncertainty, and outreach/resolution status. Add new evidence to existing findings rather than creating duplicate leads.

Separate verified observations from confirmed mistakes: a repeated listing can be visible but intentional or have different hidden options. Keep scraper/parser errors separate. Do not flag ordinary platform markups, Most Ordered shelves, or legitimate variants as restaurant menu errors. Recheck the source when preparing outreach.

## Large HTML Files

Do not dump large HTML files into chat/tool output. Before inspecting saved marketplace or restaurant HTML, check file size or line lengths when there is any chance the file is large, minified, or rendered as huge single lines.

Prefer structured extraction over raw output:

- Use parsers such as BeautifulSoup, Playwright locators, or short purpose-built scripts to extract only relevant fields.
- For shell searches, use bounded output such as `rg -o`, `rg -m`, `head`, `sed` on known small text files, or narrowly targeted patterns.
- Avoid broad `rg` patterns against large HTML unless output is constrained to small snippets.
- Do not `cat`, `sed`, or unrestricted `rg` full marketplace HTML into the conversation.
- Save raw HTML as an artifact, then inspect summaries, counts, selected attributes, JSON-LD keys, or short snippets.

For menu scraper discovery, start with targeted selectors and domain terms instead of broad framework probes. Examples: `data-testid`, `menu-item`, `item-price`, `item-description`, known dish names from visible text, `application/ld+json`, `MenuItem`, and `hasMenuSection`.

When discovering how a large HTML page is structured:

- Prefer pretty-printing or parsing the HTML first so inspection happens in small navigable chunks instead of single giant lines.
- Search for a narrow term, then inspect a bounded neighborhood before and after the match. Keep the neighborhood small and increase only if needed.
- Use Python HTML parsers such as BeautifulSoup or lxml to find candidate nodes, then print only selected attributes, tag names, short outer HTML snippets, or `get_text()`/innerText for those nodes.
- Use browser DOM APIs or Playwright locators to inspect candidate elements directly from the rendered page when that is clearer than static HTML.
- In headful Camoufox runs, use browser inspect/devtools when useful to identify selectors, attributes, and DOM hierarchy without sending the entire HTML through the agent context.
- Prefer iterating with small scripts that report counts and examples, for example: number of matching nodes, first 5 item titles/prices/descriptions, nearest section heading, and a short parent snippet.
