"""Execute the actual readiness/card JavaScript against a small DOM model."""
import json
import subprocess

import pytest
import spike_doordash_network_capture as dd


def evaluate(expression,meta='same',offscreen=False,dialog='',hidden=False,ld=(),widget=None,methods=()):
    harness=r'''
      const vm=require('vm'),fs=require('fs'),input=JSON.parse(fs.readFileSync(0,'utf8'));
      const url='https://www.doordash.com/store/test-1/?pickup=true';
      const cards=[0,1].map(category=>({category,innerText:'Taco $5 90% (1,234)',
        getAttribute:name=>name==='data-item-id'?'1':null,
        querySelector:selector=>selector==='h3'?{textContent:'Taco'}:selector.includes('StoreMenuItemPrice')?{textContent:'$5'}:null,
        getBoundingClientRect:()=>({width:500,height:100,left:0,right:500,
          top:input.offscreen&&category===1?1000:100,bottom:input.offscreen&&category===1?1100:200})}));
      const heads=['Most Ordered','Main'].map((textContent,index)=>({textContent,
        compareDocumentPosition:card=>index<=card.category?4:2}));
      const window=input.meta==='missing'?{}:{__ddCollectionMeta:{url:input.meta==='same'?url:'other-store'}};
      const visible={getClientRects:()=>input.hidden?[]:[{}]};
      const methods=input.methods.map(label=>({...visible,innerText:label.replace(', ','\n'),
        getAttribute:k=>k==='aria-label'?label:null}));
      const widget={...visible,innerText:input.widget,
        querySelectorAll:s=>methods.filter(m=>s.includes(m.getAttribute('aria-label').split(',')[0].toLowerCase()))};
      const context={window,innerWidth:1000,innerHeight:800,location:{href:url},Node:{DOCUMENT_POSITION_FOLLOWING:4},
        document:{readyState:'complete',title:'Fixture',body:{innerText:'Taco menu\n4.4\n(4k+)\nFull Menu\n4.8 (500)'},
          querySelectorAll:selector=>selector==='script[type="application/ld+json"]'?input.ld.map(textContent=>({textContent})):
            selector==='h2'?heads:selector.includes('MenuItem')?cards:
            selector.includes('[role=dialog]')?[{...visible,innerText:input.dialog,matches:()=>true}]:
            selector.includes('scheduling-container')&&input.widget!==null?[widget]:
            selector.includes('pickup-section')?methods:[]},
        getComputedStyle:()=>({display:'block',visibility:'visible'})};
      context.window.getComputedStyle=context.getComputedStyle;
      const first=JSON.parse(vm.runInNewContext(input.expression,context));
      const second=JSON.parse(vm.runInNewContext(input.expression,context));
      process.stdout.write(JSON.stringify({first,second,browserAccumulator:'__ddItems' in window}));
    '''
    result=subprocess.run(['node','-e',harness],input=json.dumps({'expression':expression,'meta':meta,'offscreen':offscreen,
                                                                  'dialog':dialog,'hidden':hidden,'ld':ld,
                                                                  'widget':widget,'methods':methods}),
                          text=True,capture_output=True,check=True,timeout=10)
    return json.loads(result.stdout)


def test_restaurant_jsonld_projection_is_unambiguous_and_omits_fake_ratings():
    restaurant = {"@type":"Restaurant", "name":"Pie", "aggregateRating":{"ratingValue":1.1},
                  "address":{"streetAddress":"42 Main", "addressLocality":"Taylor", "phone":"ignored"}}
    raw = ['{"@type":"Restaurant"', json.dumps({"@type":"Organization","name":"DoorDash"}),
           json.dumps({"@graph":[restaurant]})]
    state = evaluate(dd.DISCOVERY_PAGE_STATE_JS, ld=raw)["first"]
    assert state["listing"] == {"name":"Pie", "address":{"streetAddress":"42 Main","addressLocality":"Taylor"}}
    assert state["store_rating"]["score"] == "4.4"
    raw.append(json.dumps(dict(restaurant, name="Another branch")))
    assert evaluate(dd.DISCOVERY_PAGE_STATE_JS, ld=raw)["first"]["listing"] is None


