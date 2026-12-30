"""Headed Clover catalog readiness on a local fixture; no target navigation."""
import json
from unittest.mock import patch

import pytest

import scrape_clover_menu as clover
from clover_catalog import CatalogNotReady, prepare_capture
from test_clover_catalog import SOURCE, tiny_snapshot
from test_menu_browser_interactions_rest import browser, page, install


def test_legacy_storefront_is_separate_from_modern_pickup(page):
    client, tab = page
    install(client, tab, '''<body><h1 data-testid="business-name">Cafe</h1>
    <div data-testid="closed-business-banner">Cafe isn’t accepting online orders right now.</div>
    <div data-testid="card">
      Soup <span data-testid="card-item-price">$5.00</span>
    </div></body>''')
    snapshot = client.evaluate(tab, clover.SNAPSHOT_JS)
    assert snapshot['legacy_card_count'] == 1
    assert snapshot['cards'] == [] and snapshot['flight_scripts'] == []
    assert snapshot['legacy_disabled'] == {'name': 'Cafe', 'notice': 'Cafe isn’t accepting online orders right now.'}
    assert snapshot['fulfillment_state']['ordering_banner'] is None
    install(client, tab, '''<body><div data-testid="closed-business-banner" hidden>
    Cafe isn’t accepting online orders right now.</div></body>''')
    assert client.evaluate(tab, clover.SNAPSHOT_JS)['legacy_disabled'] is None


def test_image_focused_links_require_the_real_heading_and_exact_price(page):
    client, tab = page
    install(client, tab, '''<body>
      <a href="/menu/all">Menu</a>
      <a id="item-card-item1-main" data-testid="item-name" href="/menu/soup-item1">
        <div><img data-testid="product-card-image">
          <h3 data-testid="product-card-name">Soup</h3>
          <p data-testid="product-price">$0.00</p>
        </div>
      </a>
    </body>''')
    cards = client.evaluate(tab, clover.SNAPSHOT_JS)['cards']
    assert cards == [{'href': '/menu/soup-item1', 'name': 'Soup', 'price': '$0.00'}]
    snapshot = {**tiny_snapshot(), 'cards': cards}
    assert prepare_capture(snapshot, SOURCE)['coverage']['unique_items'] == 1
    client.evaluate(tab, '''document.querySelector('[data-testid="product-price"]').textContent = '$1.00' ''')
    snapshot['cards'] = client.evaluate(tab, clover.SNAPSHOT_JS)['cards']
    with pytest.raises(CatalogNotReady, match='price differs'):
        prepare_capture(snapshot, SOURCE)
    client.evaluate(tab, '''document.querySelector('[data-testid="product-card-name"]').remove()''')
    snapshot['cards'] = client.evaluate(tab, clover.SNAPSHOT_JS)['cards']
    with pytest.raises(CatalogNotReady, match='name differs'):
        prepare_capture(snapshot, SOURCE)


def test_embedded_options_load_without_item_interactions_and_native_input_is_available(page,monkeypatch,tmp_path):
    owner,tab=page
    with patch('camoufox_rest_client.read_proxy_environment',return_value=None):
        client=clover.CamoufoxRestClient(owner.server,owner.user_id)
    # An inert script holds the same JSON Flight text as the live page. Its
    # browser URL stays about:blank; only the fixture snapshot gets a mock URL.
    frame=tiny_snapshot()['flight_scripts'][0]
    install(client,tab,'''<head><title>Local Clover fixture</title><style>button{margin:60px;padding:20px}</style></head><body>
      <div id="closed"><button aria-label="Close modal">Close schedule</button></div>
      <a href="/menu/soup-item1"><div data-testid="single-product">
        <span data-testid="item-name">Soup</span><span data-testid="product-price">$0.00</span>
      </div></a></body>''','''
      document.querySelector('button').onclick=e=>{if(e.isTrusted)document.querySelector('#closed').remove()};
      setTimeout(()=>{const s=document.createElement('script');s.type='application/x-clover-fixture';
        s.textContent=__FRAME__;document.body.append(s)},300);
    '''.replace('__FRAME__',json.dumps(frame)))
    evaluate=client.evaluate
    def fixture_read(tab,expression,**kwargs):
        result=evaluate(tab,expression,**kwargs)
        if expression==clover.SNAPSHOT_JS:result['url']=SOURCE
        return result
    monkeypatch.setattr(client,'evaluate',fixture_read)
    capture,snapshot=clover.wait_for_catalog(client,tab,SOURCE,output=tmp_path/'raw.json',timeout_s=3)
    assert snapshot['ready_state']=='complete' and snapshot['title']=='Local Clover fixture'
    clover.validate_inventory_proof(capture)
    group=capture['items'][0]['option_groups'][0]
    assert group['min_selections']==group['max_selections']==1
    assert [o['price_cents'] for o in group['options']]==[449,549]
    assert client.evaluate(tab,'fixtureEvents')==[]
    assert client.evaluate(tab,'!!document.querySelector("#closed")') is True
    client.click(tab,'button[aria-label="Close modal"]')
    events=client.evaluate(tab,'fixtureEvents')
    assert len(events)==1 and events[0]['type']=='click' and events[0]['trusted']
    assert client.evaluate(tab,'!!document.querySelector("#closed")') is False
    assert client.screenshot(tab).startswith(b'\x89PNG')


