#!/usr/bin/env python3
"""HungerRush daypart metadata extraction, Tier-B assessment, slice ledger, and lossless merging.

Verified architectural facts from saved HungerRush shells & `/bundles/jsapplibs`
(`bcpizza`, `paparomanos`, `sammyspizza`):
- Future pickup date/time selection (`#futureDate`, `#preorderDates`, `#selectDt`,
  `#selectHr`, `#selectMin`) exists ONLY inside `hrush.checkout` (`#checkoutForm`)
  after cart addition — never on `/Order/Menu/<id>` or `/Order/Items/<id>?Name=...`.
  Explicit scheduled pickup during menu capture therefore remains unsupported.
- `hrush.locations` calls `GET Order/Hours?id=<business_id>` for store-level weekly
  Carryout/Delivery hours, but no category- or item-level schedule schema exists in
  the shell HTML, category fragments, item envelopes, or JS bundles.
- Closed stores (e.g., Sammy's Pizza `storeClosedPlaceholder`) still serve the full
  menu shell, category tabs, featured deals, and HTTP 200 category/item endpoints.
- Because HungerRush renders categories server-side without client-visible category
  schedules, HungerRush is strictly a **Tier-B** daypart provider (positive signals
  can confirm dayparting; absence never proves `no_dayparting`).
- Multi-pass captures spanning different times of day (e.g., Lunch -> Dinner) are
  merged losslessly via a schema-compatible `<output>.dayparts.json` slice ledger
  so earlier daypart categories and captured detail forms are preserved instead of
  overwritten, with `option_groups_table` compaction and price-variant safety intact.
"""
from __future__ import annotations

import copy
from datetime import datetime, timedelta, timezone
from decimal import Decimal
import hashlib
import json
from pathlib import Path
import re
from typing import Any
from urllib.parse import parse_qs, unquote, urlsplit

from menu_capture_storage import (
    atomic_json,
    capture_lock,
    load_checkpoint,
    read_artifact,
)
from menu_daypart_merge import (
    COVERAGE_VERSION,
    LEDGER_VERSION,
    infer_live_window_slice,
    ledger_path,
    load_active_slice_documents,
    new_ledger,
    read_ledger,
    reconcile_slices,
)
from menu_daypart_policy import (
    DEFAULT_POLICY,
    DaypartAssessment,
    RecheckPolicy,
    SHELF_NAMES,
    format_utc,
    is_daypart_label,
    parse_utc,
)
from hungerrush_contract import (
    HungerRushError,
    completion_summary,
    detail_task,
    digest,
)

DAYPART_ITEM_FIELDS = (
    'observed_slices',
    'dayparts',
    'daypart_variant',
    'canonical_source_item_id',
    'source_item_id',
    'unit_key',
    'variant_slice_id',
)

_TIME_RANGE_RE = re.compile(
    r'\b(\d{1,2}(?::\d{2})?\s*(?:am|pm)?\s*(?:-|–|—|to|until|thru|through)\s*\d{1,2}(?::\d{2})?\s*(?:am|pm))\b',
    re.IGNORECASE,
)
_UNTIL_TIME_RE = re.compile(
    r'\b((?:until|till|before|after|served\s+(?:until|till|from))\s+\d{1,2}(?::\d{2})?\s*(?:am|pm))\b',
    re.IGNORECASE,
)
_OPENS_IN_RE = re.compile(r'(will\s+open\s+in\s+[^.\n]+)', re.IGNORECASE)
_LOAD_CPN_RE = re.compile(r"loadCpn\(\s*(\d+)\s*,")


def strip_daypart_item_fields(row: dict[str, Any]) -> dict[str, Any]:
    """Return a copy of a HungerRush item dict without daypart merge annotations."""
    return {k: v for k, v in row.items() if k not in DAYPART_ITEM_FIELDS}


def _safe_slice_filename(slice_id: str) -> str:
    slug = re.sub(r'[^a-zA-Z0-9._-]+', '_', slice_id).strip('_') or 'slice'
    short_hash = hashlib.sha256(slice_id.encode('utf-8')).hexdigest()[:10]
    return f'{slug[:48]}-{short_hash}.json'


def hungerrush_daypart_scope(identity: dict[str, Any]) -> dict[str, str]:
    """Canonical daypart ledger scope for a HungerRush store."""
    return {
        'provider': 'hungerrush',
        'restaurant_id': digest({k: identity[k] for k in ('site_id', 'business_id', 'store_id')}),
        'order_mode': 'pickup',
    }


def hungerrush_assessment_path(output_path: str | Path) -> Path:
    return Path(str(output_path) + '.daypart-assessment.json')


def extract_time_window_hint(text: str | None) -> str | None:
    """Return an inline hour/window snippet (e.g. '11am - 3pm') if present in text."""
    if not isinstance(text, str) or not text.strip():
        return None
    for pat in (_TIME_RANGE_RE, _UNTIL_TIME_RE):
        m = pat.search(text)
        if m:
            return ' '.join(m.group(1).split())
    return None


