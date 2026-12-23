"""Regression coverage from the saved Southland Mall Big Boy search."""

import pytest

from google_provider_discovery import address_matched_yelp_closure


ENTRY = {'name': 'Big Boy', 'street': '23000 Eureka Rd', 'city': 'Taylor'}
YELP_RESULT = '''\
  - generic:
    - generic:
      - link "BIG BOY RESTAURANTS - CLOSED Yelp https://www.yelp.com" [e1]:
        - /url: /goto?url=yelp-big-boy
        - heading "BIG BOY RESTAURANTS - CLOSED" [level=3] [e2]
      - button "About this result" [e3]
    - generic:
      - emphasis [e4]: BIG BOY
      - text: RESTAURANTS - CLOSED - Updated November 2026 -
      - emphasis [e5]: 23000 Eureka Rd
      - text: ", Taylor, Michigan"
'''


def test_closed_yelp_location_can_include_restaurants_suffix():
    assert address_matched_yelp_closure(ENTRY, YELP_RESULT) == 'BIG BOY RESTAURANTS - CLOSED'


@pytest.mark.parametrize('result', [
    YELP_RESULT.replace('23000 Eureka Rd', '10450 Telegraph Rd'),
    YELP_RESULT.replace('Taylor, Michigan', 'Dearborn, Michigan'),
    YELP_RESULT.replace('RESTAURANTS', 'EXPRESS'),
    YELP_RESULT.replace('CLOSED', 'CLOSED UNTIL 9 AM'),
])
def test_yelp_closure_still_requires_matching_location_and_explicit_status(result):
    assert address_matched_yelp_closure(ENTRY, result) is None
