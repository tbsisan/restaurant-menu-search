from __future__ import annotations

import copy
from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
import sys
from zoneinfo import ZoneInfo

import pytest

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from chownow_browser import ChowNowBrowser, native_label
from chownow_contract import api_url, local_time, storefront
from chownow_daypart import (
    assess_chownow_dayparting,
    graph_inventory_signature,
    graphs_differ,
    is_composite_menu_id,
    merge_chownow_slices,
    normalize_menu_id_base,
    parse_pickup_hours,
    plan_chownow_daypart_probes,
    publish_merged_chownow_slice,
    resolve_chownow_windows,
    snap_picker_time,
    supports_order_ahead,
    verify_merged_publication,
)
from chownow_menu_data import parse_menu, selected_output
from menu_daypart_merge import ledger_path, read_ledger
from menu_daypart_policy import DEFAULT_POLICY, DaypartAssessment, RecheckPolicy, format_utc
from menu_matcher.adapters import load_menu
from menu_matcher.engine import option_text
from orchestrate_chownow_harvests import Target, metrics, output_path
from parse_chownow_menu import parse_publication
import scrape_chownow_menu as worker
from test_chownow_menu_data import fixture, source


HONOLULU_URL = 'https://direct.chownow.com/order/41137/locations/62658'
HONOLULU_TARGET = Target('Oh My Grill - McCully', 'Honolulu', '1960 Kapiolani Blvd', HONOLULU_URL, 'Pacific/Honolulu', 21.3, -157.83)
BENITOS_URL = 'https://www.chownow.com/order/17390/locations/24865?cn_channel=google_cn_marketplace'
BENITOS_TARGET = Target("Benito's Pizza", 'New Boston', '37135 Willow Rd', BENITOS_URL)


def _make_7day_hours(start_date_str: str, ranges_by_dow: dict[str, list[dict]], *, days: int = 7) -> list[dict]:
    start = datetime.fromisoformat(start_date_str).date()
    dows = ['monday', 'tuesday', 'wednesday', 'thursday', 'friday', 'saturday', 'sunday']
    out = []
    for offset in range(days):
        d = start + timedelta(days=offset)
        dow = dows[d.weekday()]
        out.append({'date': d.isoformat(), 'dow': dow, 'ranges': copy.deepcopy(ranges_by_dow.get(dow, []))})
    return out


def _cards_for_body(body: dict) -> list[dict]:
    graph = parse_menu(body)
    rows = {row['item_id']: row for row in graph['items']}
    return [
        {'name': item['name'], 'price': f"${rows[item['id']]['price_cents'] / 100:.2f}"}
        for category in body['menu_categories']
        for item in category['items']
        if item['id'] in rows
    ]


def _pub_doc_from_body(body: dict, *, run_id: str = 'run1') -> dict:
    graph = parse_menu(body)
    return {
        'provider': 'chownow',
        'order_mode': 'pickup',
        'schema_version': 1,
        'run_id': run_id,
        'source_schema': 'chownow-web-bulk-v3',
        'limit_items': 0,
        **selected_output(graph, 0),
    }


def _clean_benitos_body() -> dict:
    body = source()
    for group in body['modifier_categories']:
        if group['max_qty'] is None:
            group['max_qty'] = len(group['modifiers'])
    return body


# ---------------------------------------------------------------------------
# 1. Schedule Parsing, Closed-Window Pruning, Split Shifts, Horizon Deferral
# ---------------------------------------------------------------------------

