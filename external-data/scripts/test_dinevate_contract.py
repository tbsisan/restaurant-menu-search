import pytest
from dinevate_contract import *

URL = 'https://seminolesubs.com/restaurants/cml9weet90001acbk2kqovmhl/online-order/'


def test_identity_price_and_unsupported_requests():
    assert canonical_url(URL + 's/cold-subs/?item=one') == URL
    assert restaurant_id(URL) == 'cml9weet90001acbk2kqovmhl'
    assert cents(9.4) == 940 and cents('13.75') == 1375
    for value in (True, None, '1.001', -1):
        with pytest.raises(DinevateError):
            cents(value)
    for values in ({'mode': 'delivery'}, {'schema': 'unknown'}, {'pickup_at': 'tomorrow'}):
        with pytest.raises(DinevateError):
            require_supported(**values)
    with pytest.raises(DinevateError):
        canonical_url('https://seminolesubs.com/restaurants/other/pages/menu/')


def test_context_and_original_freshness():
    c = {'source_schema': SCHEMA, 'source_url': URL, 'restaurant_id': restaurant_id(URL),
         'menu_ids': ['menu1'], 'order_mode': 'pickup', 'currency': 'USD',
         'timezone': 'America/New_York', 'schedule': {'kind': 'asap'}, 'price_basis': PRICE_BASIS}
    assert validate_context(c) == c
    for changed in ({'restaurant_id': 'foreign'}, {'price_basis': 'unadjusted_source'},
                    {'pickup_at': 'tomorrow'}, {'menu_ids': []}):
        with pytest.raises(DinevateError):
            validate_context({**c, **changed})
    t = instant('2026-11-17T20:00:00Z')
    assert fresh(t.isoformat(), 24, t + timedelta(hours=23))
    assert not fresh(t.isoformat(), 24, t + timedelta(hours=25))