def is_disabled_category_element(el: Any) -> bool:
    """Detect whether a category link or its parent tab container is marked disabled/unavailable."""
    nodes = [el]
    parent = getattr(el, 'parent', None)
    if parent is not None and getattr(parent, 'name', None) in ('li', 'div', 'span'):
        nodes.append(parent)
    for node in nodes:
        if node.has_attr('disabled'):
            return True
        if str(node.get('aria-disabled') or '').strip().lower() == 'true':
            return True
        if str(node.get('data-disabled') or '').strip().lower() in ('true', '1'):
            return True
        if str(node.get('data-available') or '').strip().lower() in ('false', '0'):
            return True
        classes = node.get('class') or []
        if isinstance(classes, str):
            classes = classes.split()
        for cls in classes:
            low = str(cls).lower()
            if 'disabled' in low or 'unavailable' in low:
                return True
    return False


def extract_shell_daypart_metadata(soup: Any, endpoint_elements: list[tuple[Any, dict[str, Any]]]) -> dict[str, Any]:
    """Extract store closed status, featured deals, and category schedule hints from shell HTML.

    Purely read-only over the already-loaded `/Order/Menu/<id>` DOM (zero extra requests).
    Never excludes disabled or time-labeled categories.
    """
    closed_holder = soup.select_one('#storeClosedPlaceholder')
    closed_badge = soup.select_one('#storeClosed')
    holder_lines = closed_holder.get_text('\n', strip=True) if closed_holder else ''
    holder_text = ' '.join(holder_lines.split())
    badge_text = closed_badge.get_text(' ', strip=True) if closed_badge else ''
    banner_text = holder_text or badge_text or None
    opens_match = _OPENS_IN_RE.search(holder_lines or badge_text or '') if banner_text else None
    future_checkout = bool(
        banner_text and 'future time' in banner_text.lower() and 'checkout' in banner_text.lower()
    )
    hours_observed = bool(soup.select_one('#hoursDialog') or soup.select_one('#hoursTemplate'))
    store_status = {
        'is_closed': bool(closed_badge or holder_text),
        'banner_text': banner_text,
        'opens_in_text': opens_match.group(1).strip() if opens_match else None,
        'future_order_checkout_only': future_checkout,
        'hours_endpoint_observed': hours_observed,
    }

    featured_deals: list[dict[str, Any]] = []
    for deal_el in soup.select('#featured-deals .deal-item'):
        title_el = deal_el.select_one('.deal-item__title')
        title = title_el.get_text(' ', strip=True) if title_el else ''
        desc_el = deal_el.select_one('.deal-item__description')
        desc = ''
        if desc_el is not None:
            desc_parts = [
                s.strip()
                for s in desc_el.stripped_strings
                if s.strip().lower() != 'see more'
            ]
            desc = ' '.join(desc_parts)
        price_el = deal_el.select_one('.deal-item__price')
        price_text = (price_el.get_text(' ', strip=True) or None) if price_el else None
        onclick = str(deal_el.get('onclick') or '')
        m_id = _LOAD_CPN_RE.search(onclick)
        deal_id = m_id.group(1) if m_id else None
        if title or desc:
            combined = f'{title} {desc}'.strip()
            featured_deals.append({
                'deal_id': deal_id,
                'title': title,
                'description': desc,
                'price_text': price_text,
                'daypart_label': is_daypart_label(title) or is_daypart_label(desc),
                'time_hint': extract_time_window_hint(combined),
            })

    category_schedule_hints: list[dict[str, Any]] = []
    for el, row in endpoint_elements:
        label = str(row.get('label') or '').strip()
        title_attr = str((row.get('raw_attributes') or {}).get('title') or '').strip()
        combined = f'{label} {title_attr}'.strip()
        category_schedule_hints.append({
            'url': row['url'],
            'label': label,
            'title': title_attr or None,
            'disabled_hint': is_disabled_category_element(el),
            'daypart_label': is_daypart_label(label) or is_daypart_label(title_attr),
            'time_hint': extract_time_window_hint(combined),
        })

    return {
        'store_status': store_status,
        'featured_deals': featured_deals,
        'category_schedule_hints': category_schedule_hints,
    }


def _category_label_from_url(url: str, label_map: dict[str, str] | None = None) -> str:
    if label_map and url in label_map and label_map[url]:
        return str(label_map[url]).strip()
    parsed = urlsplit(url)
    names = parse_qs(parsed.query).get('Name')
    if names and names[0].strip():
        return unquote(names[0]).strip()
    return url