def test_schedule_prunes_closed_hours_holidays_and_deduplicates_tokens():
    # Benito's Pizza: 11:00-23:00 daily -> prunes early_breakfast (08:30) and late_breakfast (10:30)
    benitos_rest = fixture('restaurant')['body']
    benitos_pickup = copy.deepcopy(benitos_rest['fulfillment']['pickup'])
    benitos_pickup['order_ahead'] = {'min_lead_time': 30, 'max_lead_time': None, 'precision': 15}
    # Reference time: Monday 2026-11-16 18:15 Detroit (within +/-25m of 18:30 dinner) -> next weekday is Tue 2026-11-17
    ref = datetime(2026, 11, 16, 18, 15, tzinfo=ZoneInfo('America/Detroit')).astimezone(timezone.utc)
    resolved = resolve_chownow_windows(
        pickup_capability=benitos_pickup,
        reference_now=ref,
        timezone_name='America/Detroit',
        initial_accepted_local=datetime(2026, 11, 16, 18, 15, tzinfo=ZoneInfo('America/Detroit')),
    )
    pruned_ids = {p['window_id'] for p in resolved['pruned_closed']}
    assert pruned_ids == {'weekday_early_breakfast', 'weekday_late_breakfast'}
    assert 'weekday_dinner' in resolved['covered_by_initial']
    # weekday_lunch and tuesday_special both resolve to Tue 2026-11-17 12:45 -> deduplicated to ONE probe!
    tokens = [w['token'] for w in resolved['runnable']]
    assert len(tokens) == len(set(tokens))
    lunch_slot = next(w for w in resolved['runnable'] if w['window_id'] == 'weekday_lunch')
    assert lunch_slot['token'] == '202611171245'
    assert set(lunch_slot['covers_window_ids']) == {'weekday_lunch', 'tuesday_special'}
    assert not resolved['deferred_horizon']

    # Malek Al Kabob pattern: 10:00-22:00 with Christmas Fri 2026-12-25 ranges=[] (closed holiday)
    malek_hours = _make_7day_hours('2026-12-20', {
        d: [{'from': '10:00', 'to': '22:00', 'label': None}]
        for d in ('sunday', 'monday', 'tuesday', 'wednesday', 'thursday', 'saturday')
    })
    malek_pickup = {'hours': malek_hours, 'order_ahead': {'min_lead_time': 30, 'max_lead_time': None, 'precision': None}}
    ref_malek = datetime(2026, 12, 20, 20, 40, tzinfo=ZoneInfo('America/Detroit')).astimezone(timezone.utc)
    res_malek = resolve_chownow_windows(
        pickup_capability=malek_pickup,
        reference_now=ref_malek,
        timezone_name='America/Detroit',
    )
    assert all(w['local_date'] != '2026-12-25' for w in res_malek['runnable'])
    assert 'weekday_early_breakfast' in {p['window_id'] for p in res_malek['pruned_closed']}
    assert any(w['window_id'] == 'weekday_late_breakfast' for w in res_malek['runnable'])

    # Oh My Grill McCully: 00:00-00:30 + 09:30-23:59 -> NOT daytime split, anchors late_breakfast at 10:00!
    omg_hours = _make_7day_hours('2026-11-18', {
        d: [{'from': '00:00', 'to': '00:30', 'label': None}, {'from': '09:30', 'to': '23:59', 'label': None}]
        for d in ('monday', 'tuesday', 'wednesday', 'thursday', 'friday', 'saturday', 'sunday')
    })
    omg_pickup = {'hours': omg_hours, 'order_ahead': {'min_lead_time': 30, 'max_lead_time': None, 'precision': None}}
    parsed_omg = parse_pickup_hours(omg_pickup)
    assert parsed_omg['split_daytime'] is False
    ref_omg = datetime(2026, 11, 18, 17, 30, tzinfo=ZoneInfo('Pacific/Honolulu')).astimezone(timezone.utc)
    res_omg = resolve_chownow_windows(
        pickup_capability=omg_pickup,
        reference_now=ref_omg,
        timezone_name='Pacific/Honolulu',
        initial_accepted_local=datetime(2026, 11, 18, 17, 30, tzinfo=ZoneInfo('Pacific/Honolulu')),
    )
    assert 'weekday_early_breakfast' in {p['window_id'] for p in res_omg['pruned_closed']}
    bf_slot = next(w for w in res_omg['runnable'] if w['window_id'] == 'weekday_late_breakfast')
    assert bf_slot['local_start'] == '10:00'  # lands squarely inside 9AM-11AM Breakfast!

    # Cutoff regression: an 11:15 AM capture (15m after 11AM Breakfast cutoff) MUST NOT skip 10:00 Breakfast!
    res_cutoff = resolve_chownow_windows(
        pickup_capability=omg_pickup,
        reference_now=datetime(2026, 11, 18, 11, 15, tzinfo=ZoneInfo('Pacific/Honolulu')).astimezone(timezone.utc),
        timezone_name='Pacific/Honolulu',
        initial_accepted_local=datetime(2026, 11, 18, 11, 15, tzinfo=ZoneInfo('Pacific/Honolulu')),
    )
    assert 'weekday_late_breakfast' not in res_cutoff['covered_by_initial']
    assert any(w['window_id'] == 'weekday_late_breakfast' and w['local_start'] == '10:00' for w in res_cutoff['runnable'])

    # Split-shift restaurant: 11:00-14:30 Lunch + 17:00-22:00 Dinner -> prunes 15:45 afternoon gap
    split_hours = _make_7day_hours('2026-12-21', {
        d: [
            {'from': '11:00', 'to': '14:30', 'label': 'Lunch'},
            {'from': '17:00', 'to': '22:00', 'label': 'Dinner'},
        ]
        for d in ('monday', 'tuesday', 'wednesday', 'thursday', 'friday', 'saturday', 'sunday')
    })
    split_pickup = {'hours': split_hours, 'order_ahead': {'min_lead_time': 30, 'max_lead_time': None, 'precision': 15}}
    assert parse_pickup_hours(split_pickup)['split_daytime'] is True
    res_split = resolve_chownow_windows(
        pickup_capability=split_pickup,
        reference_now=datetime(2026, 12, 21, 9, 0, tzinfo=ZoneInfo('America/Detroit')).astimezone(timezone.utc),
        timezone_name='America/Detroit',
    )
    assert 'weekday_afternoon' in {p['window_id'] for p in res_split['pruned_closed']}
    runnable_ids = {w['window_id'] for w in res_split['runnable']}
    assert {'weekday_lunch', 'weekday_dinner'}.issubset(runnable_ids)

    # Short 2-day order_ahead.days horizon defers weekend_brunch cleanly
    short_source = {
        'order_ahead': {
            'is_pickup_ahead_available': True,
            'days': [
                {'date': '2026-12-21', 'pickup_index_ranges': [{'from': 44, 'to': 88}]},
                {'date': '2026-12-22', 'pickup_index_ranges': [{'from': 44, 'to': 88}]},
            ],
        }
    }
    res_short = resolve_chownow_windows(
        pickup_capability=split_pickup,
        restaurant_source=short_source,
        reference_now=datetime(2026, 12, 21, 9, 0, tzinfo=ZoneInfo('America/Detroit')).astimezone(timezone.utc),
        timezone_name='America/Detroit',
    )
    assert any(d['window_id'] == 'weekend_brunch' for d in res_short['deferred_horizon'])

    # Tuesday afternoon (14:45) falls back to Tuesday 17:30 today; Tuesday evening (19:00) on 7-day Tue..Mon defers Tuesday!
    tue_hours = _make_7day_hours('2026-12-22', {
        d: [{'from': '11:00', 'to': '22:00', 'label': None}]
        for d in ('monday', 'tuesday', 'wednesday', 'thursday', 'friday', 'saturday', 'sunday')
    })
    tue_pickup = {'hours': tue_hours, 'order_ahead': {'min_lead_time': 30, 'max_lead_time': None, 'precision': 15}}
    res_tue_aft = resolve_chownow_windows(
        pickup_capability=tue_pickup,
        reference_now=datetime(2026, 12, 22, 14, 45, tzinfo=ZoneInfo('America/Detroit')).astimezone(timezone.utc),
        timezone_name='America/Detroit',
    )
    tue_slot = next(w for w in res_tue_aft['runnable'] if w['window_id'] == 'tuesday_special')
    assert tue_slot['token'] == '202612221730'
    assert not res_tue_aft['deferred_horizon']

    res_tue_eve = resolve_chownow_windows(
        pickup_capability=tue_pickup,
        reference_now=datetime(2026, 12, 22, 19, 0, tzinfo=ZoneInfo('America/Detroit')).astimezone(timezone.utc),
        timezone_name='America/Detroit',
    )
    assert any(d['window_id'] == 'tuesday_special' for d in res_tue_eve['deferred_horizon'])


# ---------------------------------------------------------------------------
# 2. Assessment & Short-Circuit Policy Planning
# ---------------------------------------------------------------------------

