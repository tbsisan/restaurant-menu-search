#!/usr/bin/env python3
"""Scrape a Toast Online Ordering menu via the official Camoufox REST compatibility service.

Companion to parse_toast_menu.py, which folds the "Featured Items" rollup
into its real category by durable item id. In addition to the card inventory,
this script reads GraphQL modifier trees for every distinct item or, in its
resumable incremental mode, a deliberately small per-section batch. Use
--options-method dom only for an explicit legacy dialog fallback:
{"result": [{item_id, section, name, description, price, option_groups}, ...]}.

Confirmed live against The Taco Company
(https://tacocompanyusa.com/order?diningOption=takeout, same DOM whether
loaded from the restaurant's own domain or the toasttab.com mirror):

- Menu-wide JSON-LD supplies item and category UUIDs; rendered cards supply
  names/descriptions/prices. Embedded Apollo location state and the visitor
  session script bind GraphQL requests to the active ordering page.
- Both standalone links and buttons inside a menu-item-card carry the
  add-to-cart-<uuid> test ID. The Featured Items copy shares that ID with
  the regular item. Read the text from the card, not the overlay button.
  - Name: .headerText inside an h3.
  - Description: [data-testid="item-content-description"].
  - Price: .price.
- Only h3 elements outside item cards can introduce a category.
- No item lazy loading or virtualization was observed, including subsequent
  live checks of 230- and 269-item menus through the entire page.
- A closed/"scheduled orders only" restaurant shows a non-blocking inline
  banner ("Only accepting scheduled orders"), not a modal - confirmed live
  while this restaurant was actually outside its hours, so there's nothing
  to dismiss before scraping.
- Default option capture uses MenuItemDetails/doMenuItem GraphQL responses,
  retaining nested groups, selection limits, price modes and raw receipts.
  Explicit legacy DOM mode opens a `[role="dialog"]` configuration modal. Each
  `[data-testid="selection-list"]` is one modifier group; its `.modSectionTitle`
  and `.modSectionSubtitle` supply the group title and Required/Optional state,
  while the native checkbox/radio inputs and their labels supply choices and
  prices. Confirmed against Tru Pizza Co.'s Build Your Own Regular Handtossed.

Requires camoufox-rest running (start `camoufox-rest --headful` for a headed
session). The service must report backend `official-camoufox` at /health.
"""

from __future__ import annotations

from scrape_network_policy import require_capture_proxy

import argparse
import copy
import json
import math
import sys
import time
import uuid
from datetime import datetime,timezone
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, unquote, urlsplit
from zoneinfo import ZoneInfo

import requests

from camoufox_rest_client import (
    CamoufoxRestClient as SharedCamoufoxRestClient, ProxyVerificationError, run_capture_cli,
    direct_egress_ip, parse_ip as parse_public_ip,  # Compatibility exports for saved investigation scripts.
)
from camoufox_rest_health import read_proxy_environment as proxy_from_environment
from menu_capture_storage import atomic_json, capture_lock, read_artifact, CaptureLockedError, CheckpointError
from menu_capture_control import Pacing, run_capture
from menu_observation_history import read_history
from menu_ratings import toast_restaurant
from toast_capture_control import (
    Pacer, ToastBatchError, CONTROL_DELAYS, MAX_OPEN_ATTEMPTS, MAX_CAPTURE_ATTEMPTS,
    operation_attempt, detail_attempt, describe_attempt,
)
from toast_discovery import (snapshot_expression, discover_menu, same_discovery,
                             branded_order_signature, hosted_order_redirect)
import toast_observation_history as observations
from menu_browser_interactions import (
    PAGE_IDENTITY_JS, page_challenge_signal, poll_until, owned_dialog, InteractionError,
)
from toast_browser_interactions import (
    ITEM_CONTROL_SELECTOR, MENU_DOM_JS, PREPARE_ITEM_FOR_CLICK_JS, ANY_DIALOG_OPEN_JS, ToastItemDialog,
    browser_read_failure, wait_for_toast_challenge,
    prepare_item_for_click, prepare_item_target, wait_for_menu,
)
from menu_options_storage import compact_toast_document, expand_toast_document
from toast_capture_storage import (
    SCHEMA_VERSION, STORAGE_ERROR_EXIT_CODE, checkpoint_lock_path,
    read_toast_checkpoint, validate_toast_checkpoint,
)
from toast_options_api import (
    capture_options as capture_api_options, OptionsCaptureError,
    METHOD as API_OPTIONS_METHOD,
)
from toast_harvest_state import (
    FEATURED_ITEMS, MODAL_CAPTURED, MODAL_CONFIRMED_OPTIONLESS, MODAL_FAILED,
    MAX_MODAL_ATTEMPTS, MODAL_OUTCOME_FIELDS, modal_outcome, modal_attempts,
    compact_modal_outcome, canonical_menu_entries, sample_incremental_items,
    valid_outcomes, failed_outcomes, preserve_history, select_batch, progress,
)
from toast_full_catalog import capture_full_catalog
from toast_daypart import (
    TOAST_SCHEDULE_STATE_JS,
    assess_toast_dayparting,
    extract_jsonld_menus,
    extract_ordering_state_schedule,
    infer_toast_live_slice,
    load_ledger_valid_outcomes,
    publish_merged_toast_slice,
    sweep_toast_dayparts,
    write_toast_daypart_assessment,
)


MENU_INVENTORY_JS = r"""
(() => {
  const {items, headings} = __MENU_DOM__;
  const cards = items.map(({card, item_id, section, section_id}) => ({
    item_id, section, section_id,
    name: card.querySelector('.headerText')?.textContent.trim() ?? null,
    description: card.querySelector('[data-testid="item-content-description"]')?.textContent.trim() ?? '',
    price: card.querySelector('.price')?.textContent.trim() ?? null
  }));
  return {cards, headings};
})()
""".strip().replace('__MENU_DOM__', MENU_DOM_JS)

EXTRACT_MENU_JS = f"JSON.stringify({MENU_INVENTORY_JS}.cards)"


EXTRACT_MODAL_JS = r"""
(function() {
  const dialog = document.querySelector('[role="dialog"][data-toast-scraper-dialog]');
  if (!dialog) return null;
  const clean = function(value) { return String(value || '').replace(/\s+/g, ' ').trim(); };
  const money = function(value) {
    const match = clean(value).match(/(?:\+\s*)?\$(\d+(?:\.\d{2})?)/);
    return match ? Number(match[1]) : 0;
  };
  const groups = Array.from(dialog.querySelectorAll('[data-testid="selection-list"]'))
    .map(function(group) {
      const subtitle = clean(group.querySelector('.modSectionSubtitle')?.textContent);
      const controls = Array.from(group.querySelectorAll('input[type="checkbox"], input[type="radio"]'));
      const options = controls.map(function(input) {
        const label = input.id ? group.querySelector('label[for="' + CSS.escape(input.id) + '"]') : null;
        const text = clean(label?.textContent || input.name || '');
        const price = money(text);
        const name = clean(text.replace(/(?:\+\s*)?\$\d+(?:\.\d{2})?/g, '')) || clean(input.name).replace(/^[^-]+-/, '');
        return { name: name, price: price, control: input.type };
      });
      return {
        group: clean(group.querySelector('.modSectionTitle h3')?.textContent),
        subtitle: subtitle,
        required: /required/i.test(subtitle) && !/optional/i.test(subtitle),
        selection: controls.some(function(input) { return input.type === 'radio'; }) ? 'single_select' : 'multi_select',
        options: options,
      };
    })
    .filter(function(group) { return group.group || group.options.length; });
  return {
    title: clean(dialog.querySelector('[data-testid="modal-content"] h1, [data-testid="modal-content"] h2, .itemModal h1, .itemModal h2')?.textContent),
    option_groups: groups,
  };
})()
""".strip()


