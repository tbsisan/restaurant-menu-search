"""Offline unit & integration tests for HungerRush daypart assessment, slice ledger, and lossless merging."""
from __future__ import annotations

from copy import deepcopy
from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from bs4 import BeautifulSoup

from hungerrush_browser import HungerRushBrowser
from hungerrush_capture_storage import (
    STORAGE_VERSION,
    TABLE_KEY,
    VERSION_KEY,
    compact_hungerrush_document,
    expand_hungerrush_document,
    now,
    validate_publication,
)
from hungerrush_contract import HungerRushError, context, detail_task
from hungerrush_data import parse_category, parse_shell
from hungerrush_daypart import (
    assess_hungerrush_dayparting,
    hungerrush_assessment_path,
    hungerrush_daypart_scope,
    merge_hungerrush_slices,
    upsert_hungerrush_slice,
)
from hungerrush_harvest_metrics import harvest_metrics
from hungerrush_harvest_targets import HungerRushTarget
from menu_capture_control import Pacing
from menu_capture_storage import atomic_json
from menu_daypart_merge import ledger_path, load_active_slice_documents, read_ledger
from menu_daypart_policy import DEFAULT_POLICY, RecheckPolicy, format_utc
from menu_matcher.adapters import load_menu
from parse_hungerrush_menu import parse_hungerrush_packets, parse_hungerrush_publication
from scrape_hungerrush_menu import parser as scraper_parser, scrape
from test_hungerrush_worker import Client, F

FIXTURES_ROOT = F.parent


def _make_shell_with_categories(
    base_html: str,
    extra_links_html: str = '',
    remove_names: tuple[str, ...] = (),
    *,
    open_store: bool = False,
) -> str:
    soup = BeautifulSoup(base_html, 'html.parser')
    if open_store:
        for el in soup.select('#storeClosedPlaceholder, #storeClosed'):
            el.decompose()
    for rem in remove_names:
        for el in soup.select(f'[data-endpoint]'):
            if f'Name={rem}' in (el.get('data-endpoint') or '') or el.get_text(' ', strip=True).casefold() == rem.casefold():
                el.decompose()
    if extra_links_html:
        frag = BeautifulSoup(extra_links_html, 'html.parser')
        anchor = soup.select_one('[data-endpoint]')
        assert anchor is not None and anchor.parent is not None
        anchor.parent.append(frag)
    return str(soup)


def _clone_category_packet(src_fixture: str, *, target_url: str, price_override: dict[str, str] | None = None) -> dict:
    pkt = json.loads((F / f'{src_fixture}-source.json').read_text())
    pkt['url'] = pkt['requested_url'] = target_url
    if price_override:
        soup = BeautifulSoup(pkt['body'], 'html.parser')
        for iid, new_price in price_override.items():
            tile = soup.select_one(f'[data-item-id="{iid}"]')
            if tile is not None:
                pnode = tile.select_one('.itemPrice')
                if pnode is not None:
                    pnode.string = new_price
        pkt['body'] = str(soup)
    return pkt


def _clone_detail_packet(
    cat_pkt: dict,
    identity: dict,
    item_id: str,
    url: str,
    *,
    template_fixture: str,
    base_id: str,
    size_price_replace: tuple[str, str] | None = None,
) -> dict:
    rows = parse_category(cat_pkt, identity, cat_pkt['requested_url'])['items']
    item = next(i for i in rows if i['item_id'] == item_id)
    pkt = json.loads((F / f'{template_fixture}.json').read_text())
    body = json.loads(pkt['body'])
    body['html'] = body['html'].replace(base_id, item_id)
    if size_price_replace is not None:
        body['html'] = body['html'].replace(size_price_replace[0], size_price_replace[1])
    body['title'] = 'Customize ' + item['name']
    pkt['body'] = json.dumps(body)
    pkt['url'] = pkt['requested_url'] = url
    return pkt


class DaypartScenarioBrowser:
    """Configurable synthetic browser backed by real BC's Pizza fixture payloads."""

    shell_html: str = ''
    category_map: dict[str, dict] = {}
    detail_templates: dict[str, tuple[str, str, str, tuple[str, str] | None]] = {}
    calls: list[tuple[str, str | None]] = []
    fail_detail: Exception | None = None

    def __init__(self, client, tab, save, pacing):
        self.client = client
        self.save = save
        self.identity = None

    def state(self):
        return {'html': self.shell_html, 'url': 'https://bcpizza.hungerrush.com/Order/Menu/1'}

    checked_state = state

    def prepare(self, requested=None):
        if requested not in (None, 'asap'):
            raise HungerRushError('unsupported_scheduled_pickup')
        s = self.state()
        self.identity = parse_shell(s['html'], s['url'])['identity']
        return {
            'identity': self.identity,
            'context': context(self.identity, requested_time=requested),
            'native': s,
        }

    def detail_url(self, item):
        return 'https://bcpizza.hungerrush.com/Order/Item?Id=1&ItemId=' + item['item_id']

    def get(self, url, kind, item_id=None):
        type(self).calls.append((kind, item_id if kind == 'detail' else url))
        if kind == 'detail' and type(self).fail_detail is not None:
            raise type(self).fail_detail
        if kind == 'category':
            pkt = deepcopy(self.category_map[url])
        else:
            cat_url, tmpl, base_id, price_rep = self.detail_templates[item_id]
            pkt = _clone_detail_packet(
                self.category_map[cat_url],
                self.identity,
                item_id,
                url,
                template_fixture=tmpl,
                base_id=base_id,
                size_price_replace=price_rep,
            )
        pkt.update(method='GET', credentials_mode='same-origin', started_at=now(), finished_at=now())
        return pkt, self.save('synthetic-' + kind, pkt)