def _hungerrush_history_category_drift(history: dict[str, Any] | None) -> list[str]:
    """Detect cross-run category drift in HungerRush discovery-history.json without fragment false positives.

    HungerRush `record_fragment` writes one snapshot per category URL under
    `diagnostics = {'run_id': ..., 'phase': 'initial'|'final', 'category_url': ...}`.
    We group snapshots by `(run_id, phase)` to reconstruct each run's observed
    category set before comparing across distinct runs, ignoring single-category
    bounded runs (which would otherwise look like drift against wider runs).
    """
    if not isinstance(history, dict):
        return []
    snapshots = history.get('snapshots')
    inventories = history.get('inventories')
    if not isinstance(snapshots, list) or not isinstance(inventories, dict):
        return []

    by_run_phase: dict[tuple[str, str], set[str]] = {}
    for snap in snapshots:
        if not isinstance(snap, dict):
            continue
        diag = snap.get('diagnostics') or {}
        run_id = diag.get('run_id')
        phase = diag.get('phase') or snap.get('stop_reason')
        if not run_id or phase not in ('initial', 'final'):
            continue
        inv_id = snap.get('inventory_id')
        inv = inventories.get(inv_id) if isinstance(inv_id, str) else None
        cats = (inv or {}).get('categories') if isinstance(inv, dict) else None
        names: set[str] = set()
        if isinstance(cats, dict):
            for u in cats.values():
                if isinstance(u, str) and u.strip():
                    lbl = _category_label_from_url(u)
                    if lbl and ' '.join(lbl.lower().split()) not in SHELF_NAMES:
                        names.add(lbl)
        if names:
            by_run_phase.setdefault((str(run_id), str(phase)), set()).update(names)

    # Collapse per run_id (preferring 'final' if present, else 'initial'), keeping only
    # multi-category runs so a single-category bounded probe doesn't trigger false drift.
    per_run: dict[str, set[str]] = {}
    for (run_id, phase), names in sorted(by_run_phase.items()):
        if phase == 'final' or run_id not in per_run:
            per_run[run_id] = names
    run_sets = [s for s in per_run.values() if len(s) >= 2]
    if len(run_sets) < 2:
        return []
    union = set().union(*run_sets)
    inter = set.intersection(*run_sets)
    return sorted(union - inter)


def _ledger_slice_category_drift(ledger: dict[str, Any] | None) -> list[str]:
    """Detect non-shelf category roster differences across distinct active slices in a ledger."""
    if not isinstance(ledger, dict):
        return []
    slices = ledger.get('slices')
    if not isinstance(slices, dict) or len(slices) < 2:
        return []
    cat_sets: list[set[str]] = []
    for rec in slices.values():
        if not isinstance(rec, dict) or rec.get('status') == 'retired':
            continue
        if rec.get('bounded_scope') is True:
            continue
        names = {
            str(n).strip()
            for n in (rec.get('section_names') or [])
            if isinstance(n, str) and n.strip() and ' '.join(n.lower().split()) not in SHELF_NAMES
        }
        if names:
            cat_sets.append(names)
    if len(cat_sets) < 2:
        return []
    union = set().union(*cat_sets)
    inter = set.intersection(*cat_sets)
    return sorted(union - inter)


def assess_hungerrush_dayparting(
    *,
    publication: dict[str, Any] | None = None,
    category_labels: list[str] | dict[str, str] | None = None,
    category_schedule_hints: list[dict[str, Any]] | None = None,
    store_status: dict[str, Any] | None = None,
    featured_deals: list[dict[str, Any]] | None = None,
    ledger: dict[str, Any] | None = None,
    history: dict[str, Any] | None = None,
    observed_at: str | None = None,
) -> DaypartAssessment:
    """Tier-B HungerRush daypart assessor.

    Confirmed empirical limits:
    - HungerRush has NO category schedule schema and NO menu-browsing future-time
      picker (future pickup time is checkout-only).
    - Therefore this assessor NEVER returns ``no_dayparting`` and ALWAYS reports
      ``tier="B"``: positive daypart evidence returns ``confirmed_dayparting``;
      absence of positive evidence returns ``unknown`` with explicit reasons.
    """
    if isinstance(publication, dict):
        observed_at = (
            observed_at
            or (publication.get('capture_run') or {}).get('finished_at')
            or (publication.get('capture_run') or {}).get('started_at')
        )
        if category_labels is None:
            category_labels = publication.get('category_labels') or [
                _category_label_from_url(u) for u in (publication.get('category_scope') or [])
            ]
        if category_schedule_hints is None:
            category_schedule_hints = publication.get('category_schedule_hints')
        if store_status is None:
            store_status = publication.get('store_status')
        if featured_deals is None:
            featured_deals = publication.get('featured_deals')

    label_list: list[str] = []
    if isinstance(category_labels, dict):
        label_list = [str(v).strip() for v in category_labels.values() if isinstance(v, str) and v.strip()]
    elif isinstance(category_labels, list):
        label_list = [str(v).strip() for v in category_labels if isinstance(v, str) and v.strip()]

    reasons: list[str] = []
    daypart_cats: list[str] = []
    time_hint_cats: list[str] = []
    disabled_open_cats: list[str] = []
    windows_hint: list[dict[str, Any]] = []
    is_closed = bool((store_status or {}).get('is_closed'))

    for lbl in label_list:
        if is_daypart_label(lbl) and lbl not in daypart_cats:
            daypart_cats.append(lbl)
        th = extract_time_window_hint(lbl)
        if th and lbl not in time_hint_cats:
            time_hint_cats.append(lbl)
            windows_hint.append({'kind': 'category_label', 'category': lbl, 'time_hint': th})

    for hint in category_schedule_hints or []:
        if not isinstance(hint, dict):
            continue
        lbl = str(hint.get('label') or '').strip()
        if not lbl:
            continue
        if hint.get('daypart_label') and lbl not in daypart_cats:
            daypart_cats.append(lbl)
        th = hint.get('time_hint')
        if th and lbl not in time_hint_cats:
            time_hint_cats.append(lbl)
            windows_hint.append({'kind': 'category_hint', 'category': lbl, 'time_hint': th})
        if hint.get('disabled_hint') and not is_closed and lbl not in disabled_open_cats:
            disabled_open_cats.append(lbl)

    for deal in featured_deals or []:
        if not isinstance(deal, dict):
            continue
        title = str(deal.get('title') or '').strip()
        if deal.get('daypart_label') or deal.get('time_hint'):
            windows_hint.append({
                'kind': 'featured_deal',
                'deal_id': deal.get('deal_id'),
                'title': title,
                'time_hint': deal.get('time_hint'),
                'daypart_label': bool(deal.get('daypart_label')),
            })

    slice_drift = _ledger_slice_category_drift(ledger)
    history_drift = [c for c in _hungerrush_history_category_drift(history) if is_daypart_label(c)]

    if daypart_cats:
        reasons.append('hungerrush_daypart_category_names:' + ','.join(sorted(set(daypart_cats))[:5]))
    if time_hint_cats:
        reasons.append('hungerrush_category_time_hints:' + ','.join(sorted(set(time_hint_cats))[:5]))
    if disabled_open_cats:
        reasons.append('hungerrush_disabled_categories_when_open:' + ','.join(sorted(set(disabled_open_cats))[:5]))
    if slice_drift:
        reasons.append('hungerrush_slice_category_drift:' + ','.join(slice_drift[:5]))
    if history_drift:
        reasons.append('hungerrush_history_daypart_drift:' + ','.join(history_drift[:5]))

    all_dp_cats = sorted(set(daypart_cats + time_hint_cats + disabled_open_cats + slice_drift + history_drift))
    if reasons:
        if is_closed:
            reasons.append('hungerrush_observed_while_closed')
        return DaypartAssessment(
            provider='hungerrush',
            verdict='confirmed_dayparting',
            tier='B',
            observed_at=observed_at,
            reasons=reasons,
            daypart_categories=all_dp_cats,
            windows_hint=windows_hint,
        )

    unknown_reasons = [
        'hungerrush_no_category_schedule_schema',
        'hungerrush_scheduled_pickup_checkout_only',
    ]
    if is_closed:
        unknown_reasons.append('hungerrush_observed_while_closed')
    return DaypartAssessment(
        provider='hungerrush',
        verdict='unknown',
        tier='B',
        observed_at=observed_at,
        reasons=unknown_reasons,
        windows_hint=windows_hint,
    )