# Toast mounts the dialog shell before it mounts modifier rows.  Waiting only
# for ``[role=dialog]`` therefore races the real form and can record a false
# empty option list.  A modal without modifiers reaches the bounded timeout and
# is still recorded as an empty configuration; a modal with choices is held
# until its native control rows are present.
MODAL_OPTION_INPUTS_READY_JS = r"""
Boolean(document.querySelector(
  '[role="dialog"][data-toast-scraper-dialog] [data-testid="selection-list"] input[type="checkbox"], '
  + '[role="dialog"][data-toast-scraper-dialog] [data-testid="selection-list"] input[type="radio"]'
))
""".strip()


# Toast's restaurant-branded order domains use the same DOM contract as its
# order.toasttab.com mirror. This small, read-only signature is deliberately
# stronger than merely matching a familiar ``/order/<slug>`` URL: it combines
# an actual Toast fulfillment control and an item-card selector with either
# Toast-hosted application assets or a verified Toast-hosted order route.
TOAST_ORDER_PAGE_SIGNATURE_JS = r"""
JSON.stringify({
  readyState: document.readyState,
  hasFulfillmentPanel: Boolean(document.querySelector('[data-testid="fulfillment-panel"]')),
  hasItemCard: Boolean(document.querySelector(__CONTROLS__)),
  hasToastAsset: Array.from(document.scripts).some(function(script) {
    return /(?:^|\.)toast(?:tab)?\.com(?:\/|$)/i.test(script.src || '');
  }),
  title: document.title || ''
})
""".strip().replace('__CONTROLS__', json.dumps(ITEM_CONTROL_SELECTOR))


DISCOVERY_SNAPSHOT_JS = snapshot_expression(MENU_INVENTORY_JS, TOAST_ORDER_PAGE_SIGNATURE_JS)


class CamoufoxRestClient(SharedCamoufoxRestClient):
    """Shared transport with the historical boolean-wait convenience method."""

    def wait_for_expression(self, tab_id: str, expression: str, timeout_seconds: float = 10) -> bool:
        return poll_until(lambda: self.evaluate(tab_id, expression), ready=lambda value: value is True,
                          timeout_s=timeout_seconds).ready


def toast_target_identity(url: str) -> tuple[str, str] | None:
    """Return the exact origin/path identity used for an unredirected Toast tab."""
    parsed = urlsplit(url)
    if not parsed.scheme or not parsed.netloc:
        return None
    return parsed.netloc.lower(), parsed.path.rstrip("/") or "/"


def toast_order_slug(url: str) -> str | None:
    """Extract Toast's durable restaurant slug from a standard order route."""
    parsed = urlsplit(url)
    parts = [unquote(part).strip().casefold() for part in parsed.path.split("/") if part]
    if len(parts) < 2 or parts[-2] not in {"online", "order"} or not parts[-1]:
        return None
    return parts[-1]


def is_toasttab_order_host(url: str) -> bool:
    """Whether a discovery URL is the Toast-owned order mirror."""
    return urlsplit(url).hostname == "order.toasttab.com"


def toast_order_page_signature(client: CamoufoxRestClient, tab_id: str) -> dict[str, Any]:
    """Return the minimal DOM evidence that a branded page is still Toast."""
    try:
        signature = client.evaluate(tab_id, TOAST_ORDER_PAGE_SIGNATURE_JS)
    except requests.RequestException as exc:
        return browser_read_failure(exc)
    if not isinstance(signature, dict):
        return {"status": "invalid_signature", "detail": str(signature)}
    return signature


def verify_tab_target(client: CamoufoxRestClient, tab_id: str, source_url: str) -> dict[str, Any]:
    """Verify an exact Toast target or its verified same-slug branded redirect.

    Toast can route ``order.toasttab.com/online/<slug>`` to a restaurant's own
    domain at ``/order/<slug>``. The destination is accepted only when that
    slug matches and the order-page signature verifies the destination.
    """
    try:
        state = client.evaluate(tab_id, PAGE_IDENTITY_JS)
    except requests.RequestException as exc:
        return browser_read_failure(exc)
    observed = state.get("url") if isinstance(state, dict) else None
    if not isinstance(observed, str) or not observed:
        return {"status": "invalid_url", "detail": str(state)}
    challenge = page_challenge_signal(observed, state.get("title"))
    if challenge:
        return {"status": "challenge_pending", "reason": challenge}
    expected_identity = toast_target_identity(source_url)
    observed_identity = toast_target_identity(observed)
    if expected_identity is not None and expected_identity == observed_identity:
        return {"status": "match", "url": observed}
    expected_slug = toast_order_slug(source_url)
    observed_slug = toast_order_slug(observed)
    if is_toasttab_order_host(source_url) and expected_slug and expected_slug == observed_slug:
        signature = toast_order_page_signature(client, tab_id)
        if signature.get("status") == "unreachable":
            return signature
        sig_challenge = page_challenge_signal(observed, signature.get("title"))
        if sig_challenge:
            return {"status": "challenge_pending", "reason": sig_challenge}
        if branded_order_signature(source_url, observed, signature):
            return {
                "status": "match",
                "url": observed,
                "redirect": "verified_toast_branded_domain",
            }
        return {
            "status": "mismatch",
            "expected": source_url,
            "observed": observed,
            "reason": "same_slug_redirect_lacks_toast_order_page_signature",
            "signature": signature,
        }
    return {
        "status": "mismatch",
        "expected": source_url,
        "observed": observed,
    }


def verify_or_wait_branded_target(
    client: CamoufoxRestClient,
    tab_id: str,
    source_url: str,
    *,
    timeout_s: float = 15.0,
    poll_s: float = 0.5,
) -> dict[str, Any]:
    """Wait for challenge clearance or branded hydration before accepting a tab."""
    def hydrating(identity):
        signature = identity.get("signature", {})
        return (
            identity.get("reason") == "same_slug_redirect_lacks_toast_order_page_signature"
            and (signature.get("readyState") == "loading" or signature.get("hasToastAsset") is True
                 or hosted_order_redirect(source_url, identity["observed"]))
        )

    def read():
        return verify_tab_target(client, tab_id, source_url)

    def verify():
        identity = read()
        if hydrating(identity):
            identity = poll_until(read, ready=lambda value: not hydrating(value),
                                  timeout_s=timeout_s, poll_s=poll_s).value
        return identity

    identity = verify()
    if identity.get("status") == "challenge_pending":
        waited = wait_for_toast_challenge(verify, lambda value: value.get("status") == "challenge_pending", identity)
        identity = waited.value
        if not waited.ready:
            identity = {**identity, "status": "challenge_timeout"}
    return identity