def test_assess_chownow_dayparting_real_fixtures():
    bf_graph = parse_menu(fixture('honolulu-direct-breakfast'))
    dn_graph = parse_menu(fixture('honolulu-direct-dinner'))

    assert is_composite_menu_id(bf_graph['menu_id']) is True
    assert is_composite_menu_id(dn_graph['menu_id']) is False
    assert normalize_menu_id_base(bf_graph['menu_id']) != normalize_menu_id_base(dn_graph['menu_id'])

    diff = graphs_differ(graph_inventory_signature(dn_graph), graph_inventory_signature(bf_graph))
    assert diff['has_delta'] is True
    assert diff['menu_base_changed'] is True
    assert diff['added_item_count'] == 24
    assert diff['added_categories'] == ['Breakfast | Only 9AM - 11AM']

    bf_assess = assess_chownow_dayparting(graph=bf_graph, observed_at='2026-11-19T07:13:00Z')
    assert bf_assess.verdict == 'confirmed_dayparting'
    assert any(r.startswith('chownow_composite_menu_id:') for r in bf_assess.reasons)
    assert 'Breakfast | Only 9AM - 11AM' in bf_assess.daypart_categories

    dn_only = assess_chownow_dayparting(graph=dn_graph, observed_at='2026-11-19T07:15:00Z')
    assert dn_only.verdict == 'unknown'

    both_ids = assess_chownow_dayparting(
        graph=dn_graph,
        observed_menu_ids=[bf_graph['menu_id'], dn_graph['menu_id']],
        observed_at='2026-11-19T07:15:00Z',
    )
    assert both_ids.verdict == 'confirmed_dayparting'
    assert 'chownow_multiple_menu_bases:2' in both_ids.reasons

    # Single-menu Benito's proven no_dayparting ONLY after all open windows probed with zero deltas
    benitos_graph = parse_menu(_clean_benitos_body())
    benitos_unknown = assess_chownow_dayparting(graph=benitos_graph, observed_at='2026-11-19T12:00:00Z')
    assert benitos_unknown.verdict == 'unknown'
    benitos_swept = assess_chownow_dayparting(
        graph=benitos_graph,
        probed_window_ids=['weekday_lunch', 'weekday_dinner', 'weekend_brunch'],
        all_open_windows_probed=True,
        observed_at='2026-11-19T12:00:00Z',
    )
    assert benitos_swept.verdict == 'no_dayparting'
    assert benitos_swept.reasons == ['chownow_all_open_windows_identical']

    # Historical category drift in observations.json triggers confirmed_dayparting
    hist = {
        'inventories': {
            'h1': {'categories': {'1': 'Appetizers', '2': 'Lunch Specials'}},
            'h2': {'categories': {'1': 'Appetizers'}},
        }
    }
    hist_assess = assess_chownow_dayparting(graph=benitos_graph, history=hist, observed_at='2026-11-19T12:00:00Z')
    assert hist_assess.verdict == 'confirmed_dayparting'
    assert any('history_daypart_drift' in r for r in hist_assess.reasons)


def test_plan_short_circuits_on_tier_a_no_dayparting_order_ahead_and_cache():
    now = datetime(2026, 12, 21, 18, 0, tzinfo=timezone.utc)
    hours = _make_7day_hours('2026-12-21', {
        d: [{'from': '11:00', 'to': '22:00', 'label': None}]
        for d in ('monday', 'tuesday', 'wednesday', 'thursday', 'friday', 'saturday', 'sunday')
    })
    pickup = {'hours': hours, 'order_ahead': {'min_lead_time': 30, 'max_lead_time': None, 'precision': 15}}
    unknown_cn = DaypartAssessment('chownow', 'unknown', 'B', observed_at=format_utc(now))

    # 1. Fresh Tier-A no_dayparting -> short-circuits!
    fresh_ue = DaypartAssessment('ubereats', 'no_dayparting', 'A', observed_at=format_utc(now - timedelta(days=5)))
    plan = plan_chownow_daypart_probes(
        chownow_assessment=unknown_cn,
        pickup_capability=pickup,
        reference_now=now,
        paired_assessments=[fresh_ue],
    )
    assert plan['action'] == 'skip_proven_no_dayparting'
    assert plan['proof_providers'] == ['ubereats']
    assert plan['windows']['runnable'] == []
    assert plan['restaurant_complete_eligible'] is True

    # 2. Positive ChowNow signal overrides Tier-A no_dayparting -> runs scheduled probe!
    pos_cn = DaypartAssessment('chownow', 'confirmed_dayparting', 'B', observed_at=format_utc(now),
                               reasons=['chownow_composite_menu_id:A~B'])
    plan_pos = plan_chownow_daypart_probes(
        chownow_assessment=pos_cn,
        pickup_capability=pickup,
        reference_now=now,
        paired_assessments=[fresh_ue],
    )
    assert plan_pos['action'] == 'probe_scheduled_windows'
    assert len(plan_pos['windows']['runnable']) >= 3

    # 3. Stale Tier-A proof (>30d) does NOT short-circuit
    stale_ue = DaypartAssessment('ubereats', 'no_dayparting', 'A', observed_at=format_utc(now - timedelta(days=45)))
    plan_stale = plan_chownow_daypart_probes(
        chownow_assessment=unknown_cn,
        pickup_capability=pickup,
        reference_now=now,
        paired_assessments=[stale_ue],
    )
    assert plan_stale['action'] == 'probe_scheduled_windows'
    assert 'paired_no_dayparting_proof_expired' in plan_stale['reason']

    # 4. Order-ahead absent (Benito's real fixture) -> clean skip, not crash
    benitos_rest = fixture('restaurant')['body']
    assert supports_order_ahead(benitos_rest, benitos_rest['fulfillment']['pickup'])[0] is False
    plan_no_oa = plan_chownow_daypart_probes(
        chownow_assessment=unknown_cn,
        pickup_capability=benitos_rest['fulfillment']['pickup'],
        restaurant_source=benitos_rest,
        reference_now=now,
    )
    assert plan_no_oa['action'] == 'skip_order_ahead_unavailable'
    assert plan_no_oa['restaurant_complete_eligible'] is False

    # 5. Cached probe within TTL -> fresh_probe_cached (or only newly eligible deferred window)
    cached = {
        'last_probed_at': format_utc(now - timedelta(days=3)),
        'has_dayparting': False,
        'probed_window_ids': ['weekday_lunch', 'weekday_afternoon', 'weekday_dinner', 'weekday_late_night', 'tuesday_special'],
    }
    plan_partial_cache = plan_chownow_daypart_probes(
        chownow_assessment=unknown_cn,
        pickup_capability=pickup,
        reference_now=now,
        cached_probe_state=cached,
    )
    assert plan_partial_cache['action'] == 'probe_deferred_horizon_windows'
    assert [w['window_id'] for w in plan_partial_cache['windows']['runnable']] == ['weekend_brunch']

    cached_full = {**cached, 'probed_window_ids': [*cached['probed_window_ids'], 'weekend_brunch']}
    plan_full_cache = plan_chownow_daypart_probes(
        chownow_assessment=unknown_cn,
        pickup_capability=pickup,
        reference_now=now,
        cached_probe_state=cached_full,
    )
    assert plan_full_cache['action'] == 'fresh_probe_cached'
    assert plan_full_cache['windows']['runnable'] == []


# ---------------------------------------------------------------------------
# 3. Lossless Multi-Slice Merging, Modifier Conflict Isolation, & menu_matcher
# ---------------------------------------------------------------------------

