"""Shared browser transport contracts; all HTTP and browser work is mocked."""
from unittest.mock import Mock

import pytest
import requests

import camoufox_rest_client as transport


@pytest.fixture(autouse=True)
def no_proxy(monkeypatch):
    for prefix in ('CAMOUFOX_PROXY_', 'CAMOFOX_PROXY_'):
        for suffix in ('HOST', 'PORT', 'USERNAME', 'PASSWORD', 'GEO_MODE'):
            monkeypatch.delenv(prefix + suffix, raising=False)
    for name in ('CAMOUFOX_UNPROXIED_EGRESS_IP', 'CAMOFOX_UNPROXIED_EGRESS_IP'):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(transport.time, 'sleep', lambda _: None)


def client(monkeypatch, proxy=False):
    if proxy:
        for suffix, value in [('HOST', 'proxy.test'), ('PORT', '8000'), ('USERNAME', 'user'), ('PASSWORD', 'secret')]:
            monkeypatch.setenv('CAMOUFOX_PROXY_' + suffix, value)
    c = transport.CamoufoxRestClient('http://service/', 'profile', direct_egress_resolver=lambda: '198.51.100.1')
    monkeypatch.setattr(c, 'health', lambda: True)
    return c


def test_nonofficial_backend_never_opens_browser(monkeypatch):
    c = transport.CamoufoxRestClient('http://service', 'profile')
    monkeypatch.setattr(transport, 'is_official_backend', lambda _: False)
    post = Mock(); monkeypatch.setattr(c, '_post', post)
    with pytest.raises(RuntimeError, match='official-camoufox'):
        c.open_tab('https://store.test', 42, -83, 'America/Detroit')
    post.assert_not_called()


def test_partial_proxy_configuration_fails_before_browser(monkeypatch):
    monkeypatch.setenv('CAMOUFOX_PROXY_HOST', 'proxy.test')
    with pytest.raises(ValueError, match='Incomplete'):
        transport.CamoufoxRestClient('http://service', 'profile')


def test_direct_browser_gets_detroit_context(monkeypatch):
    c = client(monkeypatch)
    post = Mock(return_value={'tabId': 'tab'}); monkeypatch.setattr(c, '_post', post)
    assert c.open_tab('https://store.test', 42, -83, 'America/Detroit') == 'tab'
    body = post.call_args.args[1]
    assert body['url'] == 'https://store.test'
    assert body['locale'] == 'en-US'
    assert body['timezoneId'] == 'America/Detroit'
    assert body['geolocation'] == {'latitude': 42, 'longitude': -83}
    assert 'proxy' not in body


def test_proxy_egress_is_checked_before_target_and_location_is_proxy_locked(monkeypatch):
    c = client(monkeypatch, proxy=True)
    calls = []
    def post(path, body, **kw):
        calls.append((path, body))
        return {'tabId': 'tab'}
    monkeypatch.setattr(c, '_post', post)
    def evaluate(tab, expression, **kw):
        assert len(calls) == 1
        return '203.0.113.2\n'
    monkeypatch.setattr(c, 'evaluate', evaluate)
    assert c.open_tab('https://store.test', 42, -83, 'America/Detroit') == 'tab'
    settings = calls[0][1]
    assert settings['url'] == transport.EGRESS_URLS[0]
    assert settings['geoMode'] == 'proxy-locked'
    assert settings['proxy']['port'] == 8000
    assert not {'locale', 'timezoneId', 'geolocation'} & settings.keys()
    assert calls[1] == ('/tabs/tab/navigate', {'url': 'https://store.test'})
    assert c.route_verified
    assert c.egress_evidence['verified'] is True
    assert c.egress_evidence['browser_sha256'] != c.egress_evidence['direct_sha256']
    assert '203.0.113.2' not in str(c.egress_evidence)