def recover_tab(
    client: CamoufoxRestClient,
    source_url: str,
    lat: float,
    lon: float,
    timezone_id: str,
) -> str | None:
    """Recover a gone Toast tab without changing the warmed profile/session.

    An existing tab is used only if its live URL identifies the requested order
    page. A wrong tab is left untouched rather than risking a user's browsing
    state. When no tab remains, the exact same client/proxy contract opens a
    replacement and verifies the page before the item loop resumes.
    """
    try:
        existing = client.current_tab()
    except (requests.RequestException, ValueError):
        # An unavailable inventory is not evidence that the old tab is gone.
        print('  cannot inspect existing Toast tabs; leaving the profile untouched', file=sys.stderr)
        return None
    if existing:
        identity = verify_or_wait_branded_target(client, existing, source_url)
        if identity.get("status") == "match":
            return existing
        print(f"  refusing existing tab during recovery: {identity}", file=sys.stderr)
        return None
    print("  tab gone - reopening Toast order page", file=sys.stderr)
    tab_id = None
    try:
        tab_id = client.open_tab(source_url, lat, lon, timezone_id)
        client.wait(tab_id, timeout_ms=25000)
        identity = verify_or_wait_branded_target(client, tab_id, source_url)
        if identity.get("status") != "match":
            raise RuntimeError(f"Recovered tab did not match requested Toast page ({identity})")
        wait_for_menu(client, tab_id, EXTRACT_MENU_JS)
    except (requests.RequestException, ProxyVerificationError, RuntimeError) as exc:
        print(f"  reopen failed: {exc}", file=sys.stderr)
        if tab_id:
            client.close_tab(tab_id)
        return None
    identity = verify_or_wait_branded_target(client, tab_id, source_url)
    if identity.get("status") != "match":
        print(f"  recovered tab did not match requested Toast page: {identity}", file=sys.stderr)
        client.close_tab(tab_id)
        return None
    return tab_id


def recover_capture_context(client, tab_id, args, expected_entries=None):
    """Restore only our verified Toast tab and the frozen card/pricing inventory."""
    if not client.proxy:
        return None
    created = None
    try:
        existing = client.current_tab()
        if existing:
            if existing != tab_id or client.route_verified is not True:
                return None
            if verify_or_wait_branded_target(client, existing, args.url).get('status') != 'match':
                return None
            restored = existing
            client.refresh(restored)
        else:
            restored = created = client.open_tab(args.url, args.latitude, args.longitude, args.timezone)
        if client.route_verified is not True:
            raise RuntimeError('Recovered Toast proxy route was not verified')
        client.wait(restored, timeout_ms=15000)
        identity = verify_or_wait_branded_target(client, restored, args.url)
        if identity.get('status') != 'match':
            raise RuntimeError('Recovered Toast restaurant changed')
        fresh, _ = discover_menu(client, restored, DISCOVERY_SNAPSHOT_JS, args.output, args.url, identity['url'],
                                 policy=getattr(args, 'discovery_policy', None),
                                 on_observation=observations.observer(args.output,args.url,args.timezone,phase='recovery',
                                     run_id=getattr(args,'_toast_observation_run_id',None)))
        if verify_or_wait_branded_target(client, restored, args.url).get('status') != 'match':
            raise RuntimeError('Recovered Toast restaurant changed')
        observed = client.evaluate(restored, 'location.href')
        requested_mode = parse_qs(urlsplit(args.url).query).get('diningOption')
        if requested_mode and parse_qs(urlsplit(observed).query).get('diningOption') != requested_mode:
            raise RuntimeError('Recovered Toast dining option changed')
        if expected_entries is not None:
            def signature(entries):
                return {str(entry['item_id']): tuple(entry.get(field) for field in ('name', 'price', 'section'))
                        for entry in canonical_menu_entries(entries)}
            if signature(fresh) != signature(expected_entries):
                raise RuntimeError('Recovered Toast inventory or pricing changed')
        client._toast_options_context = None
        return restored
    except BaseException as error:
        if created:
            client.close_tab(created)
        if isinstance(error, (requests.RequestException, RuntimeError, ValueError)):
            return None
        raise


def capture_item_modal(
    client: CamoufoxRestClient, tab_id: str, item_id: str, section: str | None,
    *, expected_name: str | None = None, on_capture=None, pacing=None,
) -> dict[str, Any]:
    """Read only our item dialog; checkpoint/read pauses may run before cleanup."""
    target = prepare_item_target(client, tab_id, item_id, section)
    if target is None:
        return failed_modal_outcome("item card not found")
    dialog = ToastItemDialog(client, tab_id)
    with owned_dialog(is_open=dialog.any_open, open_dialog=lambda: dialog.open(target['selector']),
                      cleanup=dialog.close):
        result = poll_until(dialog.read, ready=lambda state: state['present'] and state['has_content'] and bool(state['title']), timeout_s=10)
        if not result.ready:
            return failed_modal_outcome("configuration modal did not open or hydrate")
        # Keep Toast's existing 2s control wait plus 1s late/optionless check.
        controls = poll_until(lambda: client.evaluate(tab_id, MODAL_OPTION_INPUTS_READY_JS),
                              ready=lambda value: value is True, timeout_s=2)
        extracted = client.evaluate(tab_id, EXTRACT_MODAL_JS)
        if not controls.ready and (not isinstance(extracted, dict) or not extracted.get('option_groups')):
            (pacing or Pacing(CONTROL_DELAYS)).pause('optionless')
            extracted = client.evaluate(tab_id, EXTRACT_MODAL_JS)
        current = dialog.read()
        if not current['present'] or not isinstance(extracted, dict) or not isinstance(extracted.get('option_groups'), list):
            raise InteractionError('Toast item dialog disappeared or returned invalid options')
        name = expected_name or target.get('name')
        clean = lambda value: ' '.join(value.split()).casefold()
        if name and clean(current['title']) != clean(name):
            raise InteractionError('Wrong Toast item dialog opened')
        if current['other_dialogs']:
            raise InteractionError('Unrecognized dialog appeared during Toast item capture')
        outcome = successful_modal_outcome(extracted)
        if on_capture:
            on_capture(outcome)
        return outcome


def capture_item_options(client, tab_id, entry, raw_dir, method='graphql', *, on_capture=None, pacing=None):
    """Keep capture outcomes compatible with existing batches and supervisors."""
    if method == 'dom':
        def captured(outcome):
            outcome.update(option_capture_method='toast_dom', option_tree_complete=False,
                           options_scope='initially_rendered_dialog')
            if on_capture:
                on_capture(outcome)
        outcome = capture_item_modal(client, tab_id, str(entry['item_id']), entry.get('section'),
                                     expected_name=entry.get('name'), on_capture=captured, pacing=pacing)
        return {**outcome, 'option_capture_method': 'toast_dom', 'option_tree_complete': False,
                'options_scope': 'initially_rendered_dialog'}
    try:
        return successful_modal_outcome(capture_api_options(client, tab_id, entry, raw_dir))
    except OptionsCaptureError as error:
        if error.fatal:
            # A stale session/query recipe is not a failure of every menu item.
            # The initial incomplete checkpoint already preserves this batch.
            raise ToastBatchError('Toast GraphQL unavailable/rejected; checkpoint saved. '
                                  'Inspect the API receipt/context before resuming.',
                                  kind=str(error), artifact=error.artifact) from error
        outcome = failed_modal_outcome(str(error))
        outcome.update(option_capture_method=API_OPTIONS_METHOD, option_tree_complete=False)
        if error.artifact:
            outcome['option_raw_artifact'] = error.artifact
        return outcome


