"""Synthetic REST/native UI transport backed by saved Square response fixtures."""
from copy import deepcopy
from datetime import datetime,timedelta,timezone
import json
from pathlib import Path
from urllib.parse import parse_qs,urlsplit
from zoneinfo import ZoneInfo

from square_browser import STATE

FIXTURES=Path(__file__).parent/'fixtures'


def load(name):
    return json.loads((FIXTURES/name).read_text())


class Client:
    def __init__(self,*,modal=True):
        self.proxy={'host':'synthetic.invalid','port':8080,'username':'test','password':'test'}
        self.route_verified=True;self.egress_evidence=None;self.official=True
        self.opened=0;self.closed=False;self.session_closed=False;self.fail_cleanup=False
        self.clock=datetime(2026,11,16,11,40,tzinfo=timezone.utc)
        self.modal=modal;self.radio=False;self.mode='Pickup';self.label='Today at 11:15 AM'
        self.clicks=[];self.requests=[];self.failures={};self.interrupt=None;self.change_header_on=None
        self.url='https://motzs-burgers-southgate.square.site/'
        self.identity=load('square-v1/expected.json')['identities']['motzs']
        self.boot=next(x['bootstrap'] for x in load('square-v1/identity-sources.json')['cases'] if x['key']=='motzs')
        self.base='https://cdn5.editmysite.com/app/store/api/v28/editor/users/155300637/sites/343170172626858332'
        self.ready=1794845700

    def now(self):
        self.clock+=timedelta(seconds=1)
        return self.clock.isoformat()

    def health(self):return self.official

    def open_tab(self,*args):
        self.opened+=1
        self.egress_evidence={'verified':True,'method':'browser_ip_echo_vs_direct',
            'browser_sha256':'a'*64,'direct_sha256':'b'*64,'verified_at':self.now()}
        return 'synthetic-square-tab'

    def close_tab(self,tab,*,strict=False):
        assert strict
        if self.fail_cleanup:raise RuntimeError('synthetic cleanup failure')
        self.closed=True

    def close_session(self,*,strict=False):self.session_closed=True
    def screenshot(self,tab):return b'synthetic-failure-screenshot'

    def state(self):
        return {'url':self.url,'observed_at':self.now(),'bootstrap':deepcopy(self.boot),
            'header':[self.mode+' from 18714 Eureka Rd',self.label],
            'dialogs':['Pickup Shipping Select location View menu'] if self.modal else [],
            'location_dialog':self.modal,'schedule_dialog':False,'challenge':False,
            'buttons':[{'text':x,'aria':None,'disabled':False} for x in ['Pickup','View menu']] if self.modal else [],
            'radios':[{'name':'select-location','value':'LJKY3TFS7ZK9G','checked':self.radio,'label':'Motz'}] if self.modal else [],
            'api_urls':[self.base+'/store-locations/LJKY3TFS7ZK9G/categories?ready_at='+str(self.ready)+'&product_counts_fulfillments[]=pickup'],
            'cards':[{'name':'CHEESEBURGER(S)*','text':'CHEESEBURGER(S)* $3.10'}]}

    def click(self,tab,selector):
        self.clicks.append(selector)
        if '"Pickup"' in selector:self.mode='Pickup'
        elif 'select-location' in selector:self.radio=True
        elif 'View menu' in selector:
            assert self.radio;self.modal=False;self.url+='?location=LJKY3TFS7ZK9G'
        else:raise AssertionError('Unexpected synthetic native click')

    def press(self,*args):raise AssertionError('Unexpected synthetic key press')

    def evaluate(self,tab,expression,timeout=90):
        if expression==STATE:return self.state()
        assert expression.startswith('(async url=>')
        url=json.loads(expression.rsplit(')(',1)[1][:-1]);p=urlsplit(url);q=parse_qs(p.query)
        route=('schedule' if p.path.endswith('/schedule') else 'locations' if p.path.endswith('/store-locations') else
               'categories' if p.path.endswith('/categories') else 'availability' if p.path.endswith('/item-availabilities') else
               'skus' if p.path.endswith('/skus') else 'detail' if '/products/' in p.path else 'products')
        count=1+sum(r==route for r in self.requests);self.requests.append(route)
        if self.interrupt==(route,count):raise KeyboardInterrupt
        if self.change_header_on==(route,count):self.mode='Delivery'
        statuses=self.failures.get((route,count),200)
        if route=='locations':body=load('square-probe-v1/locations.json')
        elif route=='schedule':
            body=load('square-probe-v1/schedule.json');body['data']['earliest']['time_formatted']=self.label
            body['data']['earliest'].update(time_unix=self.ready,time_iso8601=datetime.fromtimestamp(self.ready,timezone.utc).astimezone(ZoneInfo('America/New_York')).isoformat())
        elif route=='categories':body=load('square-probe-v1/categories.json')
        elif route=='availability':
            body=load('square-probe-v1/item-availabilities.json');ids=set(q['ids[]'])
            body['data']=[x for x in body['data'] if x['square_item_id'] in ids]
        elif route in ('detail','skus'):
            item=p.path.split('/products/')[1].split('/')[0]
            row=next(x for x in load('square-probe-v1/pickup-catalog-with-options.json')['data'] if x['id']==item)
            if route=='detail':row.pop('skus');body={'data':row}
            else:
                rows=row['skus']['data'];size,page=int(q.get('per_page',['100'])[0]),int(q.get('page',['1'])[0])
                body={'data':rows[(page-1)*size:page*size],'meta':{'pagination':{'per_page':size,'current_page':page,'count':len(rows),'total':len(rows),'total_pages':1}}}
        else:
            body=load('square-probe-v1/pickup-catalog-with-options.json')
            size,page=int(q['per_page'][0]),int(q['page'][0]);rows=body['data'];total=len(rows)
            body['data']=rows[(page-1)*size:page*size]
            body['meta']['pagination'].update(per_page=size,current_page=page,count=len(body['data']),total_pages=(total+size-1)//size)
        if statuses!=200:body={'synthetic_error':'controlled rejection'}
        return {'requested_url':url,'response_url':url,'status':statuses,'content_type':'application/json',
                'body':json.dumps(body),'started_at':self.now(),'finished_at':self.now()}