# ---------------------------------------------------------------------------
# Price / Identity Helpers for Lossless HungerRush Slice Merging
# ---------------------------------------------------------------------------

def _parse_price_bounds(text: str | None) -> tuple[int | None, int | None]:
    if not isinstance(text, str) or not text.strip():
        return None, None
    matches = re.findall(r'\$\s*(\d+(?:\.\d{1,2})?)', text)
    if not matches:
        return None, None
    vals = [int(Decimal(m) * 100) for m in matches]
    return min(vals), max(vals)


def _item_price_signature(
    item: dict[str, Any],
    unit: dict[str, Any] | None,
) -> tuple[int | None, int | None, tuple[int, ...] | None]:
    disp_lo, disp_hi = _parse_price_bounds(item.get('displayed_price_text'))
    sizes_tuple: tuple[int, ...] | None = None
    if isinstance(unit, dict) and isinstance(unit.get('detail'), dict):
        size_prices = [
            s['absolute_price_cents']
            for s in (unit['detail'].get('sizes') or [])
            if isinstance(s.get('absolute_price_cents'), int)
        ]
        if size_prices:
            sizes_tuple = tuple(sorted(size_prices))
    return disp_lo, disp_hi, sizes_tuple


def _sig_primary_cents(sig: tuple[int | None, int | None, tuple[int, ...] | None]) -> int | None:
    disp_lo, _disp_hi, sizes = sig
    return sizes[0] if sizes else disp_lo


def _prices_match(
    sig_a: tuple[int | None, int | None, tuple[int, ...] | None],
    sig_b: tuple[int | None, int | None, tuple[int, ...] | None],
) -> bool:
    lo_a, hi_a, sizes_a = sig_a
    lo_b, hi_b, sizes_b = sig_b
    if sizes_a is not None and sizes_b is not None:
        return sizes_a == sizes_b and lo_a == lo_b and hi_a == hi_b
    return lo_a == lo_b and hi_a == hi_b


def _is_same_cycle_variant(rec_a: dict[str, Any], rec_b: dict[str, Any], policy: RecheckPolicy) -> bool:
    ta = parse_utc(rec_a.get('observed_at'))
    tb = parse_utc(rec_b.get('observed_at'))
    if ta is None or tb is None:
        return True
    return abs((ta - tb).total_seconds()) <= policy.same_cycle_variant_hours * 3600.0


def _merge_str_list(base: list[str], additions: list[str]) -> list[str]:
    out = list(base)
    for val in additions:
        if isinstance(val, str) and val.strip() and val.strip() not in out:
            out.append(val.strip())
    return out


