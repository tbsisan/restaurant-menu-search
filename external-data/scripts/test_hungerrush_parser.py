"""Offline tests for parse_hungerrush_menu.py and menu_matcher.adapters.load_menu roundtrip."""
from __future__ import annotations

from copy import deepcopy
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from hungerrush_capture_storage import (
    TABLE_KEY,
    VERSION_KEY,
    STORAGE_VERSION,
    REF_PREFIX,
    compact_hungerrush_document,
    now,
    validate_publication,
)
from hungerrush_data import parse_category, parse_detail, parse_shell
from parse_hungerrush_menu import main as parse_main, parse_hungerrush_packets, parse_hungerrush_publication
from scrape_hungerrush_menu import parser as scraper_parser, scrape
from test_hungerrush_worker import Browser, Client, F
from menu_matcher.adapters import load_menu
from menu_matcher.engine import option_text


class FullFixtureBrowser(Browser):
    """Replay BC Pizza fixtures across Pizza (7), Salads (6), and Beverages (9)."""

    def get(self, url, kind, item_id=None):
        if kind == 'category':
            name = url.split('Name=')[-1].lower()
            pkt = json.loads((F / f'{name}-source.json').read_text())
        else:
            if item_id in ('i1', 'i2', 'i3', 'i4', 'i5', 'i6', 'i7'):
                cat_name, tmpl, base = 'pizza', 'create-your-own-source', 'i1'
            elif item_id in ('i25', 'i26', 'i27', 'i28', 'i29', 'i30'):
                cat_name, tmpl, base = 'salads', 'tossed-salad-source', 'i25'
            else:
                cat_name, tmpl, base = 'beverages', 'water-source', 'i36'
            cat_pkt = json.loads((F / f'{cat_name}-source.json').read_text())
            rows = parse_category(cat_pkt, self.identity, cat_pkt['requested_url'])['items']
            item = next(i for i in rows if i['item_id'] == item_id)
            pkt = json.loads((F / f'{tmpl}.json').read_text())
            body = json.loads(pkt['body'])
            body['html'] = body['html'].replace(base, item_id)
            body['title'] = 'Customize ' + item['name']
            pkt['body'] = json.dumps(body)
            pkt['url'] = pkt['requested_url'] = url
        pkt.update(method='GET', credentials_mode='same-origin', started_at=now(), finished_at=now())
        return pkt, self.save('synthetic-' + kind, pkt)