@pytest.mark.parametrize('observed', ['198.51.100.1', '', '<html>Proxy failed</html>'])
def test_failed_proxy_never_reaches_target_and_closes_tab(monkeypatch, observed):
    c = client(monkeypatch, proxy=True)
    post = Mock(return_value={'tabId': 'tab'}); monkeypatch.setattr(c, '_post', post)
    monkeypatch.setattr(c, 'evaluate', lambda *a, **kw: observed)
    close = Mock(); monkeypatch.setattr(c, 'close_tab', close)
    with pytest.raises(RuntimeError, match='Proxy egress verification failed'):
        c.open_tab('https://store.test', 42, -83, 'America/Detroit')
    assert post.call_count == 1
    close.assert_called_once_with('tab')
    assert not c.route_verified


def test_failed_target_navigation_cleans_up_verified_proxy_tab(monkeypatch):
    c = client(monkeypatch, proxy=True)
    monkeypatch.setattr(c, 'evaluate', lambda *a, **kw: '203.0.113.2')
    monkeypatch.setattr(c, '_post', Mock(side_effect=[{'tabId': 'tab'}, requests.ConnectionError()]))
    close = Mock(); monkeypatch.setattr(c, 'close_tab', close)
    with pytest.raises(requests.ConnectionError):
        c.open_tab('https://store.test', 42, -83, 'America/Detroit')
    close.assert_called_once_with('tab')
    assert not c.route_verified


def test_create_navigation_error_cleans_up_returned_tab(monkeypatch):
    c = client(monkeypatch)
    response = Mock(); response.json.return_value = {'tabId': 'failed-tab'}
    monkeypatch.setattr(c, '_post', Mock(side_effect=requests.HTTPError(response=response)))
    close = Mock(); monkeypatch.setattr(c, 'close_tab', close)
    with pytest.raises(requests.HTTPError):
        c.open_tab('https://store.test', 42, -83, 'America/Detroit')
    close.assert_called_once_with('failed-tab')


def gateway_timeout(tab):
    response = requests.Response()
    response.status_code = 504
    response.json = Mock(return_value={'tabId': tab})
    return requests.HTTPError(response=response)


def test_proxy_probe_timeout_retries_same_route_before_single_store_visit(monkeypatch):
    c = client(monkeypatch, proxy=True)
    c.geo_mode = 'session-location'
    c.watch = Mock(stopped=False)
    journal = Mock()
    monkeypatch.setattr(transport.access, 'journal', journal)
    monkeypatch.setattr(c, '_check_access', Mock())
    events = []
    def post(path, settings):
        events.append((path, settings.copy()))
        if len(events) == 1:
            raise gateway_timeout('old')
        return {'tabId': 'new'}
    c._post = post
    c.close_tab = lambda tab, strict: events.append(('close', tab, strict))
    monkeypatch.setattr(transport.time, 'sleep', lambda delay: events.append(('wait', delay)))
    def evaluate(tab, expression, **kwargs):
        events.append(('read', tab))
        if expression == transport.LOCATION_JS:
            return dict(point=[42, -83], locale='en-US', timezone='America/Detroit')
        return '203.0.113.2'
    c.evaluate = evaluate
    assert c.open_tab('https://store.test', 42, -83, 'America/Detroit') == 'new'
    assert events[0][0] == '/tabs' and events[0][1]['url'] == transport.EGRESS_URLS[0]
    assert events[1:] == [('close', 'old', True), ('wait', 3), events[0], ('read', 'new'),
                          ('read', 'new'), ('/tabs/new/navigate', {'url': 'https://store.test'})]
    assert c.route_verified and c.egress_evidence['probe_attempts'] == 2
    assert [call.args[1] for call in journal.call_args_list] == ['egress_retry', 'egress_verified']


@pytest.mark.parametrize('failure', ['second_timeout', 'bad_ip', 'store_timeout', 'cleanup', 'direct'])
def test_proxy_probe_retry_is_bounded_and_fails_closed(monkeypatch, failure):
    c = client(monkeypatch, proxy=failure != 'direct')
    c.close_tab = Mock(side_effect=requests.ConnectionError() if failure == 'cleanup' else None)
    c.evaluate = Mock(return_value='198.51.100.1' if failure == 'bad_ip' else '203.0.113.2')
    c._post = Mock(side_effect=[gateway_timeout('old'),
                                gateway_timeout('new') if failure == 'second_timeout' else {'tabId': 'new'},
                                gateway_timeout('new')])
    expected = {'bad_ip': transport.BrowserProfileError, 'cleanup': requests.ConnectionError}
    with pytest.raises(expected.get(failure, requests.HTTPError)):
        c.open_tab('https://store.test', 42, -83, 'America/Detroit')
    paths = [call.args[0] for call in c._post.call_args_list]
    assert paths == (['/tabs'] if failure in ('cleanup', 'direct') else ['/tabs', '/tabs']) + (
        ['/tabs/new/navigate'] if failure == 'store_timeout' else [])
    assert not c.route_verified
    assert [call.args[0] for call in c.close_tab.call_args_list] == (
        ['old'] if failure in ('cleanup', 'direct') else ['old', 'new'])