def _hungerrush_doc_counts_and_sections(doc: dict[str, Any]) -> tuple[int, list[str]]:
    items = doc.get('result') or []
    ids = {
        str(it.get('canonical_source_item_id') or it.get('item_id'))
        for it in items
        if isinstance(it, dict) and (it.get('canonical_source_item_id') or it.get('item_id'))
    }
    label_map = doc.get('category_labels') if isinstance(doc.get('category_labels'), dict) else {}
    sec_names: list[str] = []
    for url in doc.get('category_scope') or []:
        lbl = _category_label_from_url(url, label_map)
        if lbl and lbl not in sec_names:
            sec_names.append(lbl)
    return len(ids) or len(items), sec_names


def _build_coverage_summary(
    slice_records: list[dict[str, Any]],
    *,
    unique_item_count: int,
    price_variants: list[dict[str, Any]],
    price_drift_slices: list[str],
    policy: RecheckPolicy,
) -> dict[str, Any]:
    ordered = sorted(slice_records, key=lambda r: (r.get('observed_at') or '', r.get('slice_id') or ''))
    complete_count = sum(1 for r in ordered if r.get('complete'))
    return {
        'schema_version': COVERAGE_VERSION,
        'merged': len(ordered) > 1,
        'slice_count': len(ordered),
        'complete_slice_count': complete_count,
        'all_slices_complete': bool(ordered) and complete_count == len(ordered),
        'unique_item_count': unique_item_count,
        'slices': [
            {
                'slice_id': r['slice_id'],
                'kind': r['kind'],
                'label': r['label'],
                'observed_at': r['observed_at'],
                'scheduled_for': r.get('scheduled_for'),
                'menu_ids': r.get('menu_ids') or [],
                'complete': bool(r.get('complete')),
                'status': r.get('status', 'active'),
                'needs_recheck': bool(r.get('needs_recheck')),
                'item_count': r.get('item_count', 0),
                'section_names': r.get('section_names') or [],
                'receipt': r.get('receipt'),
            }
            for r in ordered
        ],
        'price_variants': price_variants,
        'price_drift_slices': sorted(set(price_drift_slices)),
        'policy': policy.to_dict(),
    }


def upsert_hungerrush_slice(
    output_path: str | Path,
    *,
    scope: dict[str, Any],
    slice_id: str,
    kind: str,
    label: str,
    document: dict[str, Any],
    observed_at: str | datetime,
    complete: bool,
    slices_dir: str | Path,
    scheduled_for: dict[str, Any] | None = None,
    policy: RecheckPolicy = DEFAULT_POLICY,
) -> dict[str, Any]:
    """Atomically save a compacted HungerRush slice receipt and update `<output>.dayparts.json`."""
    import hungerrush_capture_storage as storage

    if kind not in ('menu', 'window', 'full_catalog', 'live'):
        raise ValueError(f'Unsupported daypart slice kind: {kind!r}')
    if not isinstance(slice_id, str) or not slice_id.strip():
        raise ValueError('slice_id must be nonempty')
    obs_utc = parse_utc(observed_at)
    if obs_utc is None:
        raise ValueError('observed_at must be a valid timestamp')

    lpath = ledger_path(output_path).resolve()
    sdir = Path(slices_dir).resolve()
    sdir.mkdir(parents=True, exist_ok=True)
    compact_doc = storage.compact_hungerrush_document(document)
    item_count, section_names = _hungerrush_doc_counts_and_sections(document)

    with capture_lock(Path(str(lpath) + '.lock')):
        ledger = read_ledger(lpath, scope=scope) or new_ledger(scope, policy=policy)
        ledger['policy'] = policy.to_dict()
        receipt = atomic_json(sdir / _safe_slice_filename(slice_id), compact_doc)
        record = {
            'slice_id': slice_id,
            'kind': kind,
            'label': label or slice_id,
            'observed_at': format_utc(obs_utc),
            'scheduled_for': copy.deepcopy(scheduled_for) if scheduled_for else None,
            'menu_ids': [],
            'complete': bool(complete),
            'item_count': item_count,
            'section_names': section_names,
            'category_urls': list(document.get('category_scope') or []),
            'bounded_scope': bool(document.get('bounded_scope', False)),
            'receipt': receipt,
            'status': 'active',
            'needs_recheck': False,
            'missing_from_schedule_count': 0,
        }
        ledger['slices'][slice_id] = record
        reconcile_slices(ledger, now=obs_utc, policy=policy)
        atomic_json(lpath, ledger)
        return ledger