def test_merge_real_honolulu_breakfast_and_dinner_and_load_menu(tmp_path):
    bf_doc = _pub_doc_from_body(fixture('honolulu-direct-breakfast'), run_id='run-omg')
    dn_doc = _pub_doc_from_body(fixture('honolulu-direct-dinner'), run_id='run-omg')
    assert len(bf_doc['items']) == 208
    assert len(dn_doc['items']) == 184

    out = tmp_path / 'oh-my-grill.json'
    scope = {'provider': 'chownow', 'restaurant_id': HONOLULU_TARGET.key, 'order_mode': 'pickup'}
    slices_dir = tmp_path / 'daypart-slices'

    # Publish Dinner first, then Breakfast (same run cycle)
    publish_merged_chownow_slice(
        out, scope=scope, slice_id='window:weekday_dinner', kind='window',
        label='Weekday Dinner (18:30)', document=dn_doc, observed_at='2026-11-19T07:10:00Z',
        complete=True, slices_dir=slices_dir, menu_ids=[dn_doc['menu_id']],
    )
    merged, _, ledger = publish_merged_chownow_slice(
        out, scope=scope, slice_id='window:weekday_late_breakfast', kind='window',
        label='Weekday Late Breakfast (10:30)', document=bf_doc, observed_at='2026-11-19T07:13:00Z',
        complete=True, slices_dir=slices_dir, menu_ids=[bf_doc['menu_id']],
        restaurant_complete=True,
    )

    assert len(merged['items']) == 208
    assert len(merged['categories']) == 26
    assert len(merged['modifier_groups']) == 68
    assert len(merged['modifier_choices']) == 248
    assert merged['coverage']['served_menu_complete'] is True
    assert merged['coverage']['restaurant_complete'] is True
    assert merged['daypart_coverage']['merged'] is True
    assert merged['daypart_coverage']['slice_count'] == 2
    assert merged['daypart_coverage']['unique_item_count'] == 208
    assert merged['daypart_coverage']['price_variants'] == []
    assert set(merged['menu_ids']) == {bf_doc['menu_id'], dn_doc['menu_id']}

    bf_cat = next(c for c in merged['categories'] if 'Breakfast' in c['name'])
    assert bf_cat['observed_slices'] == ['window:weekday_late_breakfast']
    bf_item_ids = set(bf_cat['item_ids'])
    assert len(bf_item_ids) == 24

    items_by_id = {it['item_id']: it for it in merged['items']}
    for iid in bf_item_ids:
        assert items_by_id[iid]['observed_slices'] == ['window:weekday_late_breakfast']
        assert items_by_id[iid]['dayparts'] == ['Weekday Late Breakfast (10:30)']
    shared_id = next(iter(set(items_by_id) - bf_item_ids))
    assert set(items_by_id[shared_id]['observed_slices']) == {'window:weekday_dinner', 'window:weekday_late_breakfast'}

    # Ledger reads cleanly through shared menu_daypart_merge.read_ledger
    assert read_ledger(ledger_path(out), scope=scope)['slices'].keys() == ledger['slices'].keys()

    # Roundtrip through parse_chownow_menu.parse_publication + menu_matcher.adapters.load_menu
    parsed = parse_publication(merged, verify_stage_metadata=False)
    assert parsed['option_groups_storage_version'] == 1
    assert len(parsed['option_groups_table']) == 68
    assert parsed['daypart_coverage']['unique_item_count'] == 208

    parsed_path = tmp_path / 'oh-my-grill.parsed.json'
    parsed_path.write_text(json.dumps(parsed), encoding='utf-8')
    loaded = load_menu(parsed_path, 'oh-my-grill-mccully', 'chownow')
    regular = [item for item in loaded if item.category.casefold() != 'most ordered']
    assert len(regular) == 208
    loaded_bf = [item for item in regular if item.id in bf_item_ids]
    assert len(loaded_bf) == 24
    assert all(item.attributes.get('dayparts') == ['Weekday Late Breakfast (10:30)'] for item in loaded_bf)
    assert any(item.options for item in loaded_bf)


def test_merge_price_variants_modifier_conflicts_and_cross_cycle_drift(tmp_path):
    base_body = _clean_benitos_body()
    lunch_doc = _pub_doc_from_body(base_body, run_id='run-dp')

    # Pick one concrete item with modifier groups and mutate price + shared modifier group for Afternoon & Dinner
    target_item = next(it for it in lunch_doc['items'] if it.get('group_ids') and 'variants' not in it)
    tid = target_item['item_id']
    gid = target_item['group_ids'][0]
    cid = lunch_doc['modifier_groups'][gid]['choice_ids'][0]
    orig_price = target_item['price_cents']

    afternoon_doc = copy.deepcopy(lunch_doc)
    for it in afternoon_doc['items']:
        if it['item_id'] == tid:
            it['price_cents'] = orig_price + 300
    dinner_doc = copy.deepcopy(afternoon_doc)
    # Conflict on shared modifier choice price in Dinner only!
    dinner_doc['modifier_choices'][cid]['additive_price_cents'] += 100

    rec_lunch = {'slice_id': 'window:weekday_lunch', 'kind': 'window', 'label': 'Lunch', 'observed_at': '2026-12-21T17:45:00Z', 'complete': True}
    rec_aft = {'slice_id': 'window:weekday_afternoon', 'kind': 'window', 'label': 'Afternoon', 'observed_at': '2026-12-21T20:45:00Z', 'complete': True}
    rec_din = {'slice_id': 'window:weekday_dinner', 'kind': 'window', 'label': 'Dinner', 'observed_at': '2026-12-21T23:30:00Z', 'complete': True}

    merged = merge_chownow_slices(
        [(rec_lunch, lunch_doc), (rec_aft, afternoon_doc), (rec_din, dinner_doc)],
        primary_slice_id='window:weekday_lunch',
    )
    # Lunch ($orig) is primary; Afternoon & Dinner share ($orig + 300) -> collapsed into ONE secondary variant!
    matches = [it for it in merged['items'] if it['item_id'] == tid or it.get('canonical_source_item_id') == tid]
    assert len(matches) == 2
    by_price = {it['price_cents']: it for it in matches}
    assert by_price[orig_price]['item_id'] == tid
    variant = by_price[orig_price + 300]
    assert variant['daypart_variant'] is True
    assert variant['canonical_source_item_id'] == tid
    assert set(variant['observed_slices']) == {'window:weekday_afternoon', 'window:weekday_dinner'}
    assert len(merged['daypart_coverage']['price_variants']) == 1

    # Conflicting modifier choice/group was losslessly namespaced instead of overwriting Lunch!
    assert merged['modifier_choices'][cid]['additive_price_cents'] == lunch_doc['modifier_choices'][cid]['additive_price_cents']
    namespaced_cid = f'{cid}@window:weekday_dinner'
    assert namespaced_cid in merged['modifier_choices']
    assert merged['modifier_choices'][namespaced_cid]['additive_price_cents'] == lunch_doc['modifier_choices'][cid]['additive_price_cents'] + 100
    assert f'{gid}@window:weekday_dinner' in merged['modifier_groups']

    # Parses cleanly into option_groups_table AND loads BOTH daypart prices in menu_matcher without duplicate ID error!
    parsed = parse_publication(merged, verify_stage_metadata=False)
    parsed_path = tmp_path / 'variants.parsed.json'
    parsed_path.write_text(json.dumps(parsed), encoding='utf-8')
    loaded = load_menu(parsed_path, 'benitos-test', 'chownow')
    loaded_matches = [it for it in loaded if it.category.casefold() != 'most ordered' and (it.id == tid or it.attributes.get('canonical_source_item_id') == tid)]
    assert len(loaded_matches) == 2
    assert {it.price_cents for it in loaded_matches} == {orig_price, orig_price + 300}
    assert any(it.attributes.get('daypart_variant') is True for it in loaded_matches)

    # Cross-cycle (>48h) price change keeps fresher price and records price_drift_slices (no duplicate variant)
    rec_old = {'slice_id': 'live:lunch', 'kind': 'live', 'label': 'Old Lunch', 'observed_at': '2026-12-01T17:00:00Z', 'complete': True}
    rec_new = {'slice_id': 'live:dinner', 'kind': 'live', 'label': 'New Dinner', 'observed_at': '2026-12-21T23:00:00Z', 'complete': True}
    drifted = merge_chownow_slices([(rec_old, lunch_doc), (rec_new, afternoon_doc)], primary_slice_id='live:dinner')
    drifted_matches = [it for it in drifted['items'] if it['item_id'] == tid or it.get('canonical_source_item_id') == tid]
    assert len(drifted_matches) == 1
    assert drifted_matches[0]['price_cents'] == orig_price + 300
    assert drifted['daypart_coverage']['price_drift_slices'] == ['live:lunch']
    assert drifted['daypart_coverage']['price_variants'] == []