@pytest.mark.parametrize('status,reason,profile_failure', [
    (409, 'Session profile conflict; close the session before changing settings', True),
    (409, 'Target is not visible and enabled', False),
    (502, 'Browser operation failed', False),
    (504, 'Browser operation timed out', False),
])
def test_capture_cli_distinguishes_profile_conflict_from_operation_errors(monkeypatch, status, reason, profile_failure):
    c = client(monkeypatch, proxy=True)
    response = Mock(status_code=status)
    response.json.return_value = {'error': reason}
    monkeypatch.setattr(c, '_post', Mock(side_effect=requests.HTTPError(response=response)))
    with pytest.raises(SystemExit if profile_failure else requests.HTTPError) as caught:
        transport.run_capture_cli(lambda: c.open_tab('https://store.test', 42, -83, 'America/Detroit'))
    if profile_failure:
        assert caught.value.code == transport.PROFILE_FAILURE_EXIT_CODE


def test_capture_cli_separates_profile_egress_from_host_probe_failure(monkeypatch):
    c = client(monkeypatch, proxy=True)
    post = Mock(return_value={'tabId': 'tab'})
    monkeypatch.setattr(c, '_post', post)
    monkeypatch.setattr(c, 'close_tab', Mock())
    monkeypatch.setattr(c, 'evaluate', lambda *a, **kw: '198.51.100.1')
    with pytest.raises(SystemExit) as caught:
        transport.run_capture_cli(lambda: c.open_tab('https://store.test', 42, -83, 'America/Detroit'))
    assert caught.value.code == transport.PROFILE_FAILURE_EXIT_CODE
    assert post.call_count == 1
    c.direct_egress_resolver = lambda: None
    with pytest.raises(transport.ProxyVerificationError):
        transport.run_capture_cli(lambda: c.open_tab('https://store.test', 42, -83, 'America/Detroit'))
    assert post.call_count == 1


def test_direct_ip_lookup_ignores_process_proxy_environment(monkeypatch):
    session = Mock(); session.__enter__ = Mock(return_value=session); session.__exit__ = Mock(return_value=False)
    response = Mock(); response.text = '198.51.100.1\n'; session.get.return_value = response
    monkeypatch.setattr(transport.requests, 'Session', lambda: session)
    assert transport.direct_egress_ip() == '198.51.100.1'
    assert session.trust_env is False


@pytest.mark.parametrize('value, expected', [('true', 'true'), ('123', '123'), ('[1,2]', [1, 2]), ('{"a":1}', {'a': 1})])
def test_evaluate_preserves_scalar_strings_and_reads_old_json_snippets(monkeypatch, value, expected):
    c = client(monkeypatch)
    monkeypatch.setattr(c, '_post', lambda *a, **kw: {'result': value})
    assert c.evaluate('tab', 'expression') == expected


def test_truncated_response_is_rejected(monkeypatch):
    c = client(monkeypatch)
    monkeypatch.setattr(c, '_post', lambda *a, **kw: {'result': 'partial', 'truncated': True})
    with pytest.raises(RuntimeError, match='truncated'):
        c.evaluate('tab', 'expression')


def test_native_input_uses_rest_endpoints(monkeypatch):
    c = client(monkeypatch)
    post = Mock(); monkeypatch.setattr(c, '_post', post)
    c.scroll('tab', 700); c.click('tab', '#close')
    c.refresh('tab')
    assert post.call_args_list[0].args == ('/tabs/tab/scroll', {'direction': 'down', 'amount': 700})
    assert post.call_args_list[1].args == ('/tabs/tab/click', {'selector': '#close'})
    assert post.call_args_list[2].args == ('/tabs/tab/refresh', {})


