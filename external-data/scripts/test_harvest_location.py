"""Offline checks for market location selection and pre-navigation verification."""
from types import SimpleNamespace
from unittest.mock import Mock
import json

import pytest

import harvest_location as location
import camoufox_rest_client as rest


@pytest.fixture
def cohort(tmp_path, monkeypatch):
    queue = tmp_path / 'wave'
    queue.mkdir()
    monkeypatch.setattr(location, 'QUEUES', tmp_path)
    monkeypatch.setattr(location, 'PLACES', tmp_path / 'places')
    location.PLACES.write_text(json.dumps(dict(lat=42.3, lon=-83.21, tags={
        'name':'Public Cafe', 'amenity':'cafe', 'addr:housenumber':'5',
        'addr:street':'Test Rd', 'addr:city':'Dearborn'}))+'\n'+
        json.dumps(dict(lat=42.3, lon=-83.201, tags={'amenity':'house'})))
    restaurant = dict(canonical_name='A | B', city='Dearborn', latitude=42.3, longitude=-83.2,
                      big3_channels=[dict(channel='doordash', url='https://store.test/dd')],
                      direct_channels=[dict(channel=k, url='https://store.test/pos')
                                       for k in ('toast', 'clover', 'beyondmenu')])
    f = queue / 'queue-manifest.jsonl'
    f.write_text(json.dumps(restaurant)+'\n')
    return f, SimpleNamespace(name='A - B', city='Dearborn', latitude=42.3, longitude=-83.2,
                              doordash_url='https://store.test/dd', ordering_url='https://store.test/pos')


@pytest.mark.parametrize('provider', ['doordash','grubhub','ubereats','toast','clover','beyondmenu'])
def test_providers_agree_on_public_point_and_retain_route(cohort, provider):
    _, target = cohort
    env = {'CAMOUFOX_PROXY_KIND':'static','CAMOUFOX_PROXY_HOST':'bound','CAMOFOX_PROXY_GEO_MODE':'proxy-locked'}
    flags = location.location_flags(env, provider, target)
    assert flags == ['--latitude','42.3','--longitude','-83.21','--timezone','America/Detroit']
    assert env['CAMOFOX_PROXY_GEO_MODE'] == env['CAMOUFOX_PROXY_GEO_MODE'] == 'session-location'
    assert env['CAMOUFOX_PROXY_HOST'] == 'bound'


def test_ambiguous_or_unmatched_location_is_not_guessed(cohort, capsys):
    f, target = cohort
    other = dict(json.loads(f.read_text()), latitude=42.1)
    f.write_text(f.read_text()+json.dumps(other))
    env = {'CAMOUFOX_PROXY_KIND':'static','CAMOUFOX_PROXY_GEO_MODE':'proxy-locked'}
    assert location.location_flags(env, 'doordash', target) == []
    target.ordering_url += '/another'
    assert location.location_flags(env, 'toast', target) == []
    assert env['CAMOUFOX_PROXY_GEO_MODE'] == 'proxy-locked'
    assert 'no unique restaurant coordinates' in capsys.readouterr().err


def test_public_address_stays_within_registry_pin_policy(cohort):
    assert location.public_address((42.3, -83.21)) == ("5 Test Rd", "Dearborn")
    assert location.public_address((42.3, -83.2)) == ("5 Test Rd", "Dearborn")
    assert location.public_address((42.32, -83.2)) is None


def test_no_distant_pin_or_random_choice():
    origin = (42.3, -83.2)
    distant = (42.32, -83.2)
    near = (42.31, -83.2)
    assert location.nearby_point(origin, [origin, distant]) == origin
    assert location.nearby_point(origin, [distant, near]) == near
    assert location.nearby_point(origin, [near, distant]) == near


def test_no_geolocation_override_for_other_routes(cohort):
    _, target = cohort
    env = {'CAMOUFOX_PROXY_KIND':'rotating_residential','CAMOUFOX_PROXY_GEO_MODE':'proxy-locked'}
    assert location.location_flags(env, 'ubereats', target) == [
        '--latitude','42.3','--longitude','-83.2','--timezone','America/Detroit']
    assert location.location_flags(env, 'doordash', target) == []
    assert env['CAMOUFOX_PROXY_GEO_MODE'] == 'proxy-locked'


def test_unfinished_queue_does_not_disable_known_targets(cohort, capsys):
    path, target = cohort
    path.write_text(path.read_text() + '{"unfinished":')
    assert location.restaurant_point('toast', target) == (42.3, -83.2)
    assert 'unreadable queue row' in capsys.readouterr().err


@pytest.mark.parametrize('alteration', [None, {'point':[40,-74]}, {'locale':'fr-US'},
                                          {'timezone':'America/New_York'}, {'point':None}])
def test_verified_location_before_target(alteration):
    client = rest.CamoufoxRestClient('http://localhost', 'test',
        proxy=dict(host='proxy.test', port=8080, username='test', password='test'),
        geo_mode='session-location', direct_egress_resolver=lambda:'198.51.100.1')
    client.health = Mock(return_value=True)
    client._post = Mock(return_value={'tabId':'tab'})
    client.close_tab = Mock()
    observed = dict(point=[42.3,-83.2], locale='en-US', timezone='America/Detroit')
    observed.update(alteration or {})
    client.evaluate = Mock(side_effect=['203.0.113.2',observed])
    args = ('https://store.test', 42.3, -83.2, 'America/Detroit')
    if alteration:
        with pytest.raises(rest.BrowserProfileError):
            client.open_tab(*args)
        client.close_tab.assert_called_once_with('tab')
        assert client._post.call_count == 1 and not client.route_verified
    else:
        assert client.open_tab(*args) == 'tab'
        assert client.route_verified and client.egress_evidence['location']==observed
        client._post.assert_called_with('/tabs/tab/navigate', {'url':args[0]})
    settings = client._post.call_args_list[0].args[1]
    assert settings['geoMode']=='session-location' and settings['url']==rest.EGRESS_URLS[0]
    assert settings['geolocation']==dict(latitude=42.3, longitude=-83.2)
    assert client.evaluate.call_args.args[1] == rest.LOCATION_JS