class HungerRushParserTests(unittest.TestCase):
    def test_publication_parser_dedup_inline_and_menu_matcher_roundtrip(self):
        with TemporaryDirectory() as d:
            pub_path = Path(d) / 'pickup' / 'bcpizza.json'
            args = scraper_parser().parse_args([
                'https://bcpizza.hungerrush.com/Order/Menu/1',
                str(pub_path),
                '--category', 'Pizza',
                '--category', 'Salads',
                '--category', 'Beverages',
                '--detail-limit', '0',
                '--proxy-kind', 'static',
                '--request-delay', '0', '0',
                '--retry-delay', '0', '0',
            ])
            scrape(args, Client(), browser_class=FullFixtureBrowser)
            raw_disk = json.loads(pub_path.read_text())
            self.assertEqual(raw_disk[VERSION_KEY], STORAGE_VERSION)
            self.assertIn(TABLE_KEY, raw_disk)
            validate_publication(raw_disk, output=pub_path)

            dedup_out = Path(d) / 'parsed-dedup.json'
            inline_out = Path(d) / 'parsed-inline.json'
            self.assertEqual(parse_main([str(pub_path), str(dedup_out), '--validate']), 0)
            self.assertEqual(parse_main([str(pub_path), str(inline_out), '--inline-options']), 0)

            dedup_doc = json.loads(dedup_out.read_text())
            inline_doc = json.loads(inline_out.read_text())
            self.assertEqual(dedup_doc[VERSION_KEY], STORAGE_VERSION)
            self.assertTrue(all(k.startswith(REF_PREFIX) for k in dedup_doc[TABLE_KEY]))
            self.assertNotIn(TABLE_KEY, inline_doc)
            self.assertEqual(dedup_doc['counts']['categories'], 3)
            self.assertEqual(dedup_doc['counts']['items'], 22)
            self.assertEqual(dedup_doc['counts']['items_with_details'], 22)
            self.assertLess(dedup_doc['counts']['option_groups_unique'], dedup_doc['counts']['option_group_refs'])
            # Parsed dedup output is substantially smaller than inline output.
            self.assertLess(dedup_out.stat().st_size, inline_out.stat().st_size * 0.25)

            # Both load identically through menu_matcher.adapters.load_menu!
            items_dedup = load_menu(dedup_out, 'bcpizza', 'hungerrush')
            items_inline = load_menu(inline_out, 'bcpizza', 'hungerrush')
            self.assertEqual(len(items_dedup), 22)
            self.assertEqual(len(items_inline), 22)
            by_id_d = {i.id: i for i in items_dedup}
            by_id_i = {i.id: i for i in items_inline}
            self.assertEqual(set(by_id_d), set(by_id_i))
            for iid in by_id_d:
                a, b = by_id_d[iid], by_id_i[iid]
                self.assertEqual((a.name, a.category, a.description, a.price_cents, a.fulfillment, a.options),
                                 (b.name, b.category, b.description, b.price_cents, b.fulfillment, b.options))
                self.assertEqual(a.fulfillment, 'pickup')
                self.assertIn(a.category, {'Pizza', 'Salads', 'Beverages'})
                self.assertIsInstance(a.price_cents, int)

            cyo = by_id_d['i1']
            self.assertEqual(cyo.name, 'Create Your Own')
            self.assertEqual(cyo.category, 'Pizza')
            self.assertEqual(cyo.price_cents, 552)
            cyo_opt_txt = option_text(cyo.options)
            self.assertIn('Personal', cyo_opt_txt)
            self.assertIn('Cajun Crust', cyo_opt_txt)
            self.assertIn('Lite', cyo_opt_txt)
            # Modifier additive prices stay None (honest capability contract).
            mod_group = next(g for g in cyo.options if g.get('group_kind') == 'modifier')
            self.assertTrue(all(o['price_cents'] is None for o in mod_group['options']))

            salad = by_id_d['i25']
            self.assertEqual(salad.category, 'Salads')
            self.assertEqual(salad.price_cents, 699)
            self.assertIn('Ranch', option_text(salad.options))

            water = by_id_d['i36']
            self.assertEqual(water.category, 'Beverages')
            self.assertEqual(water.price_cents, 100)

    def test_packet_reparse_mode_and_sammy_fixture(self):
        fs = F.parent / 'hungerrush-sammy-v1'
        proof = json.loads((fs / 'setup.json').read_text())
        cat_pkt = json.loads((fs / 'category.json').read_text())
        det_pkt = json.loads((fs / 'detail.json').read_text())

        with TemporaryDirectory() as d:
            shell_path = Path(d) / 'sammy.html'
            shell_path.write_text(proof['native']['html'], encoding='utf-8')
            out_path = Path(d) / 'sammy-parsed.json'
            rc = parse_main([
                str(shell_path),
                '--url', proof['native']['url'],
                '--category', cat_pkt['requested_url'], str(fs / 'category.json'),
                '--detail', 'i3', str(fs / 'detail.json'),
                '--output', str(out_path),
            ])
            self.assertEqual(rc, 0)
            doc = json.loads(out_path.read_text())
            self.assertTrue(doc['reparse_only'])
            self.assertFalse(doc['new_observation'])
            self.assertFalse(doc['freshness_renewed'])
            self.assertEqual(doc[VERSION_KEY], STORAGE_VERSION)
            self.assertIn(TABLE_KEY, doc)

            items = load_menu(out_path, 'sammyspizza-7', 'hungerrush')
            self.assertEqual(len(items), 21)
            byo = next(i for i in items if i.id == 'i3')
            self.assertEqual(byo.name, 'Build Your Own')
            self.assertEqual(byo.price_cents, 799)
            self.assertEqual(byo.fulfillment, 'pickup')
            size_group = next(g for g in byo.options if g.get('group_kind') == 'size')
            self.assertEqual(len(size_group['options']), 10)
            # Catalog-only items without detail packets still parse low-bound price from displayed_price_text.
            supreme = next(i for i in items if i.id == 'i4')
            self.assertEqual(supreme.price_cents, 1299)


if __name__ == '__main__':
    unittest.main()
