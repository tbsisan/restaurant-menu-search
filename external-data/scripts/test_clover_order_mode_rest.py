"""Headed native mode workflows on a local HTTP fixture; no marketplace visits."""
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler,ThreadingHTTPServer
import json
import threading

import pytest

from clover_capture_storage import capture_complete
from clover_fulfillment import FulfillmentError,STATE_JS
from clover_order_mode import select_order_mode
from menu_capture_control import Pacing
import scrape_clover_menu as scraper
from test_clover_camoufox_client import tiny_snapshot
from test_clover_catalog import SOURCE
from test_menu_browser_interactions_rest import browser,page


@contextmanager
def origin():
    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            self.send_response(200);self.end_headers();self.wfile.write(b'<html><body>Local mode fixture</body></html>')
        def log_message(self,*a):pass
    server=ThreadingHTTPServer(('127.0.0.1',0),Handler)
    thread=threading.Thread(target=server.serve_forever,daemon=True);thread.start()
    try:yield 'http://127.0.0.1:'+str(server.server_port)
    finally:server.shutdown();server.server_close();thread.join(timeout=2)


def install_mode_fixture(client,tab,monkeypatch,*,reject=False):
    snapshot=tiny_snapshot(catalog_change=lambda m:(m['items'][0].update(price=832,modifierGroupIds=[])))
    script=r'''(() => {
      document.documentElement.innerHTML='<head><style>body{margin:30px}#menu{margin-top:250px}a{display:block}button{padding:15px;margin:8px}[role=dialog]{position:fixed;inset:80px;background:white;padding:20px}.pac-item{padding:15px}</style></head><body><div id="menu"><a id="item-card-item1-main" href="/menu/soup-item1"><div data-testid="single-product"><span data-testid="item-name">Soup</span><span data-testid="product-price">$8.32</span></div></a></div><button data-testid="cart-icon">Cart</button><div id="overlay"></div></body>';
      localStorage.clear();sessionStorage.clear();window.events=[];
      document.addEventListener('click',e=>events.push({trusted:e.isTrusted,text:e.target.textContent}),true);
      const flight=document.createElement('script');flight.type='application/x-clover-fixture';flight.textContent=__FLIGHT__;document.body.append(flight);
      const native=f=>e=>{e.preventDefault();if(e.isTrusted)f(e)};
      const overlay=document.querySelector('#overlay');let mode='PICKUP';let scheduled=false;
      const cart=()=>JSON.parse(localStorage.getItem('restaurantCart')||'[]');
      const storeMode=()=>sessionStorage.setItem('scheduledTime',JSON.stringify({orderType:mode,date:null,time:null}));storeMode();
      const showCart=()=>{
        overlay.innerHTML='<div role="dialog"><button aria-label="Close cart">Close</button>'+(cart().length?'<button data-testid="order-type-dropdown" aria-label="Order type '+(mode==='PICKUP'?'In-store pickup':'Delivery')+'">Order type</button><div id="choices"></div><button aria-label="Remove Soup from order">Remove</button>':'Empty')+'</div>';
        overlay.querySelector('[aria-label="Close cart"]').onclick=native(()=>overlay.innerHTML='');
        if(!cart().length)return;
        overlay.querySelector('[aria-label="Remove Soup from order"]').onclick=native(()=>{localStorage.setItem('restaurantCart','[]');showCart()});
        overlay.querySelector('[data-testid="order-type-dropdown"]').onclick=native(()=>{
          overlay.querySelector('#choices').innerHTML='<button data-testid="order-type-option-PICKUP">Pickup</button><button data-testid="order-type-option-DELIVERY">Delivery</button>';
          for(const value of ['PICKUP','DELIVERY'])overlay.querySelector('[data-testid="order-type-option-'+value+'"]').onclick=native(()=>{mode=value;storeMode();value==='DELIVERY'?showAddress():showCart()});
        });
      };
      const showAddress=()=>{
        overlay.innerHTML='<div role="dialog"><button aria-label="Close modal">Close</button><input id="delivery_address1_input"><div id="suggestions"></div><button type="submit"><p>Save</p></button></div>';
        overlay.querySelector('[aria-label="Close modal"]').onclick=native(showCart);
        const input=overlay.querySelector('input');let chosen=false;
        input.oninput=()=>{overlay.querySelector('#suggestions').innerHTML='<div class="pac-item">123 Main St, Detroit, MI 48201</div>';overlay.querySelector('.pac-item').onclick=native(()=>{chosen=true;input.value='123 Main St, Detroit, MI 48201';overlay.querySelector('#suggestions').innerHTML=''})};
        overlay.querySelector('button[type="submit"]').onclick=native(()=>{
          if(!chosen)return;
          if(__REJECT__){const error=document.createElement('p');error.dataset.testid='delivery-error-address-modal';error.textContent='Delivery cannot be made';overlay.append(error);return}
          localStorage.setItem('deliveryAddress',JSON.stringify({address1:'123 Main St',city:'Detroit',state:'MI',zip:'48201'}));showCart();
        });
      };
      document.querySelector('[data-testid="cart-icon"]').onclick=native(showCart);
      document.querySelector('#item-card-item1-main').onclick=native(()=>{
        overlay.innerHTML='<div role="dialog"><h2 data-testid="item-modal-name">Soup</h2><button aria-label="Close modal">Close</button><button data-testid="restaurant-modal-add-to-cart-button"><p>Add to order</p></button></div>';
        overlay.querySelector('[aria-label="Close modal"]').onclick=native(()=>overlay.innerHTML='');
        overlay.querySelector('[data-testid="restaurant-modal-add-to-cart-button"]').onclick=native(()=>{localStorage.setItem('restaurantCart',JSON.stringify([{key:'owned',value:{id:'item1',name:'Soup',quantity:1,price:832}}]));overlay.innerHTML=''});
      });
      overlay.innerHTML='<div role="dialog"><input id="scheduled_date_input" value="Tomorrow"><input id="scheduled_time_drop" value="11:30 AM"><button><p>Schedule an order</p></button></div>';
      overlay.querySelector('button').onclick=native(()=>{scheduled=true;storeMode();overlay.innerHTML=''});
      return true;
    })()'''.replace('__FLIGHT__',json.dumps(snapshot['flight_scripts'][0])).replace('__REJECT__','true' if reject else 'false')
    client.evaluate(tab,script)
    evaluate=client.evaluate
    def read(tab,expression,**kwargs):
        result=evaluate(tab,expression,**kwargs)
        # Only fixture identity is rewritten; all UI/storage/input behavior is
        # real. Production snapshots keep their observed merchant URL.
        if expression==scraper.SNAPSHOT_JS:
            result['url']=SOURCE;result['fulfillment_state']['url']=SOURCE
        elif expression==STATE_JS:result['url']=SOURCE
        return result
    monkeypatch.setattr(client,'evaluate',read)