@pytest.mark.parametrize("heading,hidden,expected", [
    ("Sub Central Grill is not active", False, True),
    ("Sub Central Grill is not active", True, False),
    ("This store is currently closed", False, False),
    ("This store isn't available for delivery", False, False),
])
def test_inactive_store_modal_with_menu_behind_it(heading, hidden, expected):
    state = evaluate(dd.DISCOVERY_PAGE_STATE_JS, dialog=heading+"\nBrowse other stores", hidden=hidden)["first"]
    assert ("inactive_listing" in state["problem_signals"]) == expected
    assert state["inactive_notice"] == (heading if expected else None)


@pytest.mark.parametrize("dialog,hidden,expected", [
    ("Menu unavailable\nThis store's menu isn't available right now. You can browse and order from other stores.\nBrowse other stores", False, True),
    ("This store’s menu isn’t available right now.", False, True),
    ("Menu unavailable", True, False),
    ("This store is currently closed\nBrowse menu", False, False),
    ("Unavailable", False, False),
    ("This item is unavailable", False, False),
])
def test_menu_unavailable_dialog(dialog, hidden, expected):
    state = evaluate(dd.DISCOVERY_PAGE_STATE_JS, dialog=dialog, hidden=hidden)["first"]
    assert ("menu_unavailable" in state["problem_signals"]) == expected
    assert bool(state["menu_unavailable_notice"]) == expected
    assert state["inactive_notice"] is None


@pytest.mark.parametrize("label,methods,hidden,unavailable,both", [
    ("Unavailable", [], False, True, False),
    ("Unavailable", [], True, False, False),
    ("Unavailable", ["Pickup, Schedule"], False, False, False),
    ("Temporarily closed", ["Pickup, Closed", "Delivery, Closed"], False, False, True),
    ("Temporarily closed", ["Delivery, Closed", "Pickup, Schedule"], False, False, False),
    ("Delivery only", ["Pickup, Unavailable"], False, False, False),
])
def test_merchant_scheduling_status(label, methods, hidden, unavailable, both):
    state = evaluate(dd.DISCOVERY_PAGE_STATE_JS, widget=label, methods=methods, hidden=hidden)["first"]
    assert ("ordering_unavailable" in state["problem_signals"]) == unavailable
    assert state["ordering_unavailable_notice"] == (label if unavailable else None)
    assert state["both_methods_closed"] is both


def test_readiness_probe_executes_and_counts_eligible_ids():
    state=evaluate(dd.DISCOVERY_PAGE_STATE_JS)['first']
    assert state['rendered_menu_card_count']==1 and state['visible_menu_card_count']==1
    assert state['category_headings']==['Most Ordered','Main'] and not state['problem_signals']
    assert state['store_rating']=={'score':'4.4','count':'4k+'}


def test_pure_frame_extraction_retains_duplicate_memberships_and_ratings():
    result=evaluate(dd.COLLECT_STEP_JS)
    assert result['first']==result['second'] and not result['browserAccumulator']
    items=result['first']['items']
    assert [item['section'] for item in items]==['Most Ordered','Main']
    assert all(item['item_id']=='1' and item['like_review_count']==1234 for item in items)


def test_extraction_distinguishes_visible_cards_from_offscreen_duplicates():
    items=evaluate(dd.COLLECT_STEP_JS,offscreen=True)['first']['items']
    assert [item['in_viewport'] for item in items]==[True,False]


@pytest.mark.parametrize('meta,reason',[('missing','collection_state_not_initialized'),('changed','collection_state_url_mismatch')])
def test_frame_extraction_refuses_uninitialized_or_changed_source(meta,reason):
    assert evaluate(dd.COLLECT_STEP_JS,meta)['first']['error']==reason
