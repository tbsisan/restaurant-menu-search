"""Exercise real adapters with offscreen duplicates and an unbridged gap."""
import json

import pytest

from test_doordash_harvest import spike as dd, ScriptedDiscoveryClient
from test_capture_control_integration import gh_run
from test_grubhub_menu import gh
from test_ubereats_capture import run_capture, tiny_store
import scrape_ubereats_menu as uber
import ubereats_capture as capture


@pytest.fixture(autouse=True)
def no_wait(monkeypatch):
    monkeypatch.setattr(dd.time,'sleep',lambda _:None)


class Position:
    def __init__(self):self.y=0;self.actions=[]
    def scroll(self,tab,amount,direction='down'):
        self.actions.append((direction,amount,self.y))
        self.y=min(140,max(0,self.y+(amount if direction=='down' else -amount)))
    def visible(self,index):return index==(1 if self.y>=70 else 0)


def check(progress,position,items):
    assert progress['stop_reason']=='bottom_stable'
    assert progress['overlap_review_required']
    assert len(progress['overlap_gaps'])==1
    assert progress['overlap_gaps'][0]['reason']=='no_overlap_bridge'
    assert position.actions[:4]==[('down',70,0),('up',30,70),('down',30,40),('down',70,70)]
    assert all('in_viewport' not in item for item in items)
    assert all(row['updated_items']==0 for row in progress['scroll_trace'][1:])


def test_doordash_retains_gap_in_summary_and_durable_history():
    class Client(ScriptedDiscoveryClient):
        def __init__(self):super().__init__(cards=2);self.position=Position()
        def scroll(self,tab,amount,direction='down'):self.position.scroll(tab,amount,direction)
        def evaluate(self,tab,js,timeout=60):
            if js==dd.COLLECT_STEP_JS:
                return {'items':[{'item_id':str(i),'name':f'Item {i}','section':'Tacos','sections':['Tacos'],
                    'card_price':'$5','like_percent':None,'like_review_count':None,
                    'in_viewport':self.position.visible(i)} for i in range(2)]}
            if js==dd.SCROLL_STATE_JS:return {'y':self.position.y,'viewport':100,'h':240}
            return super().evaluate(tab,js,timeout)
    client=Client()
    items,summary=dd.collect_items(client,'tab',max_scrolls=20)
    check(summary['traversal'],client.position,items)
    assert summary['status']=='complete' and summary['overlap_review_required']
    history=dd.discovery_snapshot(items,summary,'now')
    assert history['overlap_review_required'] and history['overlap_gaps']==summary['traversal']['overlap_gaps']
    # Checkpoints written before final provider validation only have traversal.
    pending=dd.discovery_snapshot(items,{'status':'in_progress','traversal':summary['traversal']},'now')
    assert pending['overlap_review_required']
    history['overlap_gaps'].clear()
    assert summary['traversal']['overlap_gaps']


def test_grubhub_publishes_warning_without_replacing_its_completeness_gates(tmp_path,monkeypatch):
    args,client,raw=gh_run(tmp_path,monkeypatch,batch=False)
    args.no_options=True;args.max_scrolls=20
    position=Position();base=client.evaluate.side_effect
    client.scroll.side_effect=position.scroll
    def evaluate(tab,js):
        if js==gh.SCROLL_STATE_JS:return {'y':position.y,'height':100,'total':240}
        result=base(tab,js)
        if js==gh.EXTRACT_JS:
            result=[{**item,'in_viewport':position.visible(i)} for i,item in enumerate(result)]
        return result
    client.evaluate.side_effect=evaluate
    gh.scrape(args)
    saved=json.loads((raw/'grubhub-scroll-extracted-menu-raw.json').read_text())
    notes=saved['capture']
    check(notes['traversal'],position,saved['items'])
    assert notes['complete'] and notes['overlap_review_required']
    checkpoint=json.loads((raw/'grubhub-discovery-progress.json').read_text())
    assert checkpoint['traversal']['overlap_review_required']


def test_ubereats_publishes_warning_and_preserves_inventory_validation(tmp_path,monkeypatch):
    args,client=run_capture(tmp_path,monkeypatch)
    position=Position();base=client.evaluate.side_effect
    sections,_=capture.inventory(tiny_store()['data'],'pickup')
    cards=[{'item_id':i['platform_item_id'],'section_name':s['name'],'name':i['name']}
           for s in sections for i in s['items']]
    client.scroll.side_effect=position.scroll
    def evaluate(tab,js):
        if js==uber.SCROLL_STATE_JS:return {'y':position.y,'height':100,'total':240,'count':2}
        if js==uber.EXTRACT_RATINGS_JS:
            return [{**item,'in_viewport':position.visible(i)} for i,item in enumerate(cards)]
        return base(tab,js)
    client.evaluate.side_effect=evaluate
    uber.scrape(args)
    saved=json.loads((tmp_path/'pickup/menu.json').read_text())
    notes=saved['extraction_notes']
    progress=json.loads(next((tmp_path/'pickup').rglob('discovery-progress.json')).read_text())
    check(progress['traversal'],position,progress['items'])
    assert notes['complete'] and notes['overlap_review_required']
    assert notes['traversal']['overlap_gaps']==progress['traversal']['overlap_gaps']