def write_checkpoint(
    path: Path,
    source_url: str,
    final_url: str,
    entries: list[dict[str, Any]],
    complete: bool,
    options_captured: bool = True,
    harvest: dict[str, Any] | None = None,
    *,
    restaurant: dict[str, Any] | None = None,
    daypart_coverage: dict[str, Any] | None = None,
    daypart_assessment: dict[str, Any] | None = None,
) -> dict[str, str]:
    """Persist a valid raw Toast response after every acquisition step.

    ``options_captured`` records whether the per-item configuration modals were
    opened at all.  Without it a ``--no-options`` run is indistinguishable from
    a run where every item genuinely has no modifiers: both leave the entries
    with no ``option_groups`` key.  A consumer must be able to tell "not asked
    for" apart from "asked for and empty".
    """
    document: dict[str, Any] = {
        "schema_version": SCHEMA_VERSION,
        "source_url": source_url,
        "final_url": final_url,
        "complete": complete,
        "options_captured": options_captured,
        "result": entries,
    }
    captured = [entry for entry in entries if modal_outcome(entry) in (MODAL_CAPTURED, MODAL_CONFIRMED_OPTIONLESS)]
    document['option_capture_methods'] = sorted({entry.get('option_capture_method') or 'legacy_dom' for entry in captured})
    identified = [entry for entry in entries if entry.get('item_id')]
    document['option_trees_complete'] = bool(identified) and all(
        entry.get('option_tree_complete') is True for entry in identified)
    if restaurant:
        document["restaurant"] = restaurant
    if harvest is not None:
        document["harvest"] = harvest
    if daypart_coverage is not None:
        document["daypart_coverage"] = daypart_coverage
    if daypart_assessment is not None:
        document["daypart_assessment"] = daypart_assessment
    validate_toast_checkpoint(document)
    return atomic_json(path, compact_toast_document(document))


def load_checkpoint_document(path: Path, source_url: str) -> tuple[dict[str, Any] | None, str | None]:
    """Read a compatible Toast option checkpoint, or explain why it is unusable."""
    try:
        doc = read_toast_checkpoint(path, source_url=source_url)
    except CheckpointError as exc:
        return None, exc.reason
    if doc is None:
        return None, None
    if not doc.get("options_captured", True):
        # A --no-options artifact has no modifier data to resume from.
        return None, "checkpoint_has_no_captured_options"
    return doc, None


def apply_modal_outcome(entries_by_item_id: dict[str, list[dict[str, Any]]], item_id: str, outcome: dict[str, Any]) -> None:
    """Replace a modal outcome on every duplicate Toast card for one item."""
    for duplicate in entries_by_item_id.get(item_id, []):
        for key in MODAL_OUTCOME_FIELDS:
            duplicate.pop(key, None)
        duplicate.update(outcome)


def successful_modal_outcome(extracted: dict[str, Any] | None) -> dict[str, Any]:
    """Turn a settled modal extraction into an explicitly successful outcome."""
    extracted = extracted or {}
    groups = extracted.get("option_groups")
    outcome: dict[str, Any] = {key: extracted[key] for key in MODAL_OUTCOME_FIELDS if key in extracted}
    outcome['option_groups'] = groups if isinstance(groups, list) else []
    outcome["modal_capture_status"] = (
        MODAL_CAPTURED if outcome["option_groups"] else MODAL_CONFIRMED_OPTIONLESS
    )
    return outcome


def failed_modal_outcome(error: str, previous: dict[str, Any] | None = None) -> dict[str, Any]:
    """Record a failed modal attempt without letting it masquerade as success."""
    return {
        "option_groups": [],
        "modal_capture_status": MODAL_FAILED,
        "modal_error": error,
        "modal_attempts": modal_attempts(previous or {}) + 1,
    }


def load_previous_options(
    path: Path, source_url: str
) -> tuple[dict[str, dict[str, Any]], str | None]:
    """Reuse only safely completed modal captures from the same menu URL.

    A result is complete when it has non-empty option groups or the scraper
    explicitly confirmed that the hydrated modal had no option groups.  Failed
    modal attempts are intentionally excluded here; the incremental loader
    separately gives each one a single retry.
    """
    doc, rejection = load_checkpoint_document(path, source_url)
    if rejection or doc is None:
        return {}, rejection
    return valid_outcomes(doc), None


def load_modal_failures(path: Path, source_url: str) -> tuple[dict[str, dict[str, Any]], str | None]:
    """Load failed modal attempts so a resume can retry each item once.

    Failures remain in the raw artifact even after their retry budget is spent.
    They are not treated as completed captures and therefore keep the overall
    harvest incomplete.
    """
    doc, rejection = load_checkpoint_document(path, source_url)
    if rejection or doc is None:
        return {}, rejection
    return failed_outcomes(doc), None


def load_incremental_checkpoint(
    path: Path,
    source_url: str,
    *,
    per_section: int | None,
    mean_per_section: float | None,
) -> tuple[dict[str, dict[str, Any]], list[str], int | None, str | None]:
    """Load prior captured options plus the one unfinished Toast batch.

    Saved item IDs are authoritative. New sampling parameters apply only after
    the outstanding batch retires, including when the supervisor jitters means.
    """
    previous, rejection = load_previous_options(path, source_url)
    if rejection or not path.exists():
        return previous, [], None, rejection
    document, rejection = load_checkpoint_document(path, source_url)
    if rejection or document is None:
        return previous, [], None, rejection
    selection = ((document.get("harvest") or {}).get("selection") or {})
    if not isinstance(selection, dict) or selection.get("kind") != "incremental_per_section":
        return previous, [], None, "checkpoint_has_no_incremental_selection"
    active_ids = selection.get("active_batch_item_ids")
    if not isinstance(active_ids, list) or not all(isinstance(item_id, str) for item_id in active_ids):
        return previous, [], None, "checkpoint_invalid_active_batch"
    seed = selection.get("active_batch_seed")
    return previous, active_ids, seed if isinstance(seed, int) else None, None


def scrape(args: argparse.Namespace) -> None:
    try:
        proxy = proxy_from_environment()
        client = CamoufoxRestClient(args.server, args.user, proxy)
    except (RuntimeError, ValueError) as exc:
        print(f"Invalid proxy configuration: {exc}", file=sys.stderr)
        sys.exit(2)
    require_capture_proxy(getattr(client, "proxy", None), "Toast full capture")
    # Protect the whole read/modify/write run, including --no-resume and the
    # final complete publication. Damage or a different URL must never be
    # mistaken for an absent checkpoint and silently replaced.
    with capture_lock(checkpoint_lock_path(args.output)):
        checkpoint = read_toast_checkpoint(args.output, source_url=args.url)
        _scrape_locked(args, client, checkpoint)