@pytest.mark.parametrize('prefix', ['CAMOUFOX_', 'CAMOFOX_'])
def test_direct_ip_override_is_validated_without_network(monkeypatch, prefix):
    lookup = Mock(side_effect=AssertionError('Override must not make a network request'))
    monkeypatch.setattr(transport.requests, 'Session', lookup)
    monkeypatch.setenv(prefix + 'UNPROXIED_EGRESS_IP', '198.51.100.5\n')
    assert transport.direct_egress_ip() == '198.51.100.5'
    for invalid in ('not-an-ip', '198.51.100.5\n203.0.113.2'):
        monkeypatch.setenv(prefix + 'UNPROXIED_EGRESS_IP', invalid)
        with pytest.raises(transport.ProxyVerificationError, match='single IP address'):
            transport.direct_egress_ip()
    lookup.assert_not_called()


def test_direct_ip_lookup_falls_back_then_fails_closed(monkeypatch):
    session = Mock()
    session.__enter__ = Mock(return_value=session)
    session.__exit__ = Mock(return_value=False)
    response = Mock(text='198.51.100.5')
    session.get.side_effect = [requests.ConnectionError(), response]
    monkeypatch.setattr(transport.requests, 'Session', lambda: session)
    assert transport.direct_egress_ip() == '198.51.100.5'
    assert session.trust_env is False
    assert [call.args[0] for call in session.get.call_args_list] == list(transport.EGRESS_URLS)
    response.text = '<html>Unavailable</html>'
    session.get.side_effect = None
    session.get.return_value = response
    with pytest.raises(transport.ProxyVerificationError, match='target navigation refused'):
        transport.direct_egress_ip()


@pytest.mark.parametrize('proxy', [{}, {'host': 'proxy.test'}] + [
    {'host': 'proxy.test', 'port': port, 'username': 'user', 'password': 'secret'}
    for port in (0, 65536, True, 8000.5, None, 'invalid')
])
def test_explicit_proxy_cannot_silently_become_direct(monkeypatch, proxy):
    post = Mock(); monkeypatch.setattr(transport.requests, 'post', post)
    with pytest.raises(ValueError):
        transport.CamoufoxRestClient('http://service', 'profile', proxy=proxy)
    post.assert_not_called()


@pytest.mark.parametrize('prefix', ['CAMOUFOX_', 'CAMOFOX_'])
def test_explicit_location_override_keeps_verified_proxy(monkeypatch, prefix):
    monkeypatch.setenv(prefix + 'PROXY_GEO_MODE', 'explicit-wins')
    c = client(monkeypatch, proxy=True)
    post = Mock(return_value={'tabId': 'tab'}); monkeypatch.setattr(c, '_post', post)
    monkeypatch.setattr(c, 'evaluate', lambda *a, **kw: '203.0.113.2')
    c.open_tab('https://store.test', 42, -83, 'America/Detroit')
    settings = post.call_args_list[0].args[1]
    assert settings['geoMode'] == 'explicit-wins'
    assert settings['url'] == transport.EGRESS_URLS[0]
    assert settings['proxy']['host'] == 'proxy.test'
    assert settings['locale'] == 'en-US'
    assert settings['timezoneId'] == 'America/Detroit'
    assert settings['geolocation'] == {'latitude': 42, 'longitude': -83}
    assert c.route_verified


def test_invalid_geo_mode_stops_before_navigation(monkeypatch):
    monkeypatch.setenv('CAMOUFOX_PROXY_GEO_MODE', 'typo')
    post = Mock(); monkeypatch.setattr(transport.requests, 'post', post)
    with pytest.raises(ValueError, match='GEO_MODE'):
        transport.CamoufoxRestClient('http://service', 'profile')
    post.assert_not_called()


@pytest.mark.parametrize('direct', ['', 'not-an-ip'])
def test_invalid_direct_ip_stops_before_opening_tab(monkeypatch, direct):
    c = client(monkeypatch, proxy=True)
    c.direct_egress_resolver = lambda: direct
    post = Mock(); monkeypatch.setattr(c, '_post', post)
    with pytest.raises(transport.ProxyVerificationError, match='target navigation refused'):
        c.open_tab('https://store.test', 42, -83, 'America/Detroit')
    post.assert_not_called()


