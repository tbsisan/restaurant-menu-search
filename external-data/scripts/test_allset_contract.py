import copy,json
from pathlib import Path
import pytest
from allset_contract import *

URL='https://allsetnow.com/restaurant/senor-lopez-taqueria-mexican-restaurant-11820'
C={'source_schema':SCHEMA,'source_url':URL,'restaurant_id':'11809','menu_id':'59697105','currency':'USD','order_mode':'pickup','schedule':{'kind':'asap'},'timezone':'America/New_York'}

def test_identity_namespaces_and_unsupported_contexts():
    assert canonical_url(URL+'/?guest=true')==URL
    assert validate_context(C)==C
    for kw in ({'mode':'delivery'},{'schema':'other'},{'pickup_at':'2026-11-17T15:00:00-05:00'}):
        with pytest.raises(AllsetError):require_supported(**kw)
    for bad in [URL.replace('allsetnow.com','evil.com'),URL+'/extra','https://allsetnow.com:443/restaurant/test']:
        with pytest.raises(AllsetError):canonical_url(bad)

def test_strict_ids_queries_and_fulfillment():
    for bad in [True,0,'11809x',None]:
        with pytest.raises(AllsetError):identifier(bad)
    assert request_payload('GetMenusByRestaurantId','11809')['variables']=={'restId':'11809'}
    assert 'mutation ' not in request_payload('GetProductById','59697108')['query']
    b={'context':C,'accepted':True,'native':{'url':URL,'restaurant':{'id':'11809','slug':URL.rsplit('/',1)[1],'type':['pickup'],'isPaused':False},'checkout':{'orderType':'pickup','visitAt':{'type':'regular'}},'ready':True,'closed':False,'dialogs':[]},'observed_at':'2026-11-17T10:00:00+00:00'};a={**b,'observed_at':'2026-11-17T10:01:00+00:00'}
    assert verify_fulfillment(C,b,a,started_at=b['observed_at'],finished_at=a['observed_at'])
    with pytest.raises(AllsetError):verify_fulfillment(C,{**b,'accepted':False},a,started_at=b['observed_at'],finished_at=a['observed_at'])

def test_acceptance_flag_without_native_mode_evidence_is_not_sufficient():
    b={'context':C,'accepted':True,'observed_at':'2026-11-17T10:00:00+00:00'}
    with pytest.raises(AllsetError,match='unverified'):verify_fulfillment(C,b,b,started_at=b['observed_at'],finished_at=b['observed_at'])

def test_future_order_type_and_non_pickup_storefront_are_unverified():
    n={'url':URL,'restaurant':{'id':'11809','slug':URL.rsplit('/',1)[1],'type':['pickup'],'isPaused':False},'checkout':{'orderType':'pickup','visitAt':{'type':'regular'}},'ready':True,'closed':False,'dialogs':[]}
    assert native_mode_matches(C,n)
    n['checkout']['visitAt']['type']='early';assert not native_mode_matches(C,n)
    n['checkout']['visitAt']['type']='regular';n['restaurant']['type']=['pickup','dine-in'];assert not native_mode_matches(C,n)