# ---------------------------------------------------------------------------
# 4. Picker Snapping & Browser Same-Tab Window Switching
# ---------------------------------------------------------------------------

def test_snap_picker_time_and_browser_slot_switching():
    assert snap_picker_time('1245', ['1200', '1230', '1300'], range_start_min=660, range_end_min=1320) == '1230'
    assert snap_picker_time('1245', ['1245', '1300']) == '1245'
    assert snap_picker_time('1245', ['1100', '1400'], tolerance_minutes=30) is None
    assert snap_picker_time('1100', ['1045', '1115'], range_start_min=660, range_end_min=1320) == '1115'

    # Test ChowNowBrowser.select_scheduled_slot + wait_for_native_cards with delayed React render
    bf_body = fixture('honolulu-direct-breakfast')
    dn_body = fixture('honolulu-direct-dinner')
    bf_cards = _cards_for_body(bf_body)
    dn_cards = _cards_for_body(dn_body)
    tomorrow = (datetime.now(ZoneInfo('Pacific/Honolulu')) + timedelta(days=1)).date()
    date_val = tomorrow.strftime('%Y%m%d')
    bf_token = date_val + '1000'
    bf_instant = local_time(bf_token, 'Pacific/Honolulu')
    bf_label = native_label(bf_instant)

    class FakeClient:
        def __init__(self):
            self.modal_open = False
            self.date_val = date_val
            self.time_val = '1730'
            self.when_label = 'Today at 5:30 PM'
            self.card_reads = 0
            self.clicks = []
            self.keys = []

        def evaluate(self, _tab, _expr, timeout=None):
            self.card_reads += 1
            # Simulate React briefly showing old Dinner cards on the first read after Update
            cards = dn_cards if (self.when_label == bf_label and self.card_reads < 6) else bf_cards
            return {
                'observedAt': datetime.now(timezone.utc).isoformat(),
                'url': HONOLULU_URL,
                'addressHeader': HONOLULU_TARGET.street,
                'pickup': True,
                'delivery': False,
                'closedNotice': False,
                'start': None,
                'when': self.when_label,
                'date': {'value': self.date_val, 'options': [{'value': date_val, 'label': 'Tomorrow'}]} if self.modal_open else None,
                'time': {'value': self.time_val, 'options': [{'value': '1000', 'label': '10:00 AM'}, {'value': '1730', 'label': '5:30 PM'}]} if self.modal_open else None,
                'cards': cards,
            }

        def click(self, _tab, selector):
            self.clicks.append(selector)
            if 'OpenFulfillmentTime' in selector:
                self.modal_open = True
            elif 'UpdateFulfillment' in selector:
                self.modal_open = False
                self.when_label = bf_label

        def press(self, _tab, key):
            self.keys.append(key)
            if key == 'ArrowUp':
                self.time_val = '1000'
            elif key == 'ArrowDown':
                self.time_val = '1730'

    fc = FakeClient()
    browser = ChowNowBrowser(fc, 'tab-1', storefront(HONOLULU_URL))
    identity = {**storefront(HONOLULU_URL), 'street': HONOLULU_TARGET.street, 'city': HONOLULU_TARGET.city, 'timezone': 'Pacific/Honolulu'}
    pickup = {'hours': [{'date': tomorrow.isoformat(), 'dow': 'thursday', 'ranges': [{'from': '09:30', 'to': '23:59', 'label': None}]}]}
    ctx = browser.select_scheduled_slot(
        identity=identity, pickup=pickup, source={'order_ahead': {'is_pickup_ahead_available': True}},
        token=date_val + '1015', range_start_min=9 * 60 + 30, range_end_min=23 * 60 + 59,
    )
    assert ctx['token'] == bf_token
    assert ctx['snapped'] is True
    settled = browser.wait_for_native_cards(bf_body, parse_menu(bf_body), expected_when=bf_label)
    assert len(settled['cards']) == len(bf_cards)


# ---------------------------------------------------------------------------
# 5. End-to-End capture() + metrics() Integration Tests
# ---------------------------------------------------------------------------

class StubTransport:
    proxy = {'host': 'test', 'port': 1}
    route_verified = True
    egress_evidence = {'verified': True}

    def __init__(self):
        self.opens = 0
        self.closes = 0

    def open_tab(self, *_):
        self.opens += 1
        return 'owned-tab'

    def close_tab(self, tab, *, strict):
        assert tab == 'owned-tab' and strict
        self.closes += 1


