import pytest
from ezordernow_contract import *

URL = 'https://www.ezordernow.com/allen-park-seafood-crafty-crab-allen-park-801884'
C = {'source_schema': SCHEMA, 'source_url': URL, 'restaurant_id': '1884',
     'merchant_id': '801884', 'currency': 'USD', 'timezone': 'America/New_York',
     'order_mode': 'pickup', 'schedule': {'kind': 'asap'}}


def test_identity_namespaces_and_unsupported_contexts():
    assert validate_context(C) == C
    assert C['restaurant_id'] != C['merchant_id']
    assert canonical_url(URL + '?from=google') == URL
    for kw in ({'mode': 'delivery'}, {'schema': 'future'}, {'pickup_at': 'tomorrow'}):
        with pytest.raises(EzOrderNowError):
            require_supported(**kw)
    with pytest.raises(EzOrderNowError):
        validate_context({**C, 'pickup_at': '2026-11-18T12:00:00-05:00'})
    for value in (True, None, '0', '../1884'):
        with pytest.raises(EzOrderNowError):
            identifier(value)


def test_response_negotiation_identity_errors_and_acquisition():
    packet = {'requested_url': 'https://www.ezordernow.com/restaurants/1884/?t=1',
              'url': 'https://www.ezordernow.com/restaurants/1884/?t=1', 'status': 200,
              'content_type': 'application/json; charset=utf-8', 'body': '{"id":1884}',
              'started_at': '2026-11-17T12:00:00Z', 'finished_at': '2026-11-17T12:01:00Z'}
    assert response_json(packet, '1884')['id'] == 1884
    for patch in ({'content_type': 'text/html', 'body': '<html>menu</html>'},
                  {'body': '{"id":1885}'}, {'body': '{"id":1884,"errors":["closed"]}'},
                  {'body': '{"id":1884,"id":1884}'}, {'body': '{"id":NaN}'},
                  {'url': 'https://www.ezordernow.com/login'},
                  {'finished_at': '2026-11-17T11:00:00Z'}):
        with pytest.raises(EzOrderNowError):
            response_json({**packet, **patch}, '1884')
