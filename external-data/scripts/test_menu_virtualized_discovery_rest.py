"""Optional about:blank virtual-menu fixtures with real trusted wheel events."""
import time

import pytest

from test_menu_browser_interactions_rest import browser, page, install
from test_grubhub_menu import gh
from menu_virtualized_discovery import discover, Observation, Viewport
import spike_doordash_network_capture as dd
import scrape_ubereats_menu as uber


@pytest.mark.parametrize('provider',['doordash','grubhub','ubereats'])
def test_virtualized_local_menu_uses_native_wheel_and_retains_unmounted_items(page,provider):
    client,tab=page
    behavior=r'''
      const provider=PROVIDER;
      window.renderFixture=()=>{
        const count=Math.ceil(innerHeight/300)+1;
        const start=Math.min(Math.max(0,10-count),Math.floor(scrollY/300));
        const root=document.querySelector('#window');root.style.top=(start*300)+'px';
        let html='<h2>Main</h2>';
        for(let i=start;i<Math.min(10,start+count);i++){
          if(provider==='doordash')html+=`<div class="row" data-testid="MenuItem" data-item-id="${i}"><h3>Item ${i}</h3><span data-testid="StoreMenuItemPrice">$5</span></div>`;
          else if(provider==='grubhub')html+=`<div class="row" data-testid="Item${i}-main" impressionid="Main"><article class="restaurant-menu-item"><button class="restaurant-menu-item__button" impressionid="${i}"><h3>Item ${i}</h3><span data-testid="menu-item-price">$5</span></button></article></div>`;
          else html+=`<div class="row" data-testid="store-item-${i}"><span data-testid="rich-text">Item ${i}</span><span data-testid="rich-text">$5</span><span data-testid="rich-text">90% (10)</span></div>`;
        }
        root.innerHTML=html;
      };
      window.addEventListener('scroll',()=>window.renderFixture());window.renderFixture();
    '''.replace('PROVIDER',repr(provider))
    install(client,tab,'''<head><style>
      body{height:3030px;margin:0} #window{position:absolute;left:0;right:0}
      h2{height:30px;margin:0} .row{height:300px} h3{margin:0}
    </style></head><body><div id="window" data-testid="store-catalog-section-vertical-grid"></div></body>''',behavior)
    snapshots=[]
    if provider=='doordash':
        items,evidence=dd.collect_items(client,tab,max_scrolls=20,
            progress_callback=lambda items,progress:snapshots.append(progress))
        assert evidence['status']=='complete',evidence
        assert {i['item_id'] for i in items}=={str(n) for n in range(10)}
    elif provider=='grubhub':
        def position():
            state=client.evaluate(tab,gh.SCROLL_STATE_JS)
            return Viewport(state['y'],state['height'],state['total'])
        result=discover(lambda:Observation(client.evaluate(tab,gh.EXTRACT_JS)),position,
            lambda amount:client.scroll(tab,amount),gh.dedupe_key,max_scrolls=20,
            stable_bottom_frames=2,settle=lambda:time.sleep(.15),
            on_progress=lambda items,progress:snapshots.append(progress))
        assert result.progress['stop_reason']=='bottom_stable'
        assert {i['id'] for i in result.items}=={str(n) for n in range(10)}
        assert {i['category_name'] for i in result.items}=={'Main'}
    else:
        result=uber.scroll_until_stable(client,tab,max_passes=20,
            on_progress=lambda items,progress:snapshots.append(progress))
        assert result['stop_reason']=='stable_bottom'
        assert {i['item_id'] for i in result['items']}=={str(n) for n in range(10)}
        assert all(i['like_percent']==90 and i['like_review_count']==10 for i in result['items'])
        assert {i['section_name'] for i in result['items']}=={'Main'}
    assert snapshots[-1]['phase']=='finished' and snapshots[-1]['observed_item_count']==10
    events=client.evaluate(tab,'fixtureEvents')
    assert any(e['type']=='wheel' for e in events) and all(e['trusted'] for e in events)
    # The DOM retains only the final virtual window; earlier IDs came from accumulation.
    mounted=client.evaluate(tab,'document.querySelectorAll(".row").length')
    assert mounted<10