def test_proxy_probe_recovers_from_transient_reads(monkeypatch):
    c = client(monkeypatch, proxy=True)
    post = Mock(return_value={'tabId': 'tab'}); monkeypatch.setattr(c, '_post', post)
    read = Mock(side_effect=[requests.ConnectionError(), 'Loading', '203.0.113.2'])
    monkeypatch.setattr(c, 'evaluate', read)
    c.open_tab('https://store.test', 42, -83, 'America/Detroit')
    assert read.call_count == 3
    assert post.call_count == 2
    assert c.route_verified


def test_equivalent_ipv6_egress_cannot_pass_verification(monkeypatch):
    c = client(monkeypatch, proxy=True)
    c.direct_egress_resolver = lambda: '2001:db8:0:0:0:0:0:1'
    monkeypatch.setattr(c, '_post', Mock(return_value={'tabId': 'tab'}))
    monkeypatch.setattr(c, 'evaluate', lambda *a, **kw: '2001:db8::1')
    close = Mock(); monkeypatch.setattr(c, 'close_tab', close)
    with pytest.raises(transport.ProxyVerificationError, match='matches'):
        c.open_tab('https://store.test', 42, -83, 'America/Detroit')
    close.assert_called_once_with('tab')


def test_interrupted_verification_closes_only_the_created_tab(monkeypatch):
    c = client(monkeypatch, proxy=True)
    post = Mock(return_value={'tabId': 'tab'}); monkeypatch.setattr(c, '_post', post)
    monkeypatch.setattr(c, 'evaluate', Mock(side_effect=KeyboardInterrupt()))
    close = Mock(); monkeypatch.setattr(c, 'close_tab', close)
    session = Mock(); monkeypatch.setattr(c, 'close_session', session)
    with pytest.raises(KeyboardInterrupt):
        c.open_tab('https://store.test', 42, -83, 'America/Detroit')
    close.assert_called_once_with('tab')
    session.assert_not_called()
    assert post.call_count == 1
    assert not c.route_verified


def test_backend_failure_clears_previous_route_verification(monkeypatch):
    c = client(monkeypatch)
    c.route_verified = True
    c.egress_evidence = {'verified': True}
    monkeypatch.setattr(c, 'health', lambda: False)
    with pytest.raises(RuntimeError, match='official-camoufox'):
        c.open_tab('https://store.test', 42, -83, 'America/Detroit')
    assert not c.route_verified
    assert c.egress_evidence is None


@pytest.mark.parametrize('tabs, expected', [
    ([], None), ([{'tabId': 'current'}], 'current'), ([{'id': 'older-shape'}], 'older-shape')
])
def test_current_tab_reads_live_ids_for_recovery(monkeypatch, tabs, expected):
    c = client(monkeypatch)
    response = Mock(); response.json.return_value = {'tabs': tabs}
    monkeypatch.setattr(transport.requests, 'get', Mock(return_value=response))
    assert c.current_tab() == expected
    response.raise_for_status.assert_called_once()


def test_unavailable_service_is_not_an_empty_session(monkeypatch):
    c = client(monkeypatch)
    monkeypatch.setattr(transport.requests, 'get', Mock(side_effect=requests.ConnectionError()))
    with pytest.raises(requests.ConnectionError):
        c.current_tab()


@pytest.mark.parametrize('operation', ['click', 'wait', 'press', 'scroll', 'refresh'])
def test_operations_raise_without_hidden_retries(monkeypatch, operation):
    c = client(monkeypatch)
    post = Mock(side_effect=requests.ConnectionError()); monkeypatch.setattr(c, '_post', post)
    arguments = {'click': ('#close',), 'wait': (), 'press': ('Escape',), 'scroll': (700,), 'refresh': ()}
    with pytest.raises(requests.ConnectionError):
        getattr(c, operation)('tab', *arguments[operation])
    assert post.call_count == 1


