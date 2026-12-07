import json
import random

import pytest

from google_maps_provider_fleet import Batch, datacenter_profiles, listing, make_plan, statuses
from google_maps_provider_session import d, provider_urls


def test_frozen_plan_keeps_same_name_branches_and_partially_finished_batches(tmp_path):
    source = tmp_path/'google.jsonl'
    source.write_text('\n'.join(json.dumps({'name': 'Coffee', 'listing_id': str(n),
                                           'address': f'{n} Fort St, Lincoln Park, MI 48146'})
                                for n in range(218)))
    plan = make_plan(source, random.Random(12))
    groups = plan['batches']
    assert all(5 <= len(entries) <= 15 for entries in groups)
    entries = [e for group in groups for e in group]
    assert {e['id'] for e in entries} == set(map(str,range(218)))
    assert all(e['chain'] and e['city'] == 'Lincoln Park' for e in entries)
    a,b,*_ = entries
    for kind,e in [('results',a),('holds',b)]:
        path = tmp_path/kind/(e['file_key']+'.json')
        path.parent.mkdir()
        path.write_text('{}')
    assert list(statuses(tmp_path, Batch('one',entries[:3]))) == ['checked','hold','pending']


def test_pool_requires_one_profile_per_static_endpoint():
    pool = {'providers': {'webshare-static': {'endpoints': [{'id':'a'},{'id':'b'}]}}}
    a,b,c = ({'profile_id':'first','route_id':'a'},{'profile_id':'second','route_id':'b'},
             {'profile_id':'residential','route_id':'another-route'})
    assert datacenter_profiles(pool, {'profiles':[c,b,a]}) == ['first','second']
    for rows in ([a,c],[a,b,{**b,'profile_id':'third'}],[a,{**b,'profile_id':'first'}]):
        with pytest.raises(ValueError):
            datacenter_profiles(pool, {'profiles':rows})


def test_google_maps_catalog_requires_branch_evidence(monkeypatch):
    e=listing({'name':'Coffee','listing_id':'abc','address':'100 Fort St, Lincoln Park, MI'})
    monkeypatch.setattr(d, 'panel_matches_target', lambda *_: True)
    assert not d.restaurant_matches_target(e,'- heading "Coffee" [level=2]')
    assert not d.restaurant_matches_target({**e,'street':''},'- heading "Coffee" [level=2]')


def test_embedded_provider_url_inventory_preserves_evidence():
    assert provider_urls('<a href="https://www.grubhub.com/store/test?a=1&amp;b=2">test</a>') == [
        'https://www.grubhub.com/store/test?a=1&b=2']


def test_signed_chooser_links_preserve_vendor_but_do_not_invent_store_urls():
    links=[d.Link(text=t,ref='e1',url='/goto?url=signed') for t in [
        'DoorDash No fee Ready in 16 min', 'Online Ordering by DoorDash Delivery fees start at $0.50',
        'SpotOn Ready in 5 min', 'Business website']]
    record=d.record_from_provider_links({'id':'maps-1','name':'Cafe','city':'Taylor'},links,'Order pickup')
    assert record.platforms == ['DoorDash','SpotOn']
    assert record.doordash and record.pos == 'SpotOn' and record.pos_identified
    assert record.pos_url == record.doordash_url == ''
    assert not d.is_google_order_redirect('https://another.example/goto?url=signed')