def _scrape_locked(args: argparse.Namespace, client: CamoufoxRestClient,
                   checkpoint: dict[str, Any] | None) -> None:
    ZoneInfo(args.timezone)
    observations.prepare_history(args.output,args.url,checkpoint)
    if client.proxy:
        print("Proxy configured; verifying browser egress before opening Toast.")

    timing = Pacing({**CONTROL_DELAYS, **getattr(args, 'delay_overrides', {})})
    open_timing = Pacing({'retry': timing.delays['open_retry']})
    run_id=uuid.uuid4().hex
    args._toast_observation_run_id=run_id
    journal = {'schema_version':1,'source_url':args.url,'stages':{},'run_id':run_id,
               'status':'running','started_at':datetime.now(timezone.utc).isoformat()}
    journal_path = Path(str(args.output.resolve()) + '.attempts.json')
    tab_id = None
    frozen_entries = None
    restaurant = {}
    harvest = None
    atomic_json(journal_path,journal)

    def restore(diagnostic):
        nonlocal tab_id
        recovered = recover_capture_context(client, tab_id, args, frozen_entries)
        if recovered is None:
            return False
        tab_id = recovered
        return True

    def stage(name, operation, *, opening=False):
        def checkpoint_stage(packet, attempts):
            journal['stages'][name] = {'attempts': attempts}
            if harvest is not None:
                harvest['control_stages'] = copy.deepcopy(journal['stages'])
                write_checkpoint(args.output, args.url, final_url, entries, complete=False,
                                 options_captured=capture_options, restaurant=restaurant, harvest=harvest)
            atomic_json(journal_path, journal)
        def attempt_stage():
            packet = operation_attempt(operation)
            if opening:
                # open_tab cleans up failed new tabs itself. The next attempt
                # creates/verifies a new one; it restores no existing context.
                packet['diagnostic']['recovery_required'] = False
            return packet
        result = run_capture(attempt_stage, describe_attempt, checkpoint_stage,
                             max_attempts=MAX_OPEN_ATTEMPTS if opening else MAX_CAPTURE_ATTEMPTS,
                             pacing=open_timing if opening else timing,
                             recover=None if opening else restore)
        if result.attempts[-1]['outcome'] != 'success':
            if isinstance(result.value.get('error'), (InteractionError, ProxyVerificationError, ToastBatchError)):
                raise result.value['error']
            raise RuntimeError(f'Toast {name} failed ({result.stop_reason}); checkpoint saved, rerun to resume') from result.value.get('error')
        return result.value['value']

    # Stage diagnostics are separate from the menu checkpoint, preserving any
    # earlier inventory/receipts even when navigation never succeeds.
    try:
        if not client.health():
            print(f"Camoufox REST service unavailable or not using the official backend at {args.server}. Start camoufox-rest --headful (or camoufox-rest for headless).", file=sys.stderr)
            sys.exit(2)
        tab_id = stage('open', lambda: client.open_tab(args.url, args.latitude, args.longitude, args.timezone), opening=True)
        stage('initial_wait', lambda: client.wait(tab_id, timeout_ms=15000))

        def check_target():
            identity = verify_or_wait_branded_target(client, tab_id, args.url)
            if identity.get('status') == 'unreachable':
                raise requests.ConnectionError(
                    f"Toast target could not be inspected ({identity.get('error_type')}, HTTP {identity.get('http_status')})"
                )
            if identity.get('status') == 'challenge_timeout':
                raise ToastBatchError(
                    f"Toast page challenge timed out ({identity['reason']}).", kind='challenge_timeout',
                )
            if identity.get('status') != 'match':
                detail = (
                    f"reason={identity.get('reason') or identity.get('status')}, "
                    f"observed={identity.get('observed') or identity.get('url')}, "
                    f"signature={identity.get('signature')}"
                )
                raise RuntimeError(f'Refusing unexpected Toast tab ({detail})')
            return identity
        resolved_url = stage('target', check_target)['url']

        capture_options = not args.no_options
        options_method = getattr(args, 'options_method', 'graphql')
        option_raw_dir = args.output.parent / (args.output.stem + '-raw')
        def inspect_inventory(phase='inventory'):
            record=observations.observer(args.output,args.url,args.timezone,phase=phase,run_id=run_id)
            def observed(receipt,artifact,cards):
                pointer=record(receipt,artifact,cards)
                journal['observation']=pointer
                atomic_json(journal_path,journal)
                return pointer
            return discover_menu(client, tab_id, DISCOVERY_SNAPSHOT_JS, args.output, args.url, resolved_url,
                                 policy=getattr(args, 'discovery_policy', None),on_observation=observed)
        entries, discovery_proof = stage('inventory', inspect_inventory)
        frozen_entries = entries
        restaurant = toast_restaurant(discovery_proof.get('restaurant_guid'))
        final_url = stage('initial_url', lambda: client.evaluate(tab_id, 'location.href')) or args.url

        # A failed/empty inventory must not retire every saved item as absent.
        # Broader structured coverage checks belong to the discovery migration.
        if not isinstance(entries, list) or any(not isinstance(entry, dict) for entry in entries):
            raise RuntimeError("Invalid Toast inventory; existing checkpoint left unchanged")
        canonical_entries = canonical_menu_entries(entries)
        if not canonical_entries:
            raise RuntimeError("Empty Toast inventory; existing checkpoint left unchanged")
        live_by_item_id = {str(entry["item_id"]): entry for entry in canonical_entries}
        entries_by_item_id: dict[str, list[dict[str, Any]]] = {}
        for entry in entries:
            if entry.get("item_id"):
                entries_by_item_id.setdefault(str(entry["item_id"]), []).append(entry)

        previous_document = checkpoint if capture_options and args.resume else None
        previous = valid_outcomes(previous_document) if previous_document is not None else {}
        if capture_options and args.resume:
            damaged_in_checkpoint = {
                str(e.get("canonical_source_item_id") or e.get("item_id") or "")
                for e in ((previous_document or {}).get("result") or [])
                if isinstance(e, dict)
                and e.get("item_id")
                and str(e.get("canonical_source_item_id") or e.get("item_id")) not in previous
                and modal_outcome(e) in (MODAL_CAPTURED, MODAL_CONFIRMED_OPTIONLESS)
            }
            ledger_valid = load_ledger_valid_outcomes(
                args.output,
                source_url=args.url,
                exclude_item_ids=damaged_in_checkpoint | set(previous),
            )
            if ledger_valid:
                previous = {**ledger_valid, **previous}
        prior_failures = failed_outcomes(previous_document, previous) if previous_document is not None else {}
        successful_modal_by_item_id = {key: outcome for key, outcome in previous.items() if key in live_by_item_id}
        for item_id, outcome in {**prior_failures, **successful_modal_by_item_id}.items():
            apply_modal_outcome(entries_by_item_id, item_id, outcome)
        reused = len(successful_modal_by_item_id)
        if reused:
            print(f"Resuming: {reused} items already captured in {args.output}")

        harvest: dict[str, Any] | None = None
        if capture_options:
            # Make a new state object; retired selections/history are snapshots.
            harvest = copy.deepcopy((previous_document or {}).get('harvest') or {})
            harvest.pop('full_catalog', None)  # Proof for that earlier list of cards only.
            harvest['run_id']=run_id
            harvest['control_stages'] = copy.deepcopy(journal['stages'])
            harvest['discovery'] = discovery_proof
            if previous_document is not None:
                preserve_history(harvest, previous_document, live_by_item_id)
            terminal_failure_ids = {key for key, failure in prior_failures.items()
                                    if modal_attempts(failure) >= MAX_MODAL_ATTEMPTS}
            plan = select_batch(
                harvest, canonical_entries, previous, terminal_failure_ids,
                per_section=args.incremental_per_section,
                mean_per_section=args.incremental_mean_per_section,
                target_fraction=getattr(args, 'incremental_target_fraction', None),
                max_per_section=getattr(args, 'incremental_max_per_section', None),
                overlap_rate=getattr(args, 'incremental_overlap_rate', 0.0) or 0.0,
            )
            revisit_ids = set(plan.get('revisit_keys') or ())
            unique_entries = [live_by_item_id[key] for key in plan['pending_keys']] + [
                live_by_item_id[key] for key in (plan.get('revisit_keys') or ()) if key in live_by_item_id
            ]
            label = 'Resuming' if plan['resumed'] else 'New'
            ov_note = f" + {len(revisit_ids)} overlap revisits" if revisit_ids else ""
            print(f"{label} detail batch: {len(plan['pending_keys'])} pending items{ov_note} "
                  f"(seed={harvest['selection'].get('active_batch_seed')}, "
                  f"{plan['deferred_items']} deferred)")
        else:
            revisit_ids = set()
            harvest = {'discovery':discovery_proof,'control_stages':copy.deepcopy(journal['stages']),'run_id':run_id}
            unique_entries = canonical_entries

        def refresh_harvest() -> dict[str, Any]:
            summary = progress(harvest or {}, live_by_item_id, successful_modal_by_item_id, prior_failures)
            if harvest is not None:
                harvest['progress'] = summary
                harvest['modal_failures'] = {
                    'retryable_item_ids': summary['retryable_modal_failure_ids'],
                    'terminal_item_ids': summary['terminal_modal_failure_ids'],
                }
                harvest['state'] = 'in_progress'
            return summary

        refresh_harvest()

        # The complete card inventory is useful even if a later modal fails.
        # In incremental mode this also durably records the active batch before
        # its first modal is opened, so an interruption can replay it exactly.
        write_checkpoint(args.output, args.url, final_url, entries, complete=False,
                         options_captured=capture_options, restaurant=restaurant, harvest=harvest)

        def checkpoint_modal(item_id: str, modal: dict[str, Any]) -> None:
            if item_id in revisit_ids and modal_outcome(modal) not in (MODAL_CAPTURED, MODAL_CONFIRMED_OPTIONLESS):
                # Never overwrite a prior valid Toast receipt when an overlap revisit fails.
                return
            apply_modal_outcome(entries_by_item_id, item_id, modal)
            if modal_outcome(modal) in (MODAL_CAPTURED, MODAL_CONFIRMED_OPTIONLESS):
                successful_modal_by_item_id[item_id] = modal
                prior_failures.pop(item_id, None)
            else:
                successful_modal_by_item_id.pop(item_id, None)
                prior_failures[item_id] = modal
            refresh_harvest()
            write_checkpoint(args.output, args.url, final_url, entries, complete=False,
                             options_captured=capture_options, restaurant=restaurant, harvest=harvest)

        pacer = Pacer(args.pacing, long_breaks=not args.no_long_breaks,
                      delays=getattr(args, 'delay_overrides', None))
        for index, entry in enumerate(unique_entries if capture_options else [], 1):
            item_id = str(entry.get("item_id") or "")
            committed_dom_outcome = None
            visible_delay = 0.0

            def before_dom_close(captured):
                nonlocal committed_dom_outcome, visible_delay
                previous_diagnostics = {name: entries_by_item_id[item_id][0][name]
                                        for name in ('capture_diagnostic', 'capture_attempts')
                                        if name in entries_by_item_id[item_id][0]}
                checkpoint_modal(item_id, {**captured, **previous_diagnostics})
                committed_dom_outcome = captured
                visible_delay = pacer.wait()

            def attempt_detail():
                def operation():
                    if options_method == 'dom':
                        return capture_item_options(client, tab_id, entry, option_raw_dir, options_method,
                                                    on_capture=before_dom_close, pacing=timing)
                    return capture_item_options(client, tab_id, entry, option_raw_dir, options_method)
                packet = detail_attempt(operation)
                if committed_dom_outcome is not None and packet['diagnostic']['outcome'] != 'success':
                    packet['diagnostic'].update(kind='toast_dialog_cleanup_error', retryable=False,
                                                recovery_required=False)
                    if isinstance(packet.get('error'), requests.RequestException):
                        packet['error'] = InteractionError('Toast dialog cleanup failed; captured options checkpointed')
                return packet

            def checkpoint_attempt(packet, attempts):
                metadata = {'capture_diagnostic': attempts[-1], 'capture_attempts': attempts}
                if packet['diagnostic']['outcome'] == 'success':
                    checkpoint_modal(item_id, {**packet['value'], **metadata})
                elif packet.get('item_failure'):
                    outcome = {**packet['value'], **failed_modal_outcome(
                        str(packet['value'].get('modal_error') or 'option capture failed'), prior_failures.get(item_id)),
                        **metadata}
                    checkpoint_modal(item_id, outcome)
                else:
                    # A browser/context failure is pending work, not another
                    # strike against this item. Keep any already durable DOM
                    # result, including after an ambiguous cleanup response.
                    for duplicate in entries_by_item_id[item_id]:
                        duplicate.update(metadata)
                    refresh_harvest()
                    write_checkpoint(args.output, args.url, final_url, entries, complete=False,
                                     options_captured=capture_options, restaurant=restaurant, harvest=harvest)

            result = run_capture(attempt_detail, describe_attempt, checkpoint_attempt,
                                 max_attempts=MAX_CAPTURE_ATTEMPTS, pacing=timing, recover=restore)
            packet = result.value
            if result.attempts[-1]['outcome'] != 'success' and not packet.get('item_failure'):
                if result.attempts[-1].get('kind') == 'browser_transport_error':
                    raise RuntimeError('Toast browser recovery failed or exhausted; checkpoint saved, rerun to resume') from packet.get('error')
                raise packet['error']
            outcome = packet['value']
            if modal_outcome(outcome) == MODAL_FAILED:
                continue
            if options_method == 'graphql':
                delay = pacer.wait()
                print(f"  [{index}/{len(unique_entries)}] {delay:>5.1f}s after API options  "
                      f"{entry.get('name') or item_id}")
                continue
            # Closing a modal is also an interaction boundary. Pause again on
            # the menu before choosing the next card instead of immediately
            # opening it.
            post_close_delay = pacer.wait()
            print(f"  [{index}/{len(unique_entries)}] {visible_delay:>5.1f}s visible, "
                  f"{post_close_delay:>5.1f}s after close  {entry.get('name') or item_id}")

        def inspect_final_inventory():
            current, proof = inspect_inventory('inventory_end')
            if not same_discovery(discovery_proof, proof):
                raise ToastBatchError('Toast inventory changed during capture; checkpoint saved without final completeness',
                                      kind='toast_inventory_changed', artifact=proof['artifact'])
            return current, proof
        _, final_discovery = stage('inventory_end', inspect_final_inventory)
        harvest['discovery']['final_artifact'] = final_discovery['artifact']
        harvest['discovery']['final_observation'] = final_discovery['observation']
        if not capture_options:
            harvest['discovery']['final_restaurant_guid'] = final_discovery.get('restaurant_guid')
        final_url = stage('final_url', lambda: client.evaluate(tab_id, 'location.href')) or args.url

        def _extract_snapshot_menus() -> list[dict[str, Any]]:
            try:
                snap = json.loads(read_artifact(discovery_proof['artifact']))['snapshot']
                return extract_jsonld_menus(
                    snap.get('source_url') or final_url or args.url,
                    snap.get('jsonld'),
                )
            except Exception:
                return []

        def _write_merged_checkpoint(path: Path, merged_doc: dict[str, Any]) -> dict[str, str]:
            expanded = expand_toast_document(merged_doc)
            return write_checkpoint(
                path,
                merged_doc['source_url'],
                merged_doc.get('final_url') or final_url,
                expanded['result'],
                complete=bool(merged_doc.get('complete', False)),
                options_captured=bool(merged_doc.get('options_captured', True)),
                restaurant=restaurant,
                harvest=expanded.get('harvest'),
                daypart_coverage=merged_doc.get('daypart_coverage'),
                daypart_assessment=merged_doc.get('daypart_assessment'),
            )

        published_in_try = False
        ordering_schedule: dict[str, Any] | None = None
        if getattr(args, 'sweep_dayparts', False) or not capture_options:
            # Inventory-only visits can keep the current branch's embedded
            # takeout hours without switching slots or fetching other menus.
            sched_probe = None
            try:
                sched_probe = client.evaluate(tab_id, TOAST_SCHEDULE_STATE_JS)
                guid = discovery_proof.get('restaurant_guid')
                if isinstance(sched_probe, dict) and (
                        capture_options or (guid and sched_probe.get('source_url') == final_url)):
                    dining_opt = (parse_qs(urlsplit(args.url).query).get('diningOption') or ['takeout'])[-1]
                    ordering_schedule = extract_ordering_state_schedule(
                        sched_probe.get('ordering_state'), dining_option=dining_opt,
                        restaurant_guid=guid if not capture_options else None,
                    )
                    if not capture_options:
                        harvest['ordering_schedule'] = ordering_schedule
            except Exception:
                ordering_schedule = None

        if getattr(args, 'sweep_dayparts', False):
            summary = refresh_harvest()
            complete_live = not capture_options or summary["options_complete"]
            if complete_live and capture_options and not getattr(args, 'no_daypart_merge', False):
                harvest["state"] = "complete"
                observed_at = datetime.now(timezone.utc)
                jsonld_menus = _extract_snapshot_menus()
                history_doc = read_history(observations.history_path(args.output))
                assessment = assess_toast_dayparting(
                    menu_doc={'result': entries, 'harvest': harvest},
                    jsonld_menus=jsonld_menus,
                    ordering_schedule=ordering_schedule,
                    history=history_doc,
                    observed_at=observed_at.isoformat().replace('+00:00', 'Z'),
                )
                assessment_dict = assessment.to_dict()
                write_toast_daypart_assessment(args.output, assessment)
                slice_id, slice_kind, slice_label = infer_toast_live_slice(
                    observed_at,
                    timezone_name=args.timezone,
                    explicit_slice_id=getattr(args, 'daypart_slice_id', None),
                    explicit_kind=getattr(args, 'daypart_slice_kind', None),
                    explicit_label=getattr(args, 'daypart_slice_label', None),
                )
                slice_doc = {
                    'schema_version': SCHEMA_VERSION,
                    'source_url': args.url,
                    'final_url': final_url,
                    'complete': True,
                    'options_captured': capture_options,
                    'result': entries,
                    'harvest': harvest, **({'restaurant': restaurant} if restaurant else {}),
                }
                publish_merged_toast_slice(
                    args.output,
                    source_url=args.url,
                    slice_id=slice_id,
                    kind=slice_kind,
                    label=slice_label,
                    document=slice_doc,
                    observed_at=observed_at,
                    complete=True,
                    menu_ids=[m['menu_id'] for m in jsonld_menus if m.get('menu_id')],
                    daypart_assessment=assessment_dict,
                    writer=_write_merged_checkpoint,
                )
                if getattr(args, '_daypart_window_switcher', None) is None:
                    sweep = capture_full_catalog(
                        client=client, tab_id=tab_id, output_path=args.output, source_url=args.url,
                        resolved_url=final_url, entries=entries, harvest=harvest,
                        ordering_state=sched_probe.get('ordering_state') if isinstance(sched_probe, dict) else None,
                        ordering_schedule=ordering_schedule, assessment=assessment,
                        capture_options_fn=lambda e: capture_item_options(
                            client, tab_id, e, option_raw_dir, options_method, pacing=timing,
                        ),
                        pacer=pacer, timezone_name=args.timezone, writer=_write_merged_checkpoint,
                    )
                    print(f"All menus: {sweep.get('scheduler_probe_status')}; {sweep.get('added_items', 0)} added items; "
                          f"{len(sweep.get('timed_menus') or {})} timed menus; errors {sweep.get('errors')}")
                else:
                    sweep_toast_dayparts(
                        client=client,
                        tab_id=tab_id,
                        output_path=args.output,
                        source_url=args.url,
                        resolved_url=final_url,
                        entries=entries,
                        successful_modal_by_item_id=successful_modal_by_item_id,
                        discovery_fn=inspect_inventory,
                        capture_options_fn=lambda e: capture_item_options(
                            client, tab_id, e, option_raw_dir, options_method, pacing=timing,
                        ),
                        pacer=pacer,
                        timezone_name=args.timezone,
                        jsonld_menus=jsonld_menus,
                        ordering_schedule=ordering_schedule,
                        history=history_doc,
                        restaurant_slug=getattr(args, 'restaurant_slug', None),
                        menu_scraping_root=getattr(args, 'menu_scraping_root', None),
                        window_switcher=getattr(args, '_daypart_window_switcher', None),
                        writer=_write_merged_checkpoint,
                    )
                published_in_try = True
    except BaseException as error:
        journal.update(status='interrupted' if isinstance(error,KeyboardInterrupt) else 'failed',
                       finished_at=datetime.now(timezone.utc).isoformat())
        atomic_json(journal_path,journal)
        raise
    finally:
        if tab_id:
            client.close_tab(tab_id)

    if not published_in_try:
        summary = refresh_harvest()
        complete = not capture_options or summary["options_complete"]
        if harvest is not None:
            harvest["state"] = "complete" if complete else "in_progress"
        observed_at = datetime.now(timezone.utc)
        jsonld_menus = _extract_snapshot_menus()
        history_doc = read_history(observations.history_path(args.output))
        assessment = assess_toast_dayparting(
            menu_doc={'result': entries, 'harvest': harvest},
            jsonld_menus=jsonld_menus,
            ordering_schedule=ordering_schedule,
            history=history_doc,
            observed_at=observed_at.isoformat().replace('+00:00', 'Z'),
        )
        assessment_dict = assessment.to_dict()
        write_toast_daypart_assessment(args.output, assessment)
        if complete and capture_options and not getattr(args, 'no_daypart_merge', False):
            slice_id, slice_kind, slice_label = infer_toast_live_slice(
                observed_at,
                timezone_name=args.timezone,
                explicit_slice_id=getattr(args, 'daypart_slice_id', None),
                explicit_kind=getattr(args, 'daypart_slice_kind', None),
                explicit_label=getattr(args, 'daypart_slice_label', None),
            )
            slice_doc = {
                'schema_version': SCHEMA_VERSION,
                'source_url': args.url,
                'final_url': final_url,
                'complete': True,
                'options_captured': capture_options,
                'result': entries,
                'harvest': harvest, **({'restaurant': restaurant} if restaurant else {}),
            }
            publish_merged_toast_slice(
                args.output,
                source_url=args.url,
                slice_id=slice_id,
                kind=slice_kind,
                label=slice_label,
                document=slice_doc,
                observed_at=observed_at,
                complete=True,
                menu_ids=[m['menu_id'] for m in jsonld_menus if m.get('menu_id')],
                daypart_assessment=assessment_dict,
                writer=_write_merged_checkpoint,
            )
        else:
            write_checkpoint(args.output, args.url, final_url, entries, complete=complete,
                             options_captured=capture_options, restaurant=restaurant, harvest=harvest,
                             daypart_assessment=assessment_dict)
    journal.update(status='complete',finished_at=datetime.now(timezone.utc).isoformat())
    atomic_json(journal_path,journal)
    section_count = len({e["section"] for e in entries if e.get("section")})
    if capture_options:
        note = f" ({reused} reused)" if reused else ""
        print(f"Wrote {args.output} ({section_count} sections, {len(entries)} cards; "
              f"{len(successful_modal_by_item_id)} successful distinct option captures{note}; "
              f"{(pacer.total_slept + timing.total_slept + open_timing.total_slept) / 60:.1f} min in deliberate pauses)")
    else:
        print(f"Wrote {args.output} ({section_count} sections, {len(entries)} cards, "
              f"{len(unique_entries)} distinct items; OPTIONS NOT CAPTURED (--no-options))")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("url", help="Toast order page, e.g. https://<restaurant>/order?diningOption=takeout")
    parser.add_argument("output", type=Path)
    parser.add_argument("--latitude", type=float, default=42.197513)
    parser.add_argument("--longitude", type=float, default=-83.269677)
    parser.add_argument("--timezone", default="America/Detroit")
    parser.add_argument("--server", default="http://localhost:9377")
    parser.add_argument("--user", default="toast-scraper", help="Camoufox REST profile id")
    parser.add_argument("--pacing", choices=("human", "fast"), default="human",
                        help="Interaction pacing for sequential configuration-modal reads (default: human).")
    parser.add_argument("--resume", action="store_true", default=True,
                        help="reuse option groups already present in the output file and only "
                            "open the items still missing. Requires a checkpoint from the same "
                             "URL that captured options; a failed option capture is retried once, then "
                             "preserved as an incomplete result (default).")
    parser.add_argument("--no-resume", dest="resume", action="store_false",
                        help="ignore prior modal checkpoints and capture a new batch.")
    parser.add_argument("--incremental-per-section", type=int, default=None,
                        help="capture a new N +/- 3 item batch per current menu section, preserving prior batches.")
    parser.add_argument("--incremental-mean-per-section", type=float, default=None,
                        help="Poisson-sample each current section using this fractional-capable mean; zero draws are valid.")
    parser.add_argument("--incremental-target-fraction", type=float, default=None,
                        help="Poisson-sample this fraction in (0, 1] of each section's items per run.")
    parser.add_argument("--incremental-max-per-section", type=int, default=None,
                        help="Optional per-section cap on items sampled in incremental mode.")
    parser.add_argument("--incremental-overlap-rate", type=float, default=0.0,
                        help="Optional fraction in [0, 1] of batch size to revisit from already-captured items on run 2+.")
    parser.add_argument("--no-options", action="store_true",
                        help="skip per-item option requests (or dialogs in DOM mode); capture only "
                             "card-level name/description/price. Faster without detail requests and "
                             "enough for a menu/price comparison. The artifact records "
                             "options_captured: false so an empty option list cannot be mistaken "
                             "for a captured-and-empty one.")
    parser.add_argument("--options-method", choices=('graphql', 'dom'), default='graphql',
                        help="graphql (default) captures nested modifier trees without opening items; "
                             "dom explicitly uses the older visible-dialog fallback. Existing successful "
                             "captures are reused; use --no-resume to refresh legacy DOM options.")
    parser.add_argument("--no-long-breaks", action="store_true",
                        help="Keep normal and reading pauses but disable the sparse 20-55 second step-away tier.")
    parser.add_argument("--daypart-slice-id", default=None,
                        help="Optional explicit daypart slice id for <output>.dayparts.json merging.")
    parser.add_argument("--daypart-slice-kind", choices=("live", "window", "menu", "full_catalog"), default=None,
                        help="Optional explicit daypart slice kind.")
    parser.add_argument("--daypart-slice-label", default=None,
                        help="Optional human label for the daypart slice.")
    parser.add_argument("--restaurant-slug", default=None,
                        help="Optional restaurant slug for cross-provider daypart assessment lookup.")
    parser.add_argument("--menu-scraping-root", type=Path, default=None,
                        help="Optional root directory containing paired provider menu artifacts.")
    parser.add_argument("--sweep-dayparts", action="store_true",
                        help="Once options are complete, also read menus not offered right now and when each is offered.")
    parser.add_argument("--no-daypart-merge", action="store_true",
                        help="Disable multi-pass daypart slice ledger merging for single-pass debugging.")
    args = parser.parse_args()
    incremental_modes = sum((
        args.incremental_per_section is not None,
        args.incremental_mean_per_section is not None,
        args.incremental_target_fraction is not None,
    ))
    if incremental_modes > 1:
        parser.error("--incremental-per-section, --incremental-mean-per-section, and --incremental-target-fraction cannot be combined")
    if args.incremental_per_section is not None and args.incremental_per_section <= 0:
        parser.error("--incremental-per-section must be positive")
    if args.incremental_mean_per_section is not None and (not math.isfinite(args.incremental_mean_per_section) or args.incremental_mean_per_section <= 0):
        parser.error("--incremental-mean-per-section must be positive and finite")
    if args.incremental_target_fraction is not None and (not math.isfinite(args.incremental_target_fraction) or not (0 < args.incremental_target_fraction <= 1.0)):
        parser.error("--incremental-target-fraction must be in (0, 1]")
    if args.incremental_max_per_section is not None and args.incremental_max_per_section < 1:
        parser.error("--incremental-max-per-section must be a positive integer")
    if not math.isfinite(args.incremental_overlap_rate) or not (0.0 <= args.incremental_overlap_rate <= 1.0):
        parser.error("--incremental-overlap-rate must be in [0, 1]")
    if incremental_modes and args.no_options:
        parser.error("incremental capture requires option-modal collection; remove --no-options")
    try:
        scrape(args)
    except requests.RequestException:
        # requests errors also inherit OSError; they are browser/route errors.
        raise
    except (CheckpointError, CaptureLockedError, OSError) as exc:
        print(f"Toast storage error: {exc}", file=sys.stderr)
        sys.exit(STORAGE_ERROR_EXIT_CODE)


if __name__ == "__main__":
    run_capture_cli(main)