def test_evaluation_keeps_long_capture_timeout(monkeypatch):
    c = client(monkeypatch)
    response = Mock(); response.json.return_value = {'result': {'items': []}}
    post = Mock(return_value=response); monkeypatch.setattr(transport.requests, 'post', post)
    assert c.evaluate('tab', 'large-capture', timeout=180) == {'items': []}
    assert post.call_args.kwargs['timeout'] == 180
    assert post.call_args.kwargs['json'] == {'userId': 'profile', 'expression': 'large-capture'}


def test_screenshots_are_png_bytes_and_failures_propagate(monkeypatch):
    c = client(monkeypatch)
    response = Mock(content=b'\x89PNG\r\n')
    get = Mock(return_value=response); monkeypatch.setattr(transport.requests, 'get', get)
    assert c.screenshot('tab') == b'\x89PNG\r\n'
    assert get.call_args.kwargs['params'] == {'userId': 'profile'}
    response.raise_for_status.side_effect = requests.HTTPError()
    with pytest.raises(requests.HTTPError):
        c.screenshot('tab')


def test_tab_cleanup_is_distinct_from_profile_cleanup_and_best_effort(monkeypatch):
    c = client(monkeypatch)
    delete = Mock(return_value=Mock()); monkeypatch.setattr(transport.requests, 'delete', delete)
    c.close_tab('owned-tab')
    assert delete.call_count == 1
    assert delete.call_args.args == ('http://service/tabs/owned-tab',)
    assert delete.call_args.kwargs['params'] == {'userId': 'profile'}
    c.close_session()
    assert delete.call_args.args == ('http://service/sessions/profile',)
    delete.side_effect = requests.ConnectionError()
    c.close_tab('owned-tab')
    c.close_session()  # Cleanup cannot replace the original capture exception.


@pytest.mark.parametrize('operation,args',[('close_tab',('tab',)),('close_session',())])
def test_strict_cleanup_propagates_failure_without_retry(monkeypatch,operation,args):
    c=client(monkeypatch)
    delete=Mock(side_effect=requests.ConnectionError())
    monkeypatch.setattr(transport.requests,'delete',delete)
    with pytest.raises(requests.ConnectionError):getattr(c,operation)(*args,strict=True)
    assert delete.call_count==1


@pytest.mark.parametrize("supported", [True, False])
def test_grubhub_pickup_observer_is_opt_in_and_follows_egress(monkeypatch, supported):
    c = client(monkeypatch, proxy=True)
    url = "https://www.grubhub.com/restaurant/cafe/42"
    post = Mock(side_effect=[{"tabId": "tab"}, {"observingPickup": supported},
                             {"result": {"pickup_times": {}}}])
    monkeypatch.setattr(c, "_post", post)
    monkeypatch.setattr(c, "evaluate", lambda *a, **kw: "203.0.113.2")
    tab = c.open_tab(url, 42, -83, "America/Detroit", observe_grubhub_pickup="42")
    assert "observeGrubhubPickup" not in post.call_args_list[0].args[1]
    assert post.call_args_list[1].args[1] == {"url": url, "observeGrubhubPickup": "42"}
    assert c.pickup_observation("other") == {"error": "observer_unavailable"}
    if supported:
        assert c.pickup_observation(tab) == {"pickup_times": {}}
        assert post.call_args.args[0] == "/tabs/tab/pickup-observation"
    else:
        assert c.pickup_observation(tab) == {"error": "observer_unavailable"}
        assert post.call_count == 2


def test_sample_session_keeps_profile_identity_and_isolates_reviews(tmp_path, monkeypatch):
    ctx = dict(directory=str(tmp_path), visit="a"*32, fresh_sample=True, headed=False,
               server=transport.access.NORMAL, profile="profile")
    with transport.access.launching(ctx):
        c = client(monkeypatch, proxy=True)
        assert c.user_id == "profile" and c.session_key == "shallow-sample-" + ctx["visit"]
        assert client(monkeypatch, proxy=True).session_key == c.session_key
    with transport.access.launching(dict(ctx, headed=True, server=transport.access.HEADED)):
        assert client(monkeypatch, proxy=True).session_key == "default"
    assert client(monkeypatch, proxy=True).session_key == "default"
