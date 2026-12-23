import hashlib
import json
from pathlib import Path
import unittest
from bs4 import BeautifulSoup


class NativeRuleTests(unittest.TestCase):
    def test_exact_saved_radio_evidence(self):
        root=Path(__file__).resolve().parents[2];directory=Path(__file__).parent/'fixtures/appfront-native-rules-v1'
        proof=json.loads((directory/'rules.json').read_text())
        for reference in proof['evidence']:
            self.assertEqual(hashlib.sha256((root/reference['fixture']).read_bytes()).hexdigest(),reference['sha256'])
        initial=BeautifulSoup((directory/'fries-ready.html').read_text(),'html.parser')
        final=BeautifulSoup((directory/'fries-large.html').read_text(),'html.parser')
        self.assertEqual(len(initial.select('[role="radio"]')),6)
        self.assertEqual(len(initial.select('[role="radio"][aria-checked="true"]')),0)
        self.assertEqual([e.get_text(' ',strip=True)for e in final.select('[role="radio"][aria-checked="true"]')],['Large +$4.99','Plain'])
        self.assertEqual(len(proof['rules']),8)


if __name__=='__main__':unittest.main()
