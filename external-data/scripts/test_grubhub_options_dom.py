"""Run the real DOM extractor against saved live Grubhub examples.

Set GRUBHUB_TEST_REST to an official Camoufox REST service URL to run.
The fixtures have images/scripts removed and require no marketplace requests.
"""
import json
import os
from pathlib import Path

import pytest
import requests

from grubhub_options import OPTIONS_JS

FIXTURES=Path(__file__).with_name('fixtures')/'grubhub-options'
CASES=json.loads((FIXTURES/'expected.json').read_text())['cases']


@pytest.fixture(scope='module')
def browser_tab():
    base=os.environ.get('GRUBHUB_TEST_REST')
    if not base:
        pytest.skip('Set GRUBHUB_TEST_REST to run saved DOM cases in official Camoufox')
    user=os.environ.get('GRUBHUB_TEST_USER','grubhub-options-dom-tests')
    assert requests.get(base+'/health',timeout=5).json()['backend']=='official-camoufox'
    r=requests.post(base+'/tabs',json={'userId':user,'url':'about:blank','locale':'en-US','timezoneId':'America/Detroit','geolocation':{'latitude':42.19351,'longitude':-83.17951}},timeout=60)
    r.raise_for_status();tab=r.json()['tabId']
    def evaluate(expression):
        r=requests.post(f'{base}/tabs/{tab}/evaluate',json={'userId':user,'expression':expression},timeout=30)
        r.raise_for_status();return r.json()['result']
    yield evaluate
    requests.delete(f'{base}/tabs/{tab}',params={'userId':user},timeout=10).raise_for_status()


@pytest.mark.parametrize('case',CASES,ids=[c['fixture'] for c in CASES])
def test_saved_live_option_case(browser_tab,case):
    html=(FIXTURES/(case['fixture']+'.html')).read_text()
    browser_tab("document.documentElement.setAttribute('data-fixture-html','')")
    for offset in range(0,len(html),20000):
        browser_tab("document.documentElement.setAttribute('data-fixture-html',document.documentElement.getAttribute('data-fixture-html')+"+json.dumps(html[offset:offset+20000])+")")
    browser_tab("document.body.innerHTML=document.documentElement.getAttribute('data-fixture-html');document.documentElement.removeAttribute('data-fixture-html')")
    state=browser_tab(OPTIONS_JS)
    group=next(g for g in state['groups'] if g['group']==case['group'])
    assert group['required'] is case['required']
    assert group['min_selections']==case['min']
    assert group['max_selections']==case['max']
    assert len(group['options'])==case['count']
    assert all(o['control']==case['control'] for o in group['options'])
    option=next(o for o in group['options'] if o['name']==case['option'][0])
    assert option['price_cents']==case['option'][1]
    if 'total' in case: assert group['total_quantity']==case['total']
    if 'selected_quantity' in case: assert option['quantity']==case['selected_quantity']
    if 'parent_option' in case: assert group['parent_option_id']==case['parent_option']
    if 'absent_group' in case: assert case['absent_group'] not in [g['group'] for g in state['groups']]
    # Descendant controls must not leak into enclosing/bundle groups.
    for g in state['groups']:
        if g['kind']=='container': assert g['options']==[]
        assert 'Often bought with' not in g['group']
    ids=[g['platform_group_id'] for g in state['groups']]
    assert len(ids)==len(set(ids))
