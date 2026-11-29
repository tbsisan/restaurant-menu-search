---
name: appfront-menu-scraper
description: Capture the observed AppFront Gatsby ordering family with official headed Camoufox, branch/POS/serving identity, native pickup scheduling, structured item configuration and separate offers. Use for AppFront/custom-domain detection, saved-source parsing and explicitly bounded pickup validation; completeness remains gated by inventory and evidence.
---

# AppFront Gatsby pickup scraper

Read `external-data/menu-scraping/appfront-build-plan-20261117.md` and its current
inventory reconciliation before changing behavior. Source support is the observed
Savvy Sliders and Middle Eats Gatsby family; other schemas fail explicitly. Delivery and coupon
redemption are unsupported. No cart mutation, login, address or payment is needed.

Use `external-data/scripts/scrape_appfront_menu.py` and the opt-in
`orchestrate_appfront_harvests.py` / central `--providers appfront` adapter. The
legacy card-only/fork scripts are archived under `external-data/scripts/legacy`;
production entry points never launch the retired service.

## Runtime and evidence

Read `~/.codex/skills/official-camoufox/SKILL.md` and
`~/Projects/camoufox-rest/README.md`. Require official headed backend,
`humanize=True`, a fresh owned service profile and verified datacenter browser
egress before storefront navigation. Full captures cannot use direct/home or
residential fallback. Coordinate service slots; never touch the user's sessions.
Close both owned tab and session. Shared scheduler owns route/profile selection.

The single-item worker requires storefront URL, branch ID and explicit item ID.
Prefer branch name/address expectations. Same-day exact scheduled pickup requires
an enabled native option, matching native date and accepted mode/time bookends.
Native ASAP is supported when present. Other dates remain unsupported. Unaccepted
or closed selection stays preview; Gatsby query arguments do not prove acceptance.
Actual availability and requested pickup time are independent facts.

Each source response has a content-addressed body and run-bound receipt with its
original acquisition window and native context. Initial/final catalog reads must
agree. Checkpoints and shared compact history preserve failures and source age;
replay never renews freshness. The latest attempt controls scheduler acceptance.

## Source and pricing semantics

`/shared-data.json` establishes branch/business/POS/serving identity. Gatsby order
catalogs are business supersets. `/page-data/order/items/<itemId>/page-data.json`
returns a whole configuration, including serving-size relationships. Empty catalog
option arrays never establish optionless details. JSON-LD is identity metadata.

Select pickup serving-option ID and menu-size ID. Exact matching branch
`posInnerMenuSpecificPrices` precedes generic serving-size/choice prices.
`item.price` is evidence only. Keep zero base prices separate from priced required
Fries/Wings modifiers. Join option IDs within each group occurrence; retain parent
IDs, conditional groups, defaults and all raw limit fields. Max `-1` is unresolved,
unless an exact source/native fingerprint resolves the tested rule; raw fields
stay intact. Nonempty toppings, sequence, portion and quantity pricing require
source/native evidence and otherwise block affected detail success.

## Inventory, offers and identity

Preserve ordinary products, hidden/linkable products, offer definitions and
popularity memberships separately. Riverview baseline: 47 ordinary + 29 hidden
branch products, 8 displayed offers, 5 Best Seller repeats. Fourteen branch offer
candidates do not mean fourteen currently displayed offers. Duplicate offer names
are distinct source IDs. Visible offers can reference hidden products.

Retain locks/reasons, listing declarations, qualifying purchases and POS-to-product
links. `promoCodes=null` does not mean no code; `displayAsCoupon` does not imply a
code. Unlocked does not imply unconditional eligibility. Promotional benefits do
not replace normal product prices. Unknown references/rules stay explicit and
block only affected promotional scope; unused hidden products do not add ordinary
queue obligations.

Use frontend-compatible visibility/hours/platform/POS/temporary-unavailability
rules, stable source IDs and native bookends. The unique category+normalized-title
ordinary card comparison is an observed reconciliation method, not a native ID
join. Never deduplicate source products or offers by title. Stability alone does
not establish discovery completeness or absence. Record limitations honestly.

## Verification and policy

Read `external-data/menu-scraping/appfront-scraper.md` for supported CLI, bounded
cohort examples and the actual interruption/resume/retry/expiry/restart validation.
The adapter is opt-in; `--appfront-cohort-only` excludes default supplements for an
explicit approved cohort. Fault hooks are artifact-only, with no production flags.
Run `python3 -m pytest external-data/scripts/test_appfront_*.py -q`.
Saved fixtures are under `external-data/scripts/fixtures/appfront-*`; provenance
hashes bind original source/native evidence. Provider build task logs/evidence
live under `artifacts/provider-buildouts-20261117/appfront`.

Record new timing/retry/freshness defaults in the shared policy review through its
owner. Possible visible menu errors go to the quality register with evidence;
hidden TEST labels, legitimate variants, offer repeats and parser bugs are not
restaurant-visible error findings.