def merge_hungerrush_slices(
    slices: list[tuple[dict[str, Any], dict[str, Any]]],
    *,
    primary_slice_id: str | None = None,
    policy: RecheckPolicy = DEFAULT_POLICY,
) -> dict[str, Any]:
    """Losslessly merge 1+ HungerRush publication slices across dayparts.

    Returns an expanded HungerRush publication dict (call `compact_hungerrush_document`
    before persisting to keep `option_groups_table` compact).
    """
    import hungerrush_capture_storage as storage

    if not slices:
        raise ValueError('Cannot merge empty HungerRush slice list')

    ordered = sorted(
        slices,
        key=lambda pair: (
            1 if (primary_slice_id and pair[0]['slice_id'] == primary_slice_id) else 0,
            pair[0].get('observed_at') or '',
            pair[0]['slice_id'],
        ),
        reverse=True,
    )
    primary_rec, primary_raw = ordered[0]
    primary_expanded = copy.deepcopy(storage.expand_hungerrush_document(primary_raw))

    if len(ordered) == 1:
        items = primary_expanded.get('result') or []
        for it in items:
            if isinstance(it, dict):
                it['observed_slices'] = [primary_rec['slice_id']]
                it['dayparts'] = [primary_rec['label']]
        primary_expanded['daypart_coverage'] = _build_coverage_summary(
            [primary_rec],
            unique_item_count=len(items),
            price_variants=[],
            price_drift_slices=[],
            policy=policy,
        )
        return primary_expanded

    primary_ctx = primary_expanded['context']
    merged_category_scope: list[str] = []
    merged_category_labels: dict[str, str] = {}
    merged_schedule_hints: dict[str, dict[str, Any]] = {}
    merged_deals: dict[tuple[str | None, str], dict[str, Any]] = {}

    merged_items: dict[str, dict[str, Any]] = {}
    canonical_meta: dict[str, tuple[dict[str, Any], str, tuple[int | None, int | None, tuple[int, ...] | None]]] = {}
    merged_units: dict[str, dict[str, Any]] = {}
    item_unit_keys: dict[str, str] = {}
    price_variants: list[dict[str, Any]] = []
    price_drift_slices: list[str] = []

    for rec, raw_doc in ordered:
        doc = storage.expand_hungerrush_document(raw_doc)
        sid = rec['slice_id']
        label = rec['label']
        slice_ctx = doc['context']
        slice_units = doc.get('units') or {}

        for url in doc.get('category_scope') or []:
            if url not in merged_category_scope:
                merged_category_scope.append(url)
        for url, lbl in (doc.get('category_labels') or {}).items():
            merged_category_labels.setdefault(url, lbl)
        for hint in doc.get('category_schedule_hints') or []:
            if isinstance(hint, dict) and hint.get('url') and hint['url'] not in merged_schedule_hints:
                merged_schedule_hints[hint['url']] = copy.deepcopy(hint)
        for deal in doc.get('featured_deals') or []:
            if isinstance(deal, dict):
                dkey = (deal.get('deal_id'), str(deal.get('title') or ''))
                if dkey not in merged_deals:
                    merged_deals[dkey] = copy.deepcopy(deal)

        for raw_item in doc.get('result') or []:
            if not isinstance(raw_item, dict):
                continue
            clean_item = strip_daypart_item_fields(copy.deepcopy(raw_item))
            source_id = str(clean_item.get('item_id') or '')
            if not source_id:
                continue
            base_key = storage.item_key(clean_item)
            orig_tkey = detail_task(clean_item, slice_ctx)['key']
            unit = slice_units.get(orig_tkey)
            name = str(clean_item.get('name') or '').strip()
            price_sig = _item_price_signature(clean_item, unit)

            if base_key not in merged_items:
                entry = copy.deepcopy(clean_item)
                entry['source_item_id'] = source_id
                entry['observed_slices'] = [sid]
                entry['dayparts'] = [label]
                if unit is not None:
                    merged_units[orig_tkey] = copy.deepcopy(unit)
                    entry['unit_key'] = orig_tkey
                    item_unit_keys[base_key] = orig_tkey
                merged_items[base_key] = entry
                canonical_meta[base_key] = (rec, name, price_sig)
                continue

            existing = merged_items[base_key]
            existing_rec, existing_name, existing_sig = canonical_meta[base_key]
            if existing_name == name and _prices_match(existing_sig, price_sig):
                existing['memberships'] = _merge_str_list(
                    list(existing.get('memberships') or []),
                    list(clean_item.get('memberships') or []),
                )
                existing_src_attrs = dict(
                    existing.get('source_membership_attributes')
                    or {m: existing.get('raw_attributes', {}) for m in existing.get('memberships') or []}
                )
                cand_src_attrs = dict(
                    clean_item.get('source_membership_attributes')
                    or {m: clean_item.get('raw_attributes', {}) for m in clean_item.get('memberships') or []}
                )
                for m, attrs in cand_src_attrs.items():
                    existing_src_attrs.setdefault(m, attrs)
                if len(existing['memberships']) > 1 or 'source_membership_attributes' in existing:
                    existing['source_membership_attributes'] = existing_src_attrs
                existing['observed_slices'] = _merge_str_list(existing.get('observed_slices') or [], [sid])
                existing['dayparts'] = _merge_str_list(existing.get('dayparts') or [], [label])
                if base_key not in item_unit_keys and unit is not None:
                    merged_units[orig_tkey] = copy.deepcopy(unit)
                    existing['unit_key'] = orig_tkey
                    item_unit_keys[base_key] = orig_tkey
                    canonical_meta[base_key] = (existing_rec, existing_name, price_sig)
                continue

            # Price or name differs across slices
            if _is_same_cycle_variant(existing_rec, rec, policy):
                variant_id = f'{source_id}@{sid}'
                variant_key = f'{base_key}@{sid}'
                if variant_key not in merged_items:
                    entry = copy.deepcopy(clean_item)
                    entry['item_id'] = variant_id
                    entry['source_item_id'] = variant_id
                    entry['canonical_source_item_id'] = source_id
                    entry['daypart_variant'] = True
                    entry['variant_slice_id'] = sid
                    entry['observed_slices'] = [sid]
                    entry['dayparts'] = [label]
                    if unit is not None:
                        v_ukey = f'{orig_tkey}@{sid}'
                        merged_units[v_ukey] = copy.deepcopy(unit)
                        entry['unit_key'] = v_ukey
                        item_unit_keys[variant_key] = v_ukey
                    merged_items[variant_key] = entry
                    price_variants.append({
                        'source_item_id': source_id,
                        'name': name,
                        'primary_slice': existing_rec['slice_id'],
                        'primary_price_cents': _sig_primary_cents(existing_sig),
                        'variant_id': variant_id,
                        'variant_slice': sid,
                        'variant_price_cents': _sig_primary_cents(price_sig),
                    })
            else:
                price_drift_slices.append(sid)
                existing['memberships'] = _merge_str_list(
                    list(existing.get('memberships') or []),
                    list(clean_item.get('memberships') or []),
                )
                existing['observed_slices'] = _merge_str_list(existing.get('observed_slices') or [], [sid])
                existing['dayparts'] = _merge_str_list(existing.get('dayparts') or [], [label])

    final_items = list(merged_items.values())

    # Compute honest merged completion across ALL items in all active slices
    inventory_keys: list[str] = []
    successful_keys: list[str] = []
    for k, it in merged_items.items():
        if not it.get('has_options'):
            continue
        ukey = it.get('unit_key')
        if not ukey:
            base_clean = strip_daypart_item_fields(it)
            if it.get('daypart_variant') and it.get('canonical_source_item_id'):
                base_clean['item_id'] = it['canonical_source_item_id']
                ukey = f"{detail_task(base_clean, primary_ctx)['key']}@{it['variant_slice_id']}"
            else:
                ukey = detail_task(base_clean, primary_ctx)['key']
        inventory_keys.append(ukey)
        if ukey in merged_units:
            successful_keys.append(ukey)

    coverage = _build_coverage_summary(
        [rec for rec, _ in ordered],
        unique_item_count=len(final_items),
        price_variants=price_variants,
        price_drift_slices=price_drift_slices,
        policy=policy,
    )
    merged_completion = completion_summary(
        catalog_complete=True,
        inventory_keys=inventory_keys,
        successful_keys=successful_keys,
        latest_attempt_valid=True,
        context_verified=False,
        selected_keys=primary_expanded.get('selected_keys') or [],
        deferred_keys=primary_expanded.get('deferred_keys') or [],
    )
    merged_doc = copy.deepcopy(primary_expanded)
    merged_doc['category_scope'] = merged_category_scope
    merged_doc['category_labels'] = merged_category_labels
    if merged_schedule_hints:
        merged_doc['category_schedule_hints'] = list(merged_schedule_hints.values())
    if merged_deals:
        merged_doc['featured_deals'] = list(merged_deals.values())
    merged_doc['result'] = final_items
    merged_doc['units'] = merged_units
    merged_doc['catalog_only_item_ids'] = [it['item_id'] for it in final_items if not it.get('has_options')]
    merged_doc['completion'] = merged_completion
    merged_doc['complete'] = bool(merged_completion['complete'])
    merged_doc['status'] = 'complete' if merged_doc['complete'] else 'partial'
    merged_doc['daypart_coverage'] = coverage
    return merged_doc