def test_capture_multi_daypart_sweep_in_one_session_and_metrics_verification(tmp_path, monkeypatch):
    monkeypatch.setattr(worker, 'preflight', lambda *_: True)
    bf_body = fixture('honolulu-direct-breakfast')
    dn_body = fixture('honolulu-direct-dinner')
    bf_cards = _cards_for_body(bf_body)
    dn_cards = _cards_for_body(dn_body)
    headers = {
        'Accept': 'application/json version=3.0;',
        'Content-Type': 'application/json; charset=UTF-8',
        'X-CN-App-Info': 'Direct-Web/5.217.1',
    }
    tz = ZoneInfo('Pacific/Honolulu')
    now_local = datetime.now(tz)
    hours = _make_7day_hours(now_local.date().isoformat(), {
        d: [{'from': '00:00', 'to': '00:30', 'label': None}, {'from': '09:30', 'to': '23:59', 'label': None}]
        for d in ('monday', 'tuesday', 'wednesday', 'thursday', 'friday', 'saturday', 'sunday')
    }, days=8)
    pickup_cap = {
        'is_available_now': True,
        'order_ahead': {'min_lead_time': 30, 'max_lead_time': None, 'precision': 15},
        'hours': hours,
    }
    rest_source = {'order_ahead': {'is_pickup_ahead_available': True}}
    identity = {**storefront(HONOLULU_URL), 'name': HONOLULU_TARGET.name, 'street': HONOLULU_TARGET.street,
                'city': HONOLULU_TARGET.city, 'state': 'HI', 'timezone': 'Pacific/Honolulu'}
    switched_tokens: list[str] = []

    # Initial capture runs at a scheduled future evening Dinner slot (18:30 Honolulu tomorrow),
    # completely independent of the host wall clock, and sweeps all remaining open windows in ONE tab!
    tomorrow = (now_local + timedelta(days=1)).date()
    dinner_token = tomorrow.strftime('%Y%m%d') + '1830'
    dinner_instant = local_time(dinner_token, 'Pacific/Honolulu')
    dinner_label = native_label(dinner_instant)

    class SweepingBrowser:
        def __init__(self, *_):
            self.last_packet = None
            self.last_restaurant = rest_source
            self.current_token = dinner_token
            self.current_when = dinner_label
            self.current_body = dn_body
            self.current_cards = dn_cards
            self.last_state = None

        def prepare(self, **_kwargs):
            return identity, headers, {
                'kind': 'scheduled', 'token': dinner_token, 'accepted_at': dinner_instant.isoformat(),
            }, pickup_cap

        def select_scheduled_slot(self, *, token, **_kwargs):
            switched_tokens.append(token)
            instant = local_time(token, 'Pacific/Honolulu')
            self.current_token = token
            self.current_when = native_label(instant)
            # 09:30..10:59 returns Breakfast (208 items), other times return Dinner (184 items)
            hhmm = int(token[8:10]) * 60 + int(token[10:12])
            if 9 * 60 + 30 <= hhmm < 11 * 60:
                self.current_body = bf_body
                self.current_cards = bf_cards
            else:
                self.current_body = dn_body
                self.current_cards = dn_cards
            return {'kind': 'scheduled', 'token': token, 'accepted_at': instant.isoformat(), 'snapped': False}

        def state(self):
            self.last_state = {
                'observedAt': worker.iso_now(),
                'url': HONOLULU_URL,
                'addressHeader': HONOLULU_TARGET.street,
                'pickup': True,
                'delivery': False,
                'closedNotice': False,
                'start': None,
                'date': None,
                'when': self.current_when,
                'cards': self.current_cards,
            }
            return self.last_state

        def wait_for_native_cards(self, _data, _graph, *, expected_when):
            st = self.state()
            assert st['when'] == expected_when
            return st

        def get(self, url, request_headers):
            assert url == api_url(identity, menu=True, token=self.current_token)
            self.last_packet = {
                'request': {'url': url, 'headers': request_headers},
                'body': json.dumps(self.current_body),
                'started_at': worker.iso_now(),
                'finished_at': worker.iso_now(),
            }
            return self.current_body

    monkeypatch.setattr(worker, 'ChowNowBrowser', SweepingBrowser)
    out = output_path(tmp_path, HONOLULU_TARGET, None)
    args = worker.parser().parse_args([
        HONOLULU_URL, '--output', str(out), '--street', HONOLULU_TARGET.street, '--city', HONOLULU_TARGET.city,
        '--timezone', 'Pacific/Honolulu', '--limit-items', '0',
    ])
    transport = StubTransport()
    assert worker.capture(args, client=transport) == 0
    # Entire multi-window sweep completed in ONE browser tab!
    assert transport.opens == 1 and transport.closes == 1
    assert len(switched_tokens) >= 3

    published = json.loads(out.read_text(encoding='utf-8'))
    assert len(published['items']) == 208
    assert published['coverage']['served_menu_complete'] is True
    assert published['coverage']['restaurant_complete'] is True
    assert published['daypart_coverage']['merged'] is True
    assert published['daypart_coverage']['unique_item_count'] == 208
    assert any('Breakfast' in c['name'] for c in published['categories'])

    # Structured DaypartAssessment sidecar emitted alongside output
    assess_file = worker.side(out, 'daypart-assessment')
    assert assess_file.exists()
    assess_doc = json.loads(assess_file.read_text(encoding='utf-8'))
    assert assess_doc['provider'] == 'chownow'
    assert assess_doc['verdict'] == 'confirmed_dayparting'
    assert 'Breakfast | Only 9AM - 11AM' in assess_doc['daypart_categories']

    # orchestrate_chownow_harvests.metrics() accepts and verifies merged publication
    m = metrics(out, HONOLULU_TARGET, requested=None)
    assert m['accepted'] is True
    assert m['menu_complete'] is True
    assert m['restaurant_complete'] is True
    assert m['successful'] == 208
    assert m['daypart_slices'] >= 2

    # Tampering restaurant_complete in output without matching ledger fails verification!
    ledger_doc = read_ledger(ledger_path(out))
    ledger_doc['probe_state']['restaurant_complete'] = False
    ledger_path(out).write_text(json.dumps(ledger_doc), encoding='utf-8')
    tampered = metrics(out, HONOLULU_TARGET, requested=None)
    assert tampered['accepted'] is False and tampered['state'] == 'damaged'