def test_late_delivery_offer_is_dismissed_by_trusted_native_click_and_cookie_does_not_block_capture(page,monkeypatch,tmp_path):
    from clover_capture_storage import read_json_artifact
    owner,tab=page
    with patch('camoufox_rest_client.read_proxy_environment',return_value=None):
        client=clover.CamoufoxRestClient(owner.server,owner.user_id)
    frame=tiny_snapshot()['flight_scripts'][0]
    install(client,tab,'''<head><style>
      #offer{position:fixed;inset:0;z-index:10;background:white;padding:80px}
      #cookie{position:fixed;bottom:0;background:white;padding:30px}
      button{padding:20px}
    </style></head><body>
      <a href="/menu/soup-item1"><div data-testid="single-product"><span data-testid="item-name">Soup</span>
        <span data-testid="product-price">$0.00</span></div></a>
      <div id="cookie"><button data-testid="dismiss-cookie-banner">Dismiss</button></div>
    </body>''','''
      const s=document.createElement('script');s.type='application/x-clover-fixture';
      s.textContent=__FRAME__;document.body.append(s);
      document.querySelector('#cookie button').onclick=e=>{if(e.isTrusted)document.querySelector('#cookie').remove()};
      setTimeout(()=>{const offer=document.createElement('div');offer.id='offer';offer.setAttribute('role','dialog');
        offer.innerHTML='<h2>You can have it delivered!</h2><button id="delivery">Order delivery</button><button id="no">Not today</button>';
        offer.querySelector('#no').onclick=e=>{if(e.isTrusted)offer.remove()};document.body.append(offer)},350);
    '''.replace('__FRAME__',json.dumps(frame)))
    evaluate=client.evaluate
    def read(tab,expression,**kwargs):
        result=evaluate(tab,expression,**kwargs)
        if expression==clover.SNAPSHOT_JS:result['url']=SOURCE
        return result
    monkeypatch.setattr(client,'evaluate',read)
    capture,_=clover.wait_for_catalog(client,tab,SOURCE,output=tmp_path/'raw.json',timeout_s=12)
    clover.validate_inventory_proof(capture)
    assert client.evaluate(tab,'!!document.querySelector("#offer")') is False
    assert client.evaluate(tab,'!!document.querySelector("#cookie")') is True
    events=client.evaluate(tab,'fixtureEvents')
    assert len([e for e in events if e['type']=='click'])==1 and all(e['trusted'] for e in events)
    proof=read_json_artifact(capture['completion']['artifact'])
    assert any(o['status']=='blocker_cleared' for o in proof['observations'])


def test_unknown_and_item_dialogs_are_preserved_without_clicking_not_today(page):
    from clover_browser_interactions import dismiss_known_blockers
    client,tab=page
    install(client,tab,'''<body><div role="dialog"><h2>Delivery address</h2><button>Not today</button></div></body>''')
    assert dismiss_known_blockers(client,tab)==[]
    assert client.evaluate(tab,'fixtureEvents')==[]
    install(client,tab,'''<body><div role="dialog"><h2 data-testid="item-modal-name">You can have it delivered!</h2>
      <button>Not today</button></div></body>''')
    assert dismiss_known_blockers(client,tab)==[]
    assert client.evaluate(tab,'fixtureEvents')==[]
