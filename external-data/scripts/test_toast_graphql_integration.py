"""The real Toast batch loop keeps checkpoints and avoids dialog interactions."""
import argparse
import copy
import json
from pathlib import Path
import subprocess
import sys
from unittest.mock import Mock

import pytest

from test_toast_menu_harvest import toast
from test_toast_options_api import fixture, snapshot, URL
import toast_options_api as api
from toast_test_support import inventory_snapshot


@pytest.fixture(autouse=True)
def no_wait(monkeypatch):
    monkeypatch.setattr(toast.time,'sleep',lambda _:None)


def setup_run(tmp_path,monkeypatch):
    responses=[fixture('hot-bread'),fixture('shawarma-plate')]
    items=[{'item_id':r['body'][0]['data']['menuItemDetails']['guid'],'name':r['body'][0]['data']['menuItemDetails']['name'],
            'section':'Main '+str(n),'section_id':r['body'][0]['data']['menuItemDetails']['itemGroupGuid'],
            'price':'$5.95' if n==0 else '$23.95'} for n,r in enumerate(responses)]
    snap=snapshot(responses[0]);menu=json.loads(snap['jsonld'][0])
    group=menu['hasMenu']['hasMenuSection'][0];group['name']='Main 0'
    other=copy.deepcopy(group);other['name']='Main 1'
    other['@id']=URL.split('?')[0]+'#'+responses[1]['body'][0]['data']['menuItemDetails']['itemGroupGuid']
    other['hasMenuItem'][0]['url']=URL.split('?')[0]+'/item-shawarma_'+items[1]['item_id']
    menu['hasMenu']['hasMenuSection'].append(other);snap['jsonld']=[json.dumps(menu)]
    clients=[];fail=[False]
    def factory(*args):
        c=Mock();c.proxy={'host':'fixture','port':8000,'username':'fixture','password':'fixture'}
        c.health.return_value=True;c.open_tab.return_value='tab';c._toast_options_context=None;c.api_items=[]
        def evaluate(tab,js,**kwargs):
            if js=='location.href':return URL
            if js==toast.PAGE_IDENTITY_JS:return {'url': URL, 'title': 'Fixture menu'}
            if js==toast.EXTRACT_MENU_JS:return copy.deepcopy(items+[dict(items[0],section='Featured Items')])
            if js==toast.DISCOVERY_SNAPSHOT_JS:return inventory_snapshot(items+[dict(items[0],section='Featured Items')], URL)
            if js==api.CONTEXT_JS:return copy.deepcopy(snap)
            for n,item in enumerate(items):
                if item['item_id'] in js:
                    c.api_items.append(item['item_id']);result=copy.deepcopy(responses[n])
                    if fail[0] and n==1:result['body'][0]['errors']=[{'message':'fixture item failed'}]
                    return result
            raise AssertionError('Unexpected browser read')
        c.evaluate.side_effect=evaluate;clients.append(c);return c
    monkeypatch.setattr(toast,'CamoufoxRestClient',factory)
    args=argparse.Namespace(url=URL,output=tmp_path/'toast.json',server='http://fixture',user='test',
        latitude=42,longitude=-83,timezone='America/Detroit',no_options=False,resume=True,
        incremental_per_section=1,incremental_mean_per_section=None,pacing='fast',no_long_breaks=True,
        options_method='graphql')
    return args,items,clients,fail