def single_slice_coverage(
    *,
    slice_id: str,
    kind: str,
    label: str,
    observed_at: str | datetime,
    document: dict[str, Any],
    receipt: dict[str, Any],
    policy: RecheckPolicy = DEFAULT_POLICY,
) -> dict[str, Any]:
    """Build a single-slice `daypart_coverage` summary (used for isolated single-item probes)."""
    obs_utc = parse_utc(observed_at) or datetime.now(timezone.utc)
    item_count, section_names = _hungerrush_doc_counts_and_sections(document)
    rec = {
        'slice_id': slice_id,
        'kind': kind,
        'label': label,
        'observed_at': format_utc(obs_utc),
        'scheduled_for': None,
        'menu_ids': [],
        'complete': bool(document.get('complete', False)),
        'status': 'active',
        'needs_recheck': False,
        'item_count': item_count,
        'section_names': section_names,
        'receipt': receipt,
    }
    return _build_coverage_summary(
        [rec],
        unique_item_count=item_count,
        price_variants=[],
        price_drift_slices=[],
        policy=policy,
    )


def validate_merged_publication(
    value: dict[str, Any],
    *,
    output: str | Path | None = None,
    max_age_hours: float = 24,
    clock: datetime | None = None,
    requested_time: str | None = None,
    require_headed: bool = False,
) -> dict[str, Any]:
    """Cryptographically validate a multi-slice merged HungerRush publication.

    Verifies:
    - Every slice receipt in `daypart_coverage['slices']` exists, matches its SHA256,
      belongs to the same store identity, and passes single-slice `validate_publication`
      (strict `max_age_hours` for the current slice; `slice_expire_days` TTL for
      retained earlier slices).
    - Re-merging those hash-verified slices reproduces `result`, `units`,
      `category_scope`, `completion`, `complete`, and `daypart_coverage`.
    - When `output` is given, `.attempts.json`, `.checkpoint.json`,
      `.discovery-history.json`, and `current['publication']` all bind strictly
      (so a newer failed attempt always invalidates the merged publication).
    """
    import hungerrush_capture_storage as storage
    import hungerrush_category_acquisition as category_acquisition
    import menu_observation_history as history_mod

    value = storage.expand_hungerrush_document(value)
    clock = clock or datetime.now(timezone.utc)
    coverage = value.get('daypart_coverage')
    if (
        not isinstance(coverage, dict)
        or coverage.get('schema_version') != COVERAGE_VERSION
        or coverage.get('merged') is not True
        or not isinstance(coverage.get('slices'), list)
        or len(coverage['slices']) < 2
    ):
        raise HungerRushError('invalid_daypart_coverage')

    pol = RecheckPolicy.from_dict(coverage.get('policy'))
    storage.validate_age(max_age_hours)
    run = value.get('capture_run') or {}
    run_id = run.get('run_id')
    if not run_id:
        raise HungerRushError('invalid_runtime')

    expected_store = {
        k: value['context']['identity'][k]
        for k in ('site_id', 'business_id', 'store_id', 'source_url')
    }

    verified_slices: list[tuple[dict[str, Any], dict[str, Any]]] = []
    primary_slice_id: str | None = None
    primary_doc: dict[str, Any] | None = None

    for srec in coverage['slices']:
        if not isinstance(srec, dict) or not isinstance(srec.get('receipt'), dict):
            raise HungerRushError('invalid_daypart_slice_receipt')
        raw_bytes = read_artifact(srec['receipt'])
        slice_doc = storage.expand_hungerrush_document(json.loads(raw_bytes.decode('utf-8')))
        slice_ident = (slice_doc.get('context') or {}).get('identity') or {}
        if {k: slice_ident.get(k) for k in expected_store} != expected_store:
            raise HungerRushError('daypart_slice_identity_mismatch')

        is_primary = (slice_doc.get('capture_run') or {}).get('run_id') == run_id
        if is_primary:
            storage.validate_publication(
                slice_doc,
                output=None,
                max_age_hours=max_age_hours,
                clock=clock,
                requested_time=requested_time,
                require_headed=require_headed,
            )
            primary_slice_id = srec['slice_id']
            primary_doc = slice_doc
        else:
            slice_finished = storage.instant((slice_doc.get('capture_run') or {}).get('finished_at') or srec.get('observed_at') or '')
            slice_obs = parse_utc(srec.get('observed_at')) or slice_finished
            if slice_obs > clock or (clock - slice_obs) > timedelta(days=pol.slice_expire_days):
                raise HungerRushError('stale_evidence')
            storage.validate_publication(
                slice_doc,
                output=None,
                max_age_hours=slice_doc.get('max_age_hours', max_age_hours),
                clock=slice_finished,
                requested_time=requested_time,
                require_headed=require_headed,
            )
        verified_slices.append((srec, slice_doc))

    if primary_slice_id is None or primary_doc is None:
        raise HungerRushError('current_slice_missing_from_merge')

    remerged = merge_hungerrush_slices(verified_slices, primary_slice_id=primary_slice_id, policy=pol)
    for field in ('category_scope', 'result', 'units', 'catalog_only_item_ids', 'completion', 'complete', 'status', 'daypart_coverage'):
        if remerged.get(field) != value.get(field):
            raise HungerRushError('merged_publication_mismatch', field)

    if output is not None:
        current = load_checkpoint(str(output) + '.attempts.json')
        work = storage.read_checkpoint(str(output) + '.checkpoint.json')
        if (
            not current
            or current.get('run_id') != run_id
            or current.get('status') not in ('partial', 'complete')
            or not isinstance(work, dict)
            or current != work.get('last_attempt')
        ):
            raise HungerRushError('newer_attempt_invalidates_output')

        pub = storage.expand_hungerrush_document(storage.read(current['publication'], run_id))
        if pub != value:
            raise HungerRushError('current_publication_binding_mismatch')
        if any(work.get('units', {}).get(k) != u for k, u in primary_doc.get('units', {}).items()):
            raise HungerRushError('current_publication_binding_mismatch')

        ctx = primary_doc['context']
        expected_scope = {
            'provider': 'hungerrush',
            'restaurant_id': digest({k: ctx['identity'][k] for k in ('site_id', 'business_id', 'store_id')}),
            'source_url': ctx['identity']['source_url'],
            'order_mode': 'pickup',
        }
        hist = history_mod.read_history(str(output) + '.discovery-history.json', scope=expected_scope)
        if not hist:
            raise HungerRushError('observation_history_missing')
        for phase in ('initial', 'final'):
            if primary_doc['evidence'].get('category_receipts'):
                for url, row in primary_doc['evidence']['category_receipts'][phase].items():
                    pkt = storage.read(row['source'], row['run_id'])
                    from hungerrush_data import parse_category
                    category_acquisition.observation_binding(hist, row, pkt, parse_category(pkt, ctx['identity'], url))

        lpath = ledger_path(output)
        if lpath.exists():
            ledger = read_ledger(lpath, scope=hungerrush_daypart_scope(ctx['identity']))
            if not ledger:
                raise HungerRushError('daypart_ledger_invalid')

    return value
