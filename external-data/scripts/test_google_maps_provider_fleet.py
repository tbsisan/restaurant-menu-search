import json
from pathlib import Path
import random
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

import google_maps_provider_fleet as fleet
from google_maps_provider_fleet import Batch, datacenter_profiles, listing, make_plan, statuses
from google_maps_provider_session import DiscoverySession, d, provider_urls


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


@pytest.mark.parametrize('outcome', ['success', 'chooser-failure', 'challenge', 'text-read-failure'])
def test_images_are_only_requested_for_diagnostics(tmp_path, monkeypatch, outcome):
    monkeypatch.setenv('XDG_CACHE_HOME', str(tmp_path/'cache'))
    session = object.__new__(DiscoverySession)
    session.sequence, session.evidence_paths = 0, []
    session.current = {'id': 'cafe'}
    session.job = tmp_path/'job'
    session.directory = session.job/'listing'
    session.tab = SimpleNamespace(tab_id='tab')
    session.client = Mock()
    session.client.evaluate.return_value = 'visible text'
    session.client.screenshot.return_value = b'fixture-image'
    if outcome == 'text-read-failure':
        session.client.evaluate.side_effect = RuntimeError('read failed')
    page = ('https://www.google.com/search?q=cafe', '- heading "Cafe"')
    if outcome == 'challenge':
        page = ('https://www.google.com/sorry/index', 'Our systems have detected unusual traffic')
    monkeypatch.setattr(d, 'snapshot', lambda _tab: page)
    if outcome == 'challenge':
        with pytest.raises(d.BotCheckError):
            session.evidence('primary-result')
    else:
        session.evidence('primary-result', diagnostic=outcome == 'chooser-failure')
    folder = session.job/session.evidence_paths[0]
    assert (folder/'snapshot.txt').read_text() == page[1]
    meta = json.loads((folder/'evidence.json').read_text())
    assert not (folder/'page.png').exists()
    if outcome == 'success':
        session.client.screenshot.assert_not_called()
        assert 'debug_screenshot' not in meta
    else:
        session.client.screenshot.assert_called_once_with('tab')
        image = Path(meta['debug_screenshot'])
        assert image.parent == tmp_path/'cache/restaurant-menu-search/provider-screenshots'
        assert image.read_bytes() == b'fixture-image'


def test_signed_chooser_links_preserve_vendor_but_do_not_invent_store_urls():
    links=[d.Link(text=t,ref='e1',url='/goto?url=signed') for t in [
        'DoorDash No fee Ready in 16 min', 'Online Ordering by DoorDash Delivery fees start at $0.50',
        'SpotOn Ready in 5 min', 'Business website']]
    record=d.record_from_provider_links({'id':'maps-1','name':'Cafe','city':'Taylor'},links,'Order pickup')
    assert record.platforms == ['DoorDash','SpotOn']
    assert record.doordash and record.pos == 'SpotOn' and record.pos_identified
    assert record.pos_url == record.doordash_url == ''
    assert not d.is_google_order_redirect('https://another.example/goto?url=signed')


@pytest.mark.parametrize('error', [d.SearchSubmissionError, d.BotCheckError])
def test_worker_preserves_progress_and_only_holds_challenged_listings(tmp_path, monkeypatch, error):
    args = SimpleNamespace(workspace=tmp_path, profile='profile-a', job='attempt-1')
    entries = [listing({'name': name, 'listing_id': name}) for name in ('Cafe', 'Checkers')]
    batch = Batch('batch-1', entries)
    job = tmp_path/'jobs'/args.job
    job.mkdir(parents=True)
    settings = {'CAMOFOX_PROXY_'+k: v for k, v in {
        'HOST':'proxy.test', 'PORT':'1234', 'USERNAME':'user', 'PASSWORD':'test',
        'ROUTE_ID':'route-a', 'KIND':'datacenter'}.items()}
    monkeypatch.setattr(fleet, 'load_export_file', lambda _: {})
    monkeypatch.setattr(fleet, 'resolve_profile', lambda *_: settings)
    monkeypatch.setattr(fleet.signal, 'signal', lambda *_: None)
    monkeypatch.setattr(d, 'pause', lambda *_: None)
    session = Mock()
    session.evidence_paths = []
    session.client.egress_evidence = {'verified': True}
    session.investigate.side_effect = [(d.Record(name='Cafe', city='', result='no_chooser'), []), error('test')]
    monkeypatch.setattr(fleet, 'DiscoverySession', lambda *_: session)
    now = fleet.utcnow()
    monkeypatch.setattr(fleet, 'utcnow', lambda: now)

    code = fleet.work(args, batch, {}, {}, 'fixture')
    done = json.loads((job/'done.json').read_text())
    assert done['metrics'] == {'checked': 1}
    session.client.close_session.assert_called_once_with(strict=True)
    if error is d.SearchSubmissionError:
        assert code == 75 and done['unproductive'] is False
        assert done['retry_at'] == fleet.iso(now + fleet.SEARCH_SUBMISSION_COOLDOWN)
        assert done['listing_id'] == 'Checkers'
        assert list(statuses(tmp_path, batch)) == ['checked', 'pending']
    else:
        assert code != 0 and done['unproductive'] is True and 'retry_at' not in done
        assert list(statuses(tmp_path, batch)) == ['checked', 'hold']
