import pytest
from blizzfull_contract import *
C={'source_schema':SCHEMA,'source_url':'https://sukhothai.blizzfull.com/','restaurant_id':'869','location_id':'1','order_mode':'pickup','schedule':{'kind':'asap'},'currency':'USD','timezone':'America/New_York'}
def native_proof(observed_at=None):
    return {'url':C['source_url'],'observed_at':observed_at or now(),'runtime_verified':True,'is_open':True,
        'restaurant':{'id':'869','location_id':'1','takingOrders':'1','hardClose':False,'pickupFutureOnly':False},
        'order':{'restaurant_id':'869','location_id':'1','type':'take-out','bridge_type':'pickup','delayedTime':0},
        'pickup_label':True,'asap_label':True,'dialogs':[]}
def test_strict_identity_money_modes():
    assert canonical_url(C['source_url']+'?orderType=take-out')==C['source_url']
    assert cents('17.95')==1795 and cents(2)==200 and boolean('0') is False
    for v in [True,'1.005',None,-1]:
        with pytest.raises(BlizzfullError):cents(v)
    for kw in [{'mode':'delivery'},{'schema':'bad'},{'pickup_at':'tomorrow'}]:
        with pytest.raises(BlizzfullError):require_supported(**kw)
    assert detail_url(C,'543638')=='https://sukhothai.blizzfull.com/869/1/items/543638/withCompleteFoodItemData/?rewire=api'
def test_context_brackets_and_rejects_unverified():
    b={'context':C,'accepted':True,'observed_at':'2026-11-17T10:00:00+00:00','native':native_proof('2026-11-17T10:00:00+00:00')};a={**b,'observed_at':'2026-11-17T10:01:00+00:00','native':native_proof('2026-11-17T10:01:00+00:00')}
    assert verify_fulfillment(C,b,a,started_at=b['observed_at'],finished_at=a['observed_at'])
    with pytest.raises(BlizzfullError):verify_fulfillment(C,{**b,'accepted':False},a,started_at=b['observed_at'],finished_at=a['observed_at'])

def test_explicit_requested_time_cannot_be_hidden_in_asap_context():
    with pytest.raises(BlizzfullError,match='unsupported_scheduled_pickup'):validate_context({**C,'pickup_at':'2026-11-18T12:00:00-05:00'})
    assert validate_context({**C,'pickup_at':'asap'})['pickup_at']=='asap'
def test_accepted_flag_alone_and_mismatched_native_time_are_not_proof():
    t=now();o={'context':C,'accepted':True,'observed_at':t}
    with pytest.raises(BlizzfullError,match='native_proof'):verify_fulfillment(C,o,o,started_at=t,finished_at=t)
    o['native']=native_proof('2026-11-17T01:00:00+00:00')
    with pytest.raises(BlizzfullError,match='native_proof'):verify_fulfillment(C,o,o,started_at=t,finished_at=t)
