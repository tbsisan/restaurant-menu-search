import json
from pathlib import Path
import tempfile
import unittest
from eatstreet_run_budget import EatStreetRunBudget,TARGET
from eatstreet_contract import EatStreetError

class BudgetTests(unittest.TestCase):
    def test_reservations_survive_processes_and_enforce_exact_scope(self):
        with tempfile.TemporaryDirectory() as d:
            p=Path(d)/'budget.json';p.write_text(json.dumps({'schema_version':1,'target':TARGET,'max_jobs':8,'max_details_per_job':2,'max_source_reads':60,'jobs':[],'source_reads':[]}))
            b=EatStreetRunBudget(p)
            for i in range(8):b.job(str(i),TARGET,['36056938'],'eatstreet-remaining-owned'+str(i),'webshare-static-08')
            with self.assertRaises(EatStreetError):b.job('9',TARGET,['36056938'],'eatstreet-remaining-owned9','webshare-static-08')
            for bad in ('https://eatstreet.com/api/v2/restaurants/fish-station-south-fort-st-other?yelp_site=',
                        'https://eatstreet.com/api/v2/restaurants/fish-station-south-fort-st/menu?isWhiteLabelContext=true'):
                with self.assertRaises(EatStreetError):b.source('0',bad,'menu')
            url='https://eatstreet.com/api/v2/products/36056938/options'
            for i in range(60):EatStreetRunBudget(p).source('0',url,'options','36056938')
            with self.assertRaises(EatStreetError):b.source('0',url,'options','36056938')
            self.assertEqual(len(json.loads(p.read_text())['source_reads']),60)

if __name__=='__main__':unittest.main()