def test_new_api_batch_resume_only_fetches_pending_item_and_retains_nested_receipts(tmp_path,monkeypatch):
    args,items,clients,fail=setup_run(tmp_path,monkeypatch);fail[0]=True
    toast.scrape(args);first=json.loads(args.output.read_text())
    assert not first['complete'] and len(clients[0].api_items)==2
    assert {i['modal_capture_status'] for i in first['result']}=={'captured','failed'}
    assert next(i for i in first['result'] if i['item_id']==items[1]['item_id'])['modal_attempts']==1
    fail[0]=False;toast.scrape(args);second=json.loads(args.output.read_text())
    assert second['complete'] and clients[1].api_items==[items[1]['item_id']]
    assert second['option_capture_methods']==[api.METHOD] and second['option_trees_complete']
    assert second['harvest']['selection']==first['harvest']['selection']
    assert all(i['option_capture_method']==api.METHOD and i['option_tree_complete'] for i in second['result'])
    duplicates=[i for i in second['result'] if i['item_id']==items[0]['item_id']]
    assert duplicates[0]['option_raw_artifact']==duplicates[1]['option_raw_artifact']
    for c in clients:
        c.click.assert_not_called();c._post.assert_not_called();c.wait_for_expression.assert_not_called()
        c.close_tab.assert_called_once_with('tab')


def test_legacy_success_is_preserved_until_explicit_no_resume_refresh(tmp_path,monkeypatch):
    args,items,clients,_=setup_run(tmp_path,monkeypatch)
    legacy={**items[0],'modal_capture_status':'captured','option_groups':[{'group':'Legacy size','options':[]}]}
    toast.write_checkpoint(args.output,URL,URL,[legacy],False)
    toast.scrape(args)
    saved=toast.read_toast_checkpoint(args.output)
    assert clients[0].api_items==[items[1]['item_id']]
    assert saved['option_capture_methods']==['legacy_dom',api.METHOD] and not saved['option_trees_complete']
    assert next(i for i in saved['result'] if i['item_id']==items[0]['item_id'])['option_groups']==legacy['option_groups']
    args.resume=False;toast.scrape(args)
    assert set(clients[1].api_items)=={i['item_id'] for i in items}
    assert all(i['option_capture_method']==api.METHOD for i in json.loads(args.output.read_text())['result'])


def test_parser_retains_tree_and_api_provenance(tmp_path,monkeypatch):
    args,_,_,_=setup_run(tmp_path,monkeypatch);toast.scrape(args)
    output=tmp_path/'parsed.json'
    subprocess.run([sys.executable,str(Path(toast.__file__).with_name('parse_toast_menu.py')),str(args.output),str(output)],
                   check=True,capture_output=True,text=True,timeout=15)
    parsed=json.loads(output.read_text());items=[i for s in parsed['menu_sections'] for i in s['items']]
    shawarma=next(i for i in items if i['title']=='Shawarma Plate')
    assert shawarma['option_capture']['option_capture_method']==api.METHOD
    assert shawarma['option_capture']['option_raw_artifact']['sha256']
    rice=next(o for o in shawarma['options'][0]['options'] if o['name']=='Rice')
    assert rice['option_groups'] and shawarma['options'][0]['pricing_mode']=='ADJUSTS_PRICE'


def test_global_context_failure_preserves_active_batch_before_any_details(tmp_path,monkeypatch):
    args,_,clients,_=setup_run(tmp_path,monkeypatch)
    monkeypatch.setattr(toast,'capture_api_options',Mock(side_effect=api.OptionsCaptureError('missing',fatal=True)))
    with pytest.raises(RuntimeError,match='checkpoint saved'):toast.scrape(args)
    saved=json.loads(args.output.read_text())
    assert not saved['complete'] and saved['harvest']['selection']['active_batch_item_ids']
    assert all('modal_capture_status' not in i for i in saved['result'])
    clients[0].close_tab.assert_called_once_with('tab')


def test_failed_initial_checkpoint_prevents_graphql_input(tmp_path,monkeypatch):
    args,_,_,_=setup_run(tmp_path,monkeypatch)
    monkeypatch.setattr(toast,'write_checkpoint',Mock(side_effect=OSError('disk full')))
    capture=Mock();monkeypatch.setattr(toast,'capture_api_options',capture)
    with pytest.raises(OSError,match='disk full'):toast.scrape(args)
    capture.assert_not_called()