def test_capture_short_circuits_with_fresh_tier_a_paired_proof(tmp_path, monkeypatch):
    monkeypatch.setattr(worker, 'preflight', lambda *_: True)
    body = _clean_benitos_body()
    cards = _cards_for_body(body)
    headers = fixture('menu-marketplace')['request_headers']
    now_detroit = datetime.now(ZoneInfo('America/Detroit'))
    hours = _make_7day_hours(now_detroit.date().isoformat(), {
        d: [{'from': '11:00', 'to': '23:00', 'label': None}]
        for d in ('monday', 'tuesday', 'wednesday', 'thursday', 'friday', 'saturday', 'sunday')
    })
    pickup_cap = {'is_available_now': True, 'order_ahead': {'min_lead_time': 30, 'max_lead_time': None, 'precision': 15}, 'hours': hours}
    identity = {**storefront(BENITOS_URL), 'name': BENITOS_TARGET.name, 'street': BENITOS_TARGET.street,
                'city': BENITOS_TARGET.city, 'state': 'MI', 'timezone': 'America/Detroit'}

    # Write fresh Tier-A Uber Eats no_dayparting assessment for paired slug
    ms_root = tmp_path / 'menu-scraping'
    ue_dir = ms_root / 'benitos_pizza' / 'menus' / 'pickup'
    ue_dir.mkdir(parents=True)
    (ue_dir / 'ubereats-daypart-assessment.json').write_text(json.dumps({
        'provider': 'ubereats', 'verdict': 'no_dayparting', 'tier': 'A',
        'observed_at': format_utc(datetime.now(timezone.utc) - timedelta(days=2)),
        'reasons': ['ubereats_single_menu_in_weekly_hours'],
    }), encoding='utf-8')

    slot_switches = []

    class SingleMenuBrowser:
        def __init__(self, *_):
            self.last_packet = None
            self.last_restaurant = {'order_ahead': {'is_pickup_ahead_available': True}}
            self.last_state = None

        def prepare(self, **_kwargs):
            return identity, headers, {'kind': 'asap', 'token': None}, pickup_cap

        def select_scheduled_slot(self, **kwargs):
            slot_switches.append(kwargs)
            raise AssertionError('Should not switch slots when Tier-A paired proof short-circuits!')

        def state(self):
            self.last_state = {
                'observedAt': worker.iso_now(), 'url': BENITOS_URL, 'addressHeader': BENITOS_TARGET.street,
                'pickup': True, 'delivery': False, 'closedNotice': False, 'start': None, 'date': None,
                'when': 'ASAP (20-30 mins)', 'cards': cards,
            }
            return self.last_state

        def get(self, url, request_headers):
            self.last_packet = {
                'request': {'url': url, 'headers': request_headers},
                'body': json.dumps(body),
                'started_at': worker.iso_now(), 'finished_at': worker.iso_now(),
            }
            return body

    monkeypatch.setattr(worker, 'ChowNowBrowser', SingleMenuBrowser)
    out = output_path(tmp_path, BENITOS_TARGET, None)
    args = worker.parser().parse_args([
        BENITOS_URL, '--output', str(out), '--street', BENITOS_TARGET.street, '--city', BENITOS_TARGET.city,
        '--limit-items', '0', '--restaurant-slug', 'benitos_pizza', '--menu-scraping-root', str(ms_root),
    ])
    assert worker.capture(args, client=StubTransport()) == 0
    assert slot_switches == []
    attempt = json.loads(worker.side(out, 'attempt').read_text(encoding='utf-8'))
    assert attempt['daypart_sweep']['action'] == 'skip_proven_no_dayparting'
    assert attempt['daypart_sweep']['proof_providers'] == ['ubereats']
    m = metrics(out, BENITOS_TARGET, requested=None)
    assert m['accepted'] is True and m['menu_complete'] is True and m['restaurant_complete'] is True


def test_capture_single_menu_caches_no_dayparting_and_handles_no_order_ahead(tmp_path, monkeypatch):
    monkeypatch.setattr(worker, 'preflight', lambda *_: True)
    body = _clean_benitos_body()
    cards = _cards_for_body(body)
    headers = fixture('menu-marketplace')['request_headers']
    now_detroit = datetime.now(ZoneInfo('America/Detroit'))
    hours = _make_7day_hours(now_detroit.date().isoformat(), {
        d: [{'from': '11:00', 'to': '22:00', 'label': None}]
        for d in ('monday', 'tuesday', 'wednesday', 'thursday', 'friday', 'saturday', 'sunday')
    }, days=8)
    identity = {**storefront(BENITOS_URL), 'name': BENITOS_TARGET.name, 'street': BENITOS_TARGET.street,
                'city': BENITOS_TARGET.city, 'state': 'MI', 'timezone': 'America/Detroit'}

    # Part A: Single-menu store WITH order_ahead -> Run 1 sweeps & proves no_dayparting; Run 2 hits cache with 0 switches!
    switches: list[str] = []

    class SameMenuBrowser:
        def __init__(self, *_):
            self.last_packet = None
            self.last_restaurant = {'order_ahead': {'is_pickup_ahead_available': True}}
            self.token = None
            self.when = 'ASAP (15-25 mins)'
            self.last_state = None

        def prepare(self, **_kwargs):
            return identity, headers, {'kind': 'asap', 'token': None}, {
                'is_available_now': True, 'order_ahead': {'min_lead_time': 30, 'max_lead_time': None, 'precision': 15}, 'hours': hours,
            }

        def select_scheduled_slot(self, *, token, **_kwargs):
            switches.append(token)
            instant = local_time(token, 'America/Detroit')
            self.token = token
            self.when = native_label(instant)
            return {'kind': 'scheduled', 'token': token, 'accepted_at': instant.isoformat(), 'snapped': False}

        def state(self):
            self.last_state = {
                'observedAt': worker.iso_now(), 'url': BENITOS_URL, 'addressHeader': BENITOS_TARGET.street,
                'pickup': True, 'delivery': False, 'closedNotice': False, 'start': None, 'date': None,
                'when': self.when, 'cards': cards,
            }
            return self.last_state

        def wait_for_native_cards(self, _d, _g, *, expected_when):
            return self.state()

        def get(self, url, request_headers):
            self.last_packet = {
                'request': {'url': url, 'headers': request_headers}, 'body': json.dumps(body),
                'started_at': worker.iso_now(), 'finished_at': worker.iso_now(),
            }
            return body

    monkeypatch.setattr(worker, 'ChowNowBrowser', SameMenuBrowser)
    out = output_path(tmp_path / 'cached', BENITOS_TARGET, None)
    cmd = [BENITOS_URL, '--output', str(out), '--street', BENITOS_TARGET.street, '--city', BENITOS_TARGET.city, '--limit-items', '0']
    assert worker.capture(worker.parser().parse_args(cmd), client=StubTransport()) == 0
    first_switches = len(switches)
    assert first_switches >= 2
    assess1 = json.loads(worker.side(out, 'daypart-assessment').read_text(encoding='utf-8'))
    assert assess1['verdict'] == 'no_dayparting'

    # Run 2 hits fresh_probe_cached -> ZERO additional slot switches!
    assert worker.capture(worker.parser().parse_args(cmd), client=StubTransport()) == 0
    assert len(switches) == first_switches
    attempt2 = json.loads(worker.side(out, 'attempt').read_text(encoding='utf-8'))
    assert attempt2['daypart_sweep']['action'] == 'fresh_probe_cached'
    assert metrics(out, BENITOS_TARGET, requested=None)['restaurant_complete'] is True

    # Part B: Store WITHOUT order_ahead (order_ahead: null) -> skips sweep gracefully, keeps restaurant_complete=False
    class NoOrderAheadBrowser(SameMenuBrowser):
        def __init__(self, *a):
            super().__init__(*a)
            self.last_restaurant = {'order_ahead': None}

        def prepare(self, **_kwargs):
            return identity, headers, {'kind': 'asap', 'token': None}, {
                'is_available_now': True, 'order_ahead': None, 'hours': hours,
            }

        def select_scheduled_slot(self, **kwargs):
            raise AssertionError('Should not attempt scheduled sweep when order_ahead is unavailable')

    monkeypatch.setattr(worker, 'ChowNowBrowser', NoOrderAheadBrowser)
    out_no_oa = output_path(tmp_path / 'no_oa', BENITOS_TARGET, None)
    cmd_no_oa = [BENITOS_URL, '--output', str(out_no_oa), '--street', BENITOS_TARGET.street, '--city', BENITOS_TARGET.city, '--limit-items', '0']
    assert worker.capture(worker.parser().parse_args(cmd_no_oa), client=StubTransport()) == 0
    m_no_oa = metrics(out_no_oa, BENITOS_TARGET, requested=None)
    assert m_no_oa['accepted'] is True and m_no_oa['menu_complete'] is True and m_no_oa['restaurant_complete'] is False
    attempt_no_oa = json.loads(worker.side(out_no_oa, 'attempt').read_text(encoding='utf-8'))
    assert attempt_no_oa['daypart_sweep']['action'] == 'skip_order_ahead_unavailable'
    assert json.loads(worker.side(out_no_oa, 'daypart-assessment').read_text(encoding='utf-8'))['verdict'] == 'unknown'