def test_doordash_extraction_preserves_physical_duplicate_memberships_and_url_binding(page):
    client,tab=page
    install(client,tab,'''<body><h2>Most Ordered</h2>
      <div data-testid="MenuItem" data-item-id="1"><h3>Taco</h3><span data-testid="StoreMenuItemPrice">$5</span></div>
      <h2>Main</h2><div data-testid="MenuItem" data-item-id="1"><h3>Taco</h3><span>90% (10)</span></div></body>''')
    client.evaluate(tab,dd.RESET_COLLECTION_JS)
    frame=client.evaluate(tab,dd.COLLECT_STEP_JS)
    assert len(frame['items'])==2
    merged=dd.merge_discovery_item(*frame['items'])
    assert merged['sections']==['Most Ordered','Main'] and merged['like_percent']==90
    assert client.evaluate(tab,dd.COLLECT_STEP_JS)==frame
    assert not client.evaluate(tab,"'__ddItems' in window")
    client.evaluate(tab,"window.__ddCollectionMeta.url='https://example.invalid/old-store';null")
    assert client.evaluate(tab,dd.COLLECT_STEP_JS)['error']=='collection_state_url_mismatch'


@pytest.mark.parametrize('provider',['doordash','grubhub','ubereats'])
def test_visible_gap_backtracks_with_trusted_wheel_and_connects_windows(page,provider):
    client,tab=page
    behavior=r'''
      const provider=PROVIDER;
      document.body.style.height=(innerHeight*4)+'px';
      window.renderFixture=()=>{
        const ratio=scrollY/innerHeight;
        const [start,end]=ratio<.3?[15,27]:ratio<.55?[22,31]:ratio<1.05?[28,36]:[36,44];
        const root=document.querySelector('#window');root.style.top=scrollY+'px';
        let html='<h2>Main</h2>';
        for(let i=start;i<=end;i++){
          if(provider==='doordash')html+=`<div class="row" data-testid="MenuItem" data-item-id="${i}"><h3>Item ${i}</h3><span data-testid="StoreMenuItemPrice">$5</span></div>`;
          else if(provider==='grubhub')html+=`<div class="row" data-testid="Item${i}-main" impressionid="Main"><article class="restaurant-menu-item"><button class="restaurant-menu-item__button" impressionid="${i}"><h3>Item ${i}</h3><span data-testid="menu-item-price">$5</span></button></article></div>`;
          else html+=`<div class="row" data-testid="store-item-${i}"><span data-testid="rich-text">Item ${i}</span><span data-testid="rich-text">$5</span></div>`;
        }
        root.innerHTML=html;
      };
      window.addEventListener('scroll',()=>renderFixture());renderFixture();
      window.wheelDirections=[];
      document.addEventListener('wheel',e=>wheelDirections.push({delta:e.deltaY,trusted:e.isTrusted}));
    '''.replace('PROVIDER',repr(provider))
    install(client,tab,'''<head><style>
      body{margin:0} #window{position:absolute;left:0;right:0}
      h2{height:24px;margin:0} .row{height:28px;display:flex} h3{margin:0}
      article,button{display:flex;padding:0;border:0;margin:0}
    </style></head><body><div id="window" data-testid="store-catalog-section-vertical-grid"></div></body>''',behavior)
    if provider=='doordash':client.evaluate(tab,dd.RESET_COLLECTION_JS)
    expression={'doordash':dd.COLLECT_STEP_JS,'grubhub':gh.EXTRACT_JS,'ubereats':uber.EXTRACT_RATINGS_JS}[provider]
    id_field='id' if provider=='grubhub' else 'item_id'
    def read_items():
        raw=client.evaluate(tab,expression)
        items=raw['items'] if provider=='doordash' else raw
        return Observation(items,visible_keys=[i[id_field] for i in items if i['in_viewport']])
    def position():
        state=client.evaluate(tab,'({y:scrollY,height:innerHeight,total:document.documentElement.scrollHeight})')
        return Viewport(**state)
    result=discover(read_items,position,lambda amount:client.scroll(tab,amount),lambda i:i[id_field],
        scroll_back=lambda amount:client.scroll(tab,amount,direction='up'),
        settle=lambda:time.sleep(.15),recovery_settle=lambda:time.sleep(.3),
        stable_bottom_frames=2,max_scrolls=20)
    assert result.progress['stop_reason']=='bottom_stable'
    assert {i[id_field] for i in result.items}=={str(i) for i in range(15,45)}
    assert len(result.progress['overlap_gaps'])==1
    assert result.progress['overlap_gaps'][0]['status']=='resolved'
    assert not result.progress['overlap_review_required']
    events=client.evaluate(tab,'wheelDirections')
    assert all(e['trusted'] for e in events)
    assert any(e['delta']<0 for e in events) and any(e['delta']>0 for e in events)