class HungerRushDaypartTests(unittest.TestCase):
    def setUp(self):
        DaypartScenarioBrowser.calls = []
        DaypartScenarioBrowser.fail_detail = None

    def test_real_saved_shells_and_js_bundle_daypart_facts(self):
        # 1. BC's Pizza (REAL Tuesday-closed store fixture): still renders all 11 food categories + checkout-only future notice.
        bc_html = (F / 'carryout.html').read_text()
        bc_shell = parse_shell(bc_html, 'https://bcpizza.hungerrush.com/Order/Menu/1')
        self.assertTrue(bc_shell['store_status']['is_closed'])
        self.assertIn('closed on Tuesdays', bc_shell['store_status']['banner_text'])
        self.assertTrue(bc_shell['store_status']['hours_endpoint_observed'])
        self.assertTrue(bc_shell['store_status']['future_order_checkout_only'])
        self.assertEqual(len(bc_shell['category_schedule_hints']), len(bc_shell['categories']))
        bc_assess = assess_hungerrush_dayparting(
            category_labels=[c['label'] for c in bc_shell['categories']],
            category_schedule_hints=bc_shell['category_schedule_hints'],
            store_status=bc_shell['store_status'],
            featured_deals=bc_shell['featured_deals'],
        )
        self.assertEqual(bc_assess.provider, 'hungerrush')
        self.assertEqual(bc_assess.tier, 'B')
        self.assertEqual(bc_assess.verdict, 'unknown')
        self.assertIn('hungerrush_no_category_schedule_schema', bc_assess.reasons)
        self.assertIn('hungerrush_scheduled_pickup_checkout_only', bc_assess.reasons)
        self.assertIn('hungerrush_observed_while_closed', bc_assess.reasons)

        # Open shell (without #storeClosedPlaceholder, matching open Papa Romano's shell): is_closed=False
        open_shell = parse_shell(_make_shell_with_categories(bc_html, open_store=True), 'https://bcpizza.hungerrush.com/Order/Menu/1')
        self.assertFalse(open_shell['store_status']['is_closed'])
        self.assertFalse(open_shell['store_status']['future_order_checkout_only'])
        open_assess = assess_hungerrush_dayparting(
            category_labels=[c['label'] for c in open_shell['categories']],
            category_schedule_hints=open_shell['category_schedule_hints'],
            store_status=open_shell['store_status'],
        )
        self.assertNotIn('hungerrush_observed_while_closed', open_assess.reasons)

        # 2. Sammy's Pizza (REAL closed store fixture): store_status closed + checkout-only future notice + featured deal hint.
        s7 = json.loads((FIXTURES_ROOT / 'hungerrush-multistore-v1/store7-shell.json').read_text())
        sammy_shell = parse_shell(s7['html'], s7['url'])
        self.assertTrue(sammy_shell['store_status']['is_closed'])
        self.assertEqual(sammy_shell['store_status']['opens_in_text'], 'Will open in 34 minutes, 9 seconds')
        self.assertTrue(sammy_shell['store_status']['future_order_checkout_only'])
        self.assertTrue(sammy_shell['store_status']['hours_endpoint_observed'])
        # All 10 food categories + Menu root remain present even while store is closed!
        self.assertEqual(len([c for c in sammy_shell['categories'] if 'Name=' in c['url']]), 10)
        lunch_deal = next((d for d in sammy_shell['featured_deals'] if d['deal_id'] == '57'), None)
        self.assertIsNotNone(lunch_deal)
        self.assertEqual(lunch_deal['title'], 'Lunch Cheese Bread')
        self.assertTrue(lunch_deal['daypart_label'])
        self.assertEqual(lunch_deal['price_text'], '$6.00')
        sammy_assess = assess_hungerrush_dayparting(
            category_labels=[c['label'] for c in sammy_shell['categories']],
            category_schedule_hints=sammy_shell['category_schedule_hints'],
            store_status=sammy_shell['store_status'],
            featured_deals=sammy_shell['featured_deals'],
        )
        self.assertEqual(sammy_assess.tier, 'B')
        self.assertEqual(sammy_assess.verdict, 'unknown')
        self.assertIn('hungerrush_observed_while_closed', sammy_assess.reasons)
        self.assertTrue(any(h.get('kind') == 'featured_deal' and h.get('title') == 'Lunch Cheese Bread' for h in sammy_assess.windows_hint))

        # 3. Verify packet reparse mode preserves store_status & daypart_assessment.
        fs = FIXTURES_ROOT / 'hungerrush-sammy-v1'
        s_proof = json.loads((fs / 'setup.json').read_text())
        s_cat = json.loads((fs / 'category.json').read_text())
        reparsed = parse_hungerrush_packets(
            s_proof['native']['html'],
            s_proof['native']['url'],
            {s_cat['requested_url']: s_cat},
        )
        self.assertIn('store_status', reparsed)
        self.assertEqual(reparsed['daypart_assessment']['provider'], 'hungerrush')
        self.assertEqual(reparsed['daypart_assessment']['tier'], 'B')

        # 4. Verify JS bundle facts & scheduled pickup rejection in HungerRushBrowser.
        bundle = json.loads((FIXTURES_ROOT / 'hungerrush-live-source-v3/source-bundle.json').read_text())['body']
        self.assertIn("Order/Hours", bundle)
        self.assertIn("#futureDate", bundle)
        self.assertIn("#preorderDates", bundle)
        browser = HungerRushBrowser(Client(), 'tab', lambda *a: None, Pacing({'request': 0}))
        with self.assertRaises(HungerRushError) as err:
            browser.prepare('2026-12-22T17:00:00-05:00')
        self.assertEqual(err.exception.code, 'unsupported_scheduled_pickup')

    def test_disabled_and_time_labeled_categories_never_skipped_and_confirm_dayparting(self):
        base_html = (F / 'carryout.html').read_text()
        lunch_url = 'https://bcpizza.hungerrush.com/order/items/1?Name=Lunch%20Specials'
        pizza_url = 'https://bcpizza.hungerrush.com/order/items/1?Name=Pizza'
        shell_html = _make_shell_with_categories(
            base_html,
            extra_links_html=(
                '<li class="ui-state-disabled">'
                '<a href="#lunchspecials" title="Lunch Specials 11am - 3pm" aria-disabled="true" '
                'data-endpoint="/order/items/1?Name=Lunch Specials">Lunch Specials (11am - 3pm)</a>'
                '</li>'
            ),
            remove_names=(
                'Breadsticks', 'Wings / Pizza Rolls', 'Pizza Slices', 'Subs',
                'Salads', 'Beverages', 'Wings', 'Desserts', 'Palzone', 'Side Items',
            ),
            open_store=True,
        )
        parsed_shell = parse_shell(shell_html, 'https://bcpizza.hungerrush.com/Order/Menu/1')
        hint = next(h for h in parsed_shell['category_schedule_hints'] if h['url'] == lunch_url)
        self.assertTrue(hint['disabled_hint'])
        self.assertTrue(hint['daypart_label'])
        self.assertEqual(hint['time_hint'], '11am - 3pm')

        DaypartScenarioBrowser.shell_html = shell_html
        DaypartScenarioBrowser.category_map = {
            pizza_url: _clone_category_packet('pizza', target_url=pizza_url),
            lunch_url: _clone_category_packet('salads', target_url=lunch_url),
        }
        DaypartScenarioBrowser.detail_templates = {
            **{f'i{n}': (pizza_url, 'create-your-own-source', 'i1', None) for n in range(1, 8)},
            **{f'i{n}': (lunch_url, 'tossed-salad-source', 'i25', None) for n in range(25, 31)},
        }

        with TemporaryDirectory() as d:
            out = Path(d) / 'pickup' / 'bcpizza.json'
            args = scraper_parser().parse_args([
                'https://bcpizza.hungerrush.com/Order/Menu/1', str(out),
                '--detail-limit', '0', '--proxy-kind', 'static',
                '--request-delay', '0', '0', '--retry-delay', '0', '0',
            ])
            v = scrape(args, Client(), browser_class=DaypartScenarioBrowser)
            # Disabled Lunch Specials category was NOT skipped!
            self.assertIn(lunch_url, v['category_scope'])
            self.assertEqual(len(v['result']), 13)
            self.assertTrue(v['complete'])
            assess = v['daypart_assessment']
            self.assertEqual(assess['verdict'], 'confirmed_dayparting')
            self.assertEqual(assess['tier'], 'B')
            self.assertTrue(any(r.startswith('hungerrush_daypart_category_names:') for r in assess['reasons']))
            self.assertTrue(any(r.startswith('hungerrush_category_time_hints:') for r in assess['reasons']))
            self.assertTrue(any(r.startswith('hungerrush_disabled_categories_when_open:') for r in assess['reasons']))
            self.assertTrue(hungerrush_assessment_path(out).exists())
            validate_publication(json.loads(out.read_text()), output=out)

    def test_multi_pass_lunch_to_dinner_lossless_merge_reuses_units_and_roundtrips_menu_matcher(self):
        base_html = (F / 'carryout.html').read_text()
        pizza_url = 'https://bcpizza.hungerrush.com/order/items/1?Name=Pizza'
        lunch_url = 'https://bcpizza.hungerrush.com/order/items/1?Name=Lunch%20Specials'
        dinner_url = 'https://bcpizza.hungerrush.com/order/items/1?Name=Dinner%20Specials'
        drop_others = (
            'Breadsticks', 'Wings / Pizza Rolls', 'Pizza Slices', 'Subs',
            'Salads', 'Beverages', 'Wings', 'Desserts', 'Palzone', 'Side Items',
        )

        # Pass 1 (Lunch): Pizza (7) + Lunch Specials (6) = 13 items
        lunch_shell = _make_shell_with_categories(
            base_html,
            extra_links_html='<li><a href="#lunchspecials" title="Lunch Specials" data-endpoint="/order/items/1?Name=Lunch Specials">Lunch Specials</a></li>',
            remove_names=drop_others,
        )
        # Pass 2 (Dinner): Lunch Specials removed server-side, Dinner Specials (9) added alongside Pizza (7) = 16 items
        dinner_shell = _make_shell_with_categories(
            base_html,
            extra_links_html='<li><a href="#dinnerspecials" title="Dinner Specials" data-endpoint="/order/items/1?Name=Dinner Specials">Dinner Specials</a></li>',
            remove_names=drop_others,
        )

        pizza_pkt = _clone_category_packet('pizza', target_url=pizza_url)
        lunch_pkt = _clone_category_packet('salads', target_url=lunch_url)
        dinner_pkt = _clone_category_packet('beverages', target_url=dinner_url)
        bev_ids = [r['item_id'] for r in parse_category(dinner_pkt, parse_shell(dinner_shell, 'https://bcpizza.hungerrush.com/Order/Menu/1')['identity'], dinner_url)['items']]

        with TemporaryDirectory() as d:
            out = Path(d) / 'pickup' / 'bcpizza.json'
            target = HungerRushTarget('BC Pizza', 'Lincoln Park', 'https://bcpizza.hungerrush.com/Order/Menu/1')

            # Run Pass 1 (live:lunch)
            DaypartScenarioBrowser.shell_html = lunch_shell
            DaypartScenarioBrowser.category_map = {pizza_url: pizza_pkt, lunch_url: lunch_pkt}
            DaypartScenarioBrowser.detail_templates = {
                **{f'i{n}': (pizza_url, 'create-your-own-source', 'i1', None) for n in range(1, 8)},
                **{f'i{n}': (lunch_url, 'tossed-salad-source', 'i25', None) for n in range(25, 31)},
            }
            args_lunch = scraper_parser().parse_args([
                target.ordering_url, str(out),
                '--daypart-slice', 'live:lunch',
                '--detail-limit', '0', '--proxy-kind', 'static',
                '--request-delay', '0', '0', '--retry-delay', '0', '0',
            ])
            v1 = scrape(args_lunch, Client(), browser_class=DaypartScenarioBrowser)
            self.assertEqual(len(v1['result']), 13)
            self.assertFalse(v1['daypart_coverage']['merged'])
            self.assertEqual(v1['daypart_coverage']['slice_count'], 1)
            validate_publication(v1, output=out)

            # Run Pass 2 (live:dinner) — Pizza detail units MUST be reused without re-fetching!
            DaypartScenarioBrowser.calls = []
            DaypartScenarioBrowser.shell_html = dinner_shell
            DaypartScenarioBrowser.category_map = {pizza_url: pizza_pkt, dinner_url: dinner_pkt}
            DaypartScenarioBrowser.detail_templates = {
                **{f'i{n}': (pizza_url, 'create-your-own-source', 'i1', None) for n in range(1, 8)},
                **{iid: (dinner_url, 'water-source', 'i36', None) for iid in bev_ids},
            }
            args_dinner = scraper_parser().parse_args([
                target.ordering_url, str(out),
                '--daypart-slice', 'live:dinner',
                '--detail-limit', '0', '--proxy-kind', 'static',
                '--request-delay', '0', '0', '--retry-delay', '0', '0',
            ])
            v2 = scrape(args_dinner, Client(), browser_class=DaypartScenarioBrowser)
            fetched_detail_ids = {iid for kind, iid in DaypartScenarioBrowser.calls if kind == 'detail'}
            # Zero Pizza items (i1..i7) were re-fetched in Pass 2!
            self.assertTrue(fetched_detail_ids.isdisjoint({f'i{n}' for n in range(1, 8)}))
            self.assertEqual(fetched_detail_ids, set(bev_ids))

            # Merged publication preserves ALL 3 categories and ALL 22 unique items + ALL 22 units!
            self.assertEqual(set(v2['category_scope']), {pizza_url, lunch_url, dinner_url})
            self.assertEqual(len(v2['result']), 22)
            self.assertEqual(len(v2['units']), 22)
            self.assertTrue(v2['complete'])
            self.assertEqual(v2['status'], 'complete')
            cov = v2['daypart_coverage']
            self.assertTrue(cov['merged'])
            self.assertEqual(cov['slice_count'], 2)
            self.assertTrue(cov['all_slices_complete'])
            self.assertEqual(cov['unique_item_count'], 22)

            # Shared Pizza items show BOTH slices; Lunch-only shows live:lunch; Dinner-only shows live:dinner.
            by_iid = {r['item_id']: r for r in v2['result']}
            self.assertEqual(set(by_iid['i1']['observed_slices']), {'live:lunch', 'live:dinner'})
            self.assertEqual(by_iid['i25']['observed_slices'], ['live:lunch'])
            self.assertEqual(by_iid['i36']['observed_slices'], ['live:dinner'])

            # Daypart assessment confirms dayparting & detects cross-slice category drift!
            assess = v2['daypart_assessment']
            self.assertEqual(assess['verdict'], 'confirmed_dayparting')
            self.assertEqual(assess['tier'], 'B')
            self.assertTrue(any(r.startswith('hungerrush_slice_category_drift:') for r in assess['reasons']))

            # Ledger is schema-compatible with shared menu_daypart_merge.read_ledger!
            led = read_ledger(ledger_path(out), scope=hungerrush_daypart_scope(v2['context']['identity']))
            self.assertIsNotNone(led)
            self.assertEqual(set(led['slices']), {'live:lunch', 'live:dinner'})

            # On-disk publication is compacted with option_groups_table and validates strictly!
            disk_pub = json.loads(out.read_text())
            self.assertEqual(disk_pub[VERSION_KEY], STORAGE_VERSION)
            self.assertIn(TABLE_KEY, disk_pub)
            validate_publication(disk_pub, output=out)
            validate_publication(v2, output=out)

            # harvest_metrics reports runtime_verified & exposes daypart telemetry!
            metrics = harvest_metrics(out, target)
            self.assertTrue(metrics['runtime_verified'])
            self.assertTrue(metrics['scope_complete'])
            self.assertEqual(metrics['daypart_coverage']['slice_count'], 2)
            self.assertEqual(metrics['daypart_assessment']['verdict'], 'confirmed_dayparting')

            # parse_hungerrush_publication -> menu_matcher.adapters.load_menu roundtrip!
            parsed_doc = parse_hungerrush_publication(disk_pub, validate=True, output=out)
            self.assertEqual(parsed_doc['counts']['categories'], 3)
            self.assertEqual(parsed_doc['counts']['items'], 22)
            self.assertEqual(parsed_doc['counts']['items_with_details'], 22)
            self.assertIn(TABLE_KEY, parsed_doc)
            self.assertEqual(parsed_doc['daypart_coverage']['slice_count'], 2)
            self.assertEqual(parsed_doc['daypart_assessment']['verdict'], 'confirmed_dayparting')

            parsed_path = Path(d) / 'parsed.json'
            atomic_json(parsed_path, parsed_doc)
            matched_items = load_menu(parsed_path, 'bcpizza', 'hungerrush')
            self.assertEqual(len(matched_items), 22)
            m_by_id = {m.id: m for m in matched_items}
            self.assertEqual(set(m_by_id['i1'].attributes['observed_slices']), {'live:lunch', 'live:dinner'})
            self.assertEqual(m_by_id['i25'].attributes['observed_slices'], ['live:lunch'])
            self.assertEqual(m_by_id['i36'].attributes['observed_slices'], ['live:dinner'])

            # Tampering with merged result fails validate_publication!
            tampered = deepcopy(v2)
            tampered['result'] = tampered['result'][:-1]
            with self.assertRaises(HungerRushError) as err:
                validate_publication(tampered, output=out)
            self.assertEqual(err.exception.code, 'merged_publication_mismatch')

            # Tampering with historical slice file on disk fails SHA256 verification!
            lunch_receipt = next(s['receipt'] for s in cov['slices'] if s['slice_id'] == 'live:lunch')
            orig_bytes = Path(lunch_receipt['path']).read_bytes()
            Path(lunch_receipt['path']).write_bytes(orig_bytes + b' ')
            try:
                with self.assertRaises(Exception):
                    validate_publication(disk_pub, output=out)
            finally:
                Path(lunch_receipt['path']).write_bytes(orig_bytes)

            # Newer failed attempt invalidates the merged publication!
            DaypartScenarioBrowser.fail_detail = HungerRushError('application_error')
            work = json.loads(Path(str(out) + '.checkpoint.json').read_text())
            work['units'] = {}
            atomic_json(str(out) + '.checkpoint.json', work)
            with self.assertRaises(HungerRushError):
                scrape(args_dinner, Client(), browser_class=DaypartScenarioBrowser)
            with self.assertRaises(HungerRushError) as err2:
                validate_publication(disk_pub, output=out)
            self.assertEqual(err2.exception.code, 'newer_attempt_invalidates_output')

    def test_same_cycle_price_variant_vs_cross_cycle_price_drift_and_menu_matcher_safety(self):
        base_html = (F / 'carryout.html').read_text()
        salads_url = 'https://bcpizza.hungerrush.com/order/items/1?Name=Salads'
        drop_others = (
            'Pizza', 'Breadsticks', 'Wings / Pizza Rolls', 'Pizza Slices', 'Subs',
            'Beverages', 'Wings', 'Desserts', 'Palzone', 'Side Items',
        )
        shell_html = _make_shell_with_categories(base_html, remove_names=drop_others)

        with TemporaryDirectory() as d:
            out = Path(d) / 'pickup' / 'salads.json'

            # Pass 1 (live:lunch): Tossed Salad i25 priced $5.99 - $7.99
            DaypartScenarioBrowser.shell_html = shell_html
            DaypartScenarioBrowser.category_map = {
                salads_url: _clone_category_packet('salads', target_url=salads_url, price_override={'i25': '$5.99 - $7.99'}),
            }
            DaypartScenarioBrowser.detail_templates = {
                'i25': (salads_url, 'tossed-salad-source', 'i25', ('$6.99', '$5.99')),
                **{f'i{n}': (salads_url, 'tossed-salad-source', 'i25', None) for n in range(26, 31)},
            }
            args_lunch = scraper_parser().parse_args([
                'https://bcpizza.hungerrush.com/Order/Menu/1', str(out),
                '--daypart-slice', 'live:lunch', '--detail-limit', '0',
                '--proxy-kind', 'static', '--request-delay', '0', '0', '--retry-delay', '0', '0',
            ])
            v1 = scrape(args_lunch, Client(), browser_class=DaypartScenarioBrowser)
            self.assertEqual(len(v1['result']), 6)

            # Pass 2 (live:dinner, same cycle <=48h): Tossed Salad i25 priced $6.99 - $8.99
            DaypartScenarioBrowser.category_map = {
                salads_url: _clone_category_packet('salads', target_url=salads_url),
            }
            DaypartScenarioBrowser.detail_templates = {
                **{f'i{n}': (salads_url, 'tossed-salad-source', 'i25', None) for n in range(25, 31)},
            }
            args_dinner = scraper_parser().parse_args([
                'https://bcpizza.hungerrush.com/Order/Menu/1', str(out),
                '--daypart-slice', 'live:dinner', '--detail-limit', '0',
                '--proxy-kind', 'static', '--request-delay', '0', '0', '--retry-delay', '0', '0',
            ])
            v2 = scrape(args_dinner, Client(), browser_class=DaypartScenarioBrowser)

            # Same-cycle price difference emits deterministic variant i25@live:lunch!
            self.assertEqual(len(v2['result']), 7)
            self.assertEqual(len(v2['daypart_coverage']['price_variants']), 1)
            pv = v2['daypart_coverage']['price_variants'][0]
            self.assertEqual(pv['source_item_id'], 'i25')
            self.assertEqual(pv['variant_id'], 'i25@live:lunch')
            self.assertEqual(pv['primary_price_cents'], 699)
            self.assertEqual(pv['variant_price_cents'], 599)
            self.assertEqual(v2['daypart_coverage']['price_drift_slices'], [])

            disk_pub = json.loads(out.read_text())
            validate_publication(disk_pub, output=out)

            # parse_hungerrush_publication + menu_matcher.adapters.load_menu load BOTH prices without conflict!
            parsed_doc = parse_hungerrush_publication(disk_pub, validate=True, output=out)
            parsed_path = Path(d) / 'parsed_variants.json'
            atomic_json(parsed_path, parsed_doc)
            matched = load_menu(parsed_path, 'bcpizza', 'hungerrush')
            self.assertEqual(len(matched), 7)
            m_by_id = {m.id: m for m in matched}
            self.assertEqual(m_by_id['i25'].price_cents, 699)
            self.assertEqual(m_by_id['i25@live:lunch'].price_cents, 599)
            self.assertTrue(m_by_id['i25@live:lunch'].attributes['daypart_variant'])
            self.assertEqual(m_by_id['i25@live:lunch'].attributes['canonical_source_item_id'], 'i25')

            # Cross-cycle (>48h apart): keeps fresher price, flags older slice in price_drift_slices, NO variant!
            led = read_ledger(ledger_path(out), scope=hungerrush_daypart_scope(v2['context']['identity']))
            slices = load_active_slice_documents(led)
            old_ts = format_utc(datetime.now(timezone.utc) - timedelta(hours=72))
            shifted_slices = []
            for rec, doc in slices:
                rc = deepcopy(rec)
                if rc['slice_id'] == 'live:lunch':
                    rc['observed_at'] = old_ts
                shifted_slices.append((rc, doc))
            drift_merged = merge_hungerrush_slices(shifted_slices, primary_slice_id='live:dinner')
            self.assertEqual(len(drift_merged['result']), 6)
            self.assertEqual(drift_merged['daypart_coverage']['price_variants'], [])
            self.assertEqual(drift_merged['daypart_coverage']['price_drift_slices'], ['live:lunch'])

    def test_partial_earlier_slice_keeps_merged_publication_honestly_partial(self):
        base_html = (F / 'carryout.html').read_text()
        pizza_url = 'https://bcpizza.hungerrush.com/order/items/1?Name=Pizza'
        lunch_url = 'https://bcpizza.hungerrush.com/order/items/1?Name=Lunch%20Specials'
        drop_others = (
            'Breadsticks', 'Wings / Pizza Rolls', 'Pizza Slices', 'Subs',
            'Salads', 'Beverages', 'Wings', 'Desserts', 'Palzone', 'Side Items',
        )
        lunch_shell = _make_shell_with_categories(
            base_html,
            extra_links_html='<li><a href="#lunchspecials" title="Lunch Specials" data-endpoint="/order/items/1?Name=Lunch Specials">Lunch Specials</a></li>',
            remove_names=drop_others,
        )
        dinner_shell = _make_shell_with_categories(base_html, remove_names=drop_others)
        pizza_pkt = _clone_category_packet('pizza', target_url=pizza_url)
        lunch_pkt = _clone_category_packet('salads', target_url=lunch_url)

        with TemporaryDirectory() as d:
            out = Path(d) / 'pickup' / 'partial.json'
            # Pass 1 (live:lunch): detail-limit=1 so 12 of 13 items remain uncaptured (partial!)
            DaypartScenarioBrowser.shell_html = lunch_shell
            DaypartScenarioBrowser.category_map = {pizza_url: pizza_pkt, lunch_url: lunch_pkt}
            DaypartScenarioBrowser.detail_templates = {
                **{f'i{n}': (pizza_url, 'create-your-own-source', 'i1', None) for n in range(1, 8)},
                **{f'i{n}': (lunch_url, 'tossed-salad-source', 'i25', None) for n in range(25, 31)},
            }
            v1 = scrape(scraper_parser().parse_args([
                'https://bcpizza.hungerrush.com/Order/Menu/1', str(out),
                '--daypart-slice', 'live:lunch', '--detail-limit', '1',
                '--proxy-kind', 'static', '--request-delay', '0', '0', '--retry-delay', '0', '0',
            ]), Client(), browser_class=DaypartScenarioBrowser)
            self.assertFalse(v1['complete'])

            # Pass 2 (live:dinner): completes ALL 7 Pizza items, but Lunch Specials still has uncaptured items!
            DaypartScenarioBrowser.shell_html = dinner_shell
            DaypartScenarioBrowser.category_map = {pizza_url: pizza_pkt}
            v2 = scrape(scraper_parser().parse_args([
                'https://bcpizza.hungerrush.com/Order/Menu/1', str(out),
                '--daypart-slice', 'live:dinner', '--detail-limit', '0',
                '--proxy-kind', 'static', '--request-delay', '0', '0', '--retry-delay', '0', '0',
            ]), Client(), browser_class=DaypartScenarioBrowser)
            self.assertEqual(len(v2['result']), 13)
            self.assertFalse(v2['complete'])
            self.assertEqual(v2['status'], 'partial')
            self.assertGreater(v2['completion']['pending_tasks'], 0)
            self.assertFalse(v2['daypart_coverage']['all_slices_complete'])
            validate_publication(json.loads(out.read_text()), output=out)

    def test_slice_ttl_expiration_and_fragment_history_no_false_drift(self):
        base_html = (F / 'carryout.html').read_text()
        pizza_url = 'https://bcpizza.hungerrush.com/order/items/1?Name=Pizza'
        drop_others = (
            'Breadsticks', 'Wings / Pizza Rolls', 'Pizza Slices', 'Subs',
            'Salads', 'Beverages', 'Wings', 'Desserts', 'Palzone', 'Side Items',
        )
        DaypartScenarioBrowser.shell_html = _make_shell_with_categories(base_html, remove_names=drop_others)
        DaypartScenarioBrowser.category_map = {pizza_url: _clone_category_packet('pizza', target_url=pizza_url)}
        DaypartScenarioBrowser.detail_templates = {
            f'i{n}': (pizza_url, 'create-your-own-source', 'i1', None) for n in range(1, 8)
        }

        with TemporaryDirectory() as d:
            out = Path(d) / 'pickup' / 'ttl.json'
            v1 = scrape(scraper_parser().parse_args([
                'https://bcpizza.hungerrush.com/Order/Menu/1', str(out),
                '--daypart-slice', 'live:lunch', '--detail-limit', '0',
                '--proxy-kind', 'static', '--request-delay', '0', '0', '--retry-delay', '0', '0',
            ]), Client(), browser_class=DaypartScenarioBrowser)
            scope = hungerrush_daypart_scope(v1['context']['identity'])

            # Age live:lunch slice past 30-day TTL (35 days ago) in ledger
            lpath = ledger_path(out)
            led = read_ledger(lpath, scope=scope)
            led['slices']['live:lunch']['observed_at'] = format_utc(datetime.now(timezone.utc) - timedelta(days=35))
            atomic_json(lpath, led)

            # Upsert fresh live:dinner slice -> expired live:lunch slice is automatically retired!
            updated = upsert_hungerrush_slice(
                out,
                scope=scope,
                slice_id='live:dinner',
                kind='live',
                label='Live Dinner / Evening',
                document=compact_hungerrush_document(v1),
                observed_at=datetime.now(timezone.utc),
                complete=True,
                slices_dir=Path(str(out) + '.raw') / 'daypart-slices',
                policy=DEFAULT_POLICY,
            )
            self.assertEqual(list(updated['slices']), ['live:dinner'])
            self.assertEqual(len(updated['retired_slices']), 1)
            self.assertEqual(updated['retired_slices'][0]['retired_reason'], 'expired_ttl')

        # Single-category fragment snapshots within one run (like real Papa Romano's discovery-history.json)
        # MUST NOT produce false category drift!
        synthetic_fragment_history = {
            'schema_version': 1,
            'inventories': {
                'inv1': {'categories': {'https://paparomanos.hungerrush.com/Order/Items/13?Name=Pizza': 'https://paparomanos.hungerrush.com/Order/Items/13?Name=Pizza'}},
                'inv2': {'categories': {'https://paparomanos.hungerrush.com/Order/Items/13?Name=Salads': 'https://paparomanos.hungerrush.com/Order/Items/13?Name=Salads'}},
                'inv3': {'categories': {'https://paparomanos.hungerrush.com/Order/Items/13?Name=Beverages': 'https://paparomanos.hungerrush.com/Order/Items/13?Name=Beverages'}},
            },
            'snapshots': [
                {'observation_id': 'run1-initial-1', 'stop_reason': 'initial', 'inventory_id': 'inv1', 'diagnostics': {'run_id': 'run1', 'phase': 'initial'}},
                {'observation_id': 'run1-initial-2', 'stop_reason': 'initial', 'inventory_id': 'inv2', 'diagnostics': {'run_id': 'run1', 'phase': 'initial'}},
                {'observation_id': 'run1-initial-3', 'stop_reason': 'initial', 'inventory_id': 'inv3', 'diagnostics': {'run_id': 'run1', 'phase': 'initial'}},
            ],
        }
        assess = assess_hungerrush_dayparting(
            category_labels=['Pizza', 'Salads', 'Beverages'],
            history=synthetic_fragment_history,
        )
        self.assertEqual(assess.verdict, 'unknown')
        self.assertFalse(any('drift' in r for r in assess.reasons))

    def test_single_item_probe_does_not_corrupt_existing_daypart_ledger(self):
        base_html = (F / 'carryout.html').read_text()
        bev_url = 'https://bcpizza.hungerrush.com/order/items/1?Name=Beverages'
        drop_others = (
            'Pizza', 'Breadsticks', 'Wings / Pizza Rolls', 'Pizza Slices', 'Subs',
            'Salads', 'Wings', 'Desserts', 'Palzone', 'Side Items',
        )
        DaypartScenarioBrowser.shell_html = _make_shell_with_categories(base_html, remove_names=drop_others)
        bev_pkt = _clone_category_packet('beverages', target_url=bev_url)
        bev_ids = [r['item_id'] for r in parse_category(bev_pkt, parse_shell(DaypartScenarioBrowser.shell_html, 'https://bcpizza.hungerrush.com/Order/Menu/1')['identity'], bev_url)['items']]
        DaypartScenarioBrowser.category_map = {bev_url: bev_pkt}
        DaypartScenarioBrowser.detail_templates = {iid: (bev_url, 'water-source', 'i36', None) for iid in bev_ids}

        with TemporaryDirectory() as d:
            out = Path(d) / 'pickup' / 'bev.json'
            v_full = scrape(scraper_parser().parse_args([
                'https://bcpizza.hungerrush.com/Order/Menu/1', str(out),
                '--daypart-slice', 'live:lunch', '--detail-limit', '0',
                '--proxy-kind', 'static', '--request-delay', '0', '0', '--retry-delay', '0', '0',
            ]), Client(), browser_class=DaypartScenarioBrowser)
            ledger_before = ledger_path(out).read_bytes()

            # Single-item probe leaves existing daypart ledger untouched!
            v_item = scrape(scraper_parser().parse_args([
                'https://bcpizza.hungerrush.com/Order/Menu/1', str(out),
                '--category', 'Beverages', '--item-id', 'i36',
                '--proxy-kind', 'static', '--request-delay', '0', '0', '--retry-delay', '0', '0',
            ]), Client(), browser_class=DaypartScenarioBrowser)
            self.assertEqual(ledger_path(out).read_bytes(), ledger_before)
            self.assertEqual(v_item['daypart_coverage']['slices'][0]['slice_id'], 'item:i36')
            validate_publication(json.loads(out.read_text()), output=out)


if __name__ == '__main__':
    unittest.main()