def test_picker_unavailable_window_does_not_abort_sweep_and_orchestrator_options(tmp_path, monkeypatch):
    import argparse
    import orchestrate_chownow_harvests as orch
    from chownow_contract import ChowNowError

    monkeypatch.setattr(worker, 'preflight', lambda *_: True)
    bf_body = fixture('honolulu-direct-breakfast')
    dn_body = fixture('honolulu-direct-dinner')
    bf_cards = _cards_for_body(bf_body)
    dn_cards = _cards_for_body(dn_body)
    headers = {
        'Accept': 'application/json version=3.0;',
        'Content-Type': 'application/json; charset=UTF-8',
        'X-CN-App-Info': 'Direct-Web/5.217.1',
    }
    now_local = datetime.now(ZoneInfo('Pacific/Honolulu'))
    hours = _make_7day_hours(now_local.date().isoformat(), {
        d: [{'from': '09:30', 'to': '23:59', 'label': None}]
        for d in ('monday', 'tuesday', 'wednesday', 'thursday', 'friday', 'saturday', 'sunday')
    }, days=8)
    tomorrow = (now_local + timedelta(days=1)).date()
    # Closed store right now (is_available_now=False), order_ahead provides tomorrow 18:30 initial slot
    init_token = tomorrow.strftime('%Y%m%d') + '1830'
    init_instant = local_time(init_token, 'Pacific/Honolulu')
    identity = {**storefront(HONOLULU_URL), 'name': HONOLULU_TARGET.name, 'street': HONOLULU_TARGET.street,
                'city': HONOLULU_TARGET.city, 'state': 'HI', 'timezone': 'Pacific/Honolulu'}
    rejected_once = False

    class PartialPickerBrowser:
        def __init__(self, *_):
            self.last_packet = None
            self.last_restaurant = {'order_ahead': {'is_pickup_ahead_available': True}}
            self.token = init_token
            self.when = native_label(init_instant)
            self.body = dn_body
            self.cards = dn_cards
            self.last_state = None

        def prepare(self, **_kwargs):
            return identity, headers, {'kind': 'scheduled', 'token': init_token, 'accepted_at': init_instant.isoformat()}, {
                'is_available_now': False,
                'order_ahead': {'min_lead_time': 30, 'max_lead_time': None, 'precision': 15},
                'hours': hours,
            }

        def select_scheduled_slot(self, *, token, **_kwargs):
            nonlocal rejected_once
            hhmm = int(token[8:10]) * 60 + int(token[10:12])
            if not rejected_once and hhmm >= 20 * 60:
                rejected_once = True
                raise ChowNowError('pickup_time_unavailable', 'late-night slot unavailable in picker')
            instant = local_time(token, 'Pacific/Honolulu')
            self.token = token
            self.when = native_label(instant)
            if 9 * 60 + 30 <= hhmm < 11 * 60:
                self.body, self.cards = bf_body, bf_cards
            else:
                self.body, self.cards = dn_body, dn_cards
            return {'kind': 'scheduled', 'token': token, 'accepted_at': instant.isoformat(), 'snapped': False}

        def state(self):
            self.last_state = {
                'observedAt': worker.iso_now(), 'url': HONOLULU_URL, 'addressHeader': HONOLULU_TARGET.street,
                'pickup': True, 'delivery': False, 'closedNotice': False, 'start': None, 'date': None,
                'when': self.when, 'cards': self.cards,
            }
            return self.last_state

        def wait_for_native_cards(self, _d, _g, *, expected_when):
            return self.state()

        def get(self, url, request_headers):
            self.last_packet = {
                'request': {'url': url, 'headers': request_headers}, 'body': json.dumps(self.body),
                'started_at': worker.iso_now(), 'finished_at': worker.iso_now(),
            }
            return self.body

    monkeypatch.setattr(worker, 'ChowNowBrowser', PartialPickerBrowser)
    out = output_path(tmp_path, HONOLULU_TARGET, None)
    args = worker.parser().parse_args([
        HONOLULU_URL, '--output', str(out), '--street', HONOLULU_TARGET.street, '--city', HONOLULU_TARGET.city,
        '--timezone', 'Pacific/Honolulu', '--limit-items', '0',
    ])
    assert worker.capture(args, client=StubTransport()) == 0
    published = json.loads(out.read_text(encoding='utf-8'))
    assert len(published['items']) == 208
    # Because one window was unavailable in picker, restaurant_complete stays honestly False!
    assert published['coverage']['served_menu_complete'] is True
    assert published['coverage']['restaurant_complete'] is False
    attempt = json.loads(worker.side(out, 'attempt').read_text(encoding='utf-8'))
    assert len(attempt['daypart_sweep']['picker_unavailable']) == 1
    assert metrics(out, HONOLULU_TARGET, requested=None)['accepted'] is True

    # Orchestrator options & target slug discovery
    p = argparse.ArgumentParser()
    orch.add_options(p)
    parsed_opts = p.parse_args(['--chownow-sweep-dayparts'])
    assert parsed_opts.chownow_sweep_dayparts is True
    manifest = tmp_path / 'targets.json'
    manifest.write_text(json.dumps({'provider': 'chownow', 'targets': [{
        'name': BENITOS_TARGET.name, 'city': BENITOS_TARGET.city, 'street': BENITOS_TARGET.street,
        'ordering_url': BENITOS_URL, 'restaurant_slug': 'benitos_pizza',
    }]}), encoding='utf-8')
    discovered = orch.discover(manifest)
    assert len(discovered) == 1 and discovered[0].restaurant_slug == 'benitos_pizza'

