from unittest.mock import Mock, patch

import requests

from camoufox_rest_health import is_official_backend
import scrape_toast_menu as toast
import spike_doordash_network_capture as doordash


def test_health_rejects_old_or_unidentifiable_backends():
    response = Mock()
    with patch('camoufox_rest_health.requests.get', return_value=response):
        response.json.return_value = {'backend': 'official-camoufox'}
        assert is_official_backend('http://localhost:9377')
        for data in ({'backend': 'camofox'}, {}, []):
            response.json.return_value = data
            assert not is_official_backend('http://localhost:9377')
        response.json.side_effect = ValueError('invalid json')
        assert not is_official_backend('http://localhost:9377')
    with patch('camoufox_rest_health.requests.get', side_effect=requests.ConnectionError()):
        assert not is_official_backend('http://localhost:9377')


def test_current_proxy_names_take_precedence_and_legacy_names_still_work(monkeypatch):
    for suffix, old, new in [('HOST','legacy.example','current.example'),
                              ('PORT','8001','8002'),
                              ('USERNAME','legacy','current'),
                              ('PASSWORD','legacy-secret','current-secret')]:
        monkeypatch.setenv('CAMOFOX_PROXY_'+suffix,old)
        monkeypatch.setenv('CAMOUFOX_PROXY_'+suffix,new)
    for module in (toast,doordash):
        proxy=module.proxy_from_environment()
        values = proxy.request_body() if hasattr(proxy, 'request_body') else proxy
        assert values=={'host':'current.example','port':8002,'username':'current','password':'current-secret'}
    for suffix in ('HOST','PORT','USERNAME','PASSWORD'):
        monkeypatch.delenv('CAMOUFOX_PROXY_'+suffix)
    for module in (toast,doordash):
        proxy=module.proxy_from_environment()
        values = proxy.request_body() if hasattr(proxy, 'request_body') else proxy
        assert values=={'host':'legacy.example','port':8001,'username':'legacy','password':'legacy-secret'}