@pytest.mark.parametrize('mode',['pickup','delivery'])
def test_native_mode_selection_schedule_and_cleanup(page,monkeypatch,tmp_path,mode):
    client,tab=page
    with origin() as url:
        client._post(f'/tabs/{tab}/navigate',{'url':url})
        install_mode_fixture(client,tab,monkeypatch)
        pacing=Pacing({'static_discovery':0})
        with select_order_mode(client,tab,mode,SOURCE,tmp_path/'raw.json',label='fixture',pacing=pacing,
                               delivery_address='123 Main St, Detroit, MI 48201'):
            document,_=scraper.wait_for_catalog(client,tab,SOURCE,output=tmp_path/'raw.json',mode=mode,pacing=pacing)
            assert capture_complete(document,mode=mode)
        state=client.evaluate(tab,STATE_JS)
        assert state['cart_items']==[] and not state['blocking_dialogs'] and not state['cart_open']
        events=client.evaluate(tab,'events')
        assert events and all(e['trusted'] for e in events)


def test_rejected_delivery_stops_and_removes_temporary_item(page,monkeypatch,tmp_path):
    client,tab=page
    with origin() as url:
        client._post(f'/tabs/{tab}/navigate',{'url':url})
        install_mode_fixture(client,tab,monkeypatch,reject=True)
        with pytest.raises(FulfillmentError,match='rejected'):
            with select_order_mode(client,tab,'delivery',SOURCE,tmp_path/'raw.json',label='rejected',
                pacing=Pacing({'static_discovery':0}),delivery_address='123 Main St, Detroit, MI 48201'):
                pytest.fail('Rejected address cannot yield a capture')
        assert client.evaluate(tab,STATE_JS)['cart_items']==[]
        assert not (tmp_path/'raw.json').exists()


def test_interruption_cleans_owned_cart_without_publishing(page,monkeypatch,tmp_path):
    client,tab=page
    with origin() as url:
        client._post(f'/tabs/{tab}/navigate',{'url':url})
        install_mode_fixture(client,tab,monkeypatch)
        with pytest.raises(KeyboardInterrupt):
            with select_order_mode(client,tab,'pickup',SOURCE,tmp_path/'raw.json',label='interrupted',
                                   pacing=Pacing({'static_discovery':0})):
                raise KeyboardInterrupt()
        state=client.evaluate(tab,STATE_JS)
        assert state['cart_items']==[] and not state['cart_open']
        assert not (tmp_path/'raw.json').exists()
