from copy import deepcopy
from datetime import timedelta
import json
from pathlib import Path
import unittest

from appfront_contract import AppFrontError,instant
from appfront_inventory_receipts import validate_inventory_document
from appfront_capture_storage import read

FIXTURES=Path(__file__).parent/'fixtures/appfront-inventory-v2'


class InventoryReceiptTests(unittest.TestCase):
    def setUp(self):
        self.document=json.loads((FIXTURES/'inventory.json').read_text())
        packet=read(self.document['evidence']['final_catalog'],self.document['run_id'])
        self.clock=instant(packet['finished_at'])+timedelta(seconds=2)

    def test_saved_native_context_and_source_gate(self):
        value=validate_inventory_document(self.document,clock=self.clock)
        self.assertTrue(value['gate']['ordinary_inventory_validated'])
        self.assertTrue(value['gate']['promotional_inventory_validated'])
        self.assertEqual(len(value['evaluation']['ordinary_item_ids']),47)
        self.assertEqual(len(value['evaluation']['hidden_item_ids']),29)
        self.assertFalse(value['gate']['requested_time_inventory_verified'])
        self.assertEqual(value['gate']['inventory_time_basis'],'actual_observation_time')
        self.assertTrue(value['gate']['popularity_identity_validated'])
        self.assertEqual(len(value['popularity']['item_ids']),5)
        self.assertEqual(value['popularity']['basis'],'active_menu_ids')
        self.assertFalse(value['popularity']['name_fallback_used'])

    def test_replay_preserves_original_age_and_wrong_pos_rejected(self):
        first=validate_inventory_document(self.document,clock=self.clock)
        second=validate_inventory_document(self.document,clock=self.clock+timedelta(hours=1))
        self.assertEqual(first['original_started_at'],second['original_started_at'])
        self.assertEqual(first['binding_key'],second['binding_key'])
        with self.assertRaisesRegex(AppFrontError,'inventory_evidence_stale'):
            validate_inventory_document(self.document,clock=self.clock+timedelta(hours=25))
        wrong=deepcopy(self.document);wrong['context']['pos_inner_menu_id']='wrong'
        with self.assertRaises(AppFrontError):validate_inventory_document(wrong,clock=self.clock)


if __name__=='__main__':unittest.main()
