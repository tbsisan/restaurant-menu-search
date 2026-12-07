import json

import pytest

from google_maps_ordering_review import ordering_review, ordering_sitelinks


# Excerpt of the layout saved for Xushi Ko, including the blank lines that
# separate sitelink titles from the previous link's snippet.
PANEL = """Web Result with Site Links
XushiKo

XushiKo
http://xushi-ko.com
About Us · On the frontier of Japanese fusion restaurants
Menu
Skip to content. Home · About · Lunch Specials · Menu · Order ...

Order Online
Order Online. Home; Order Online. Home · About · Lunch Specials ...

Contact
(313) 982-1730 · http://xushi-ko.com. separator. Questions ...

More results from xushi-ko.com »
"""
SITE = 'https://www.xushi-ko.com/'


def test_uses_sitelink_title_and_ignores_mismatched_results_and_free_text():
    assert ordering_sitelinks(PANEL, SITE) == ['Order Online']
    assert ordering_sitelinks(PANEL.replace('Menu\nSkip', 'Order Now!\nSkip'), SITE) == ['Order Now!', 'Order Online']
    assert ordering_sitelinks(PANEL.replace('\nOrder Online\n', '\nAbout\n'), SITE) == []
    assert ordering_sitelinks(PANEL.replace('\nOrder Online\n', '\nOrder Online | Gift Cards\n'), SITE) == []
    assert ordering_sitelinks(PANEL.split('More results from')[0], SITE) == []
    assert ordering_sitelinks(PANEL.replace('More results from xushi-ko.com', 'More results from example.org'), SITE) == []
    assert ordering_sitelinks(PANEL, 'https://another.example/') == []
    assert ordering_sitelinks(PANEL.replace('xushi-ko.com', 'yelp.com'), 'https://www.yelp.com/biz/xushi') == []


@pytest.mark.parametrize('verified,status,expected', [
    ('confirmed_live_by_agent', 'needs_review', 'unavailable_at_check'),
    ('suspected', 'needs_review', 'unverified'),
    ('confirmed_live_by_agent', 'resolved', 'unverified'),
])
def test_saved_leads_join_by_maps_id_and_never_promote_a_provider(tmp_path, verified, status, expected):
    catalog = tmp_path/'catalog.jsonl'
    catalog.write_text(json.dumps({'listing_id': 'branch1', 'website': SITE}) + '\n')
    folder = 'jobs/test/1-google-panel'
    (tmp_path/folder).mkdir(parents=True)
    (tmp_path/folder/'page.txt').write_text(PANEL)
    listing = {'id': 'branch1', 'name': 'Xushi Ko', 'address': '16351 Ford Rd'}
    receipt = {'listing': listing, 'record': {'result': 'no_chooser', 'platforms': []}, 'evidence': [folder]}
    issues = [{'id': 'reported-timeout', 'restaurant_id': 'branch1', 'type': 'ordering_link_unavailable',
               'verification_status': verified, 'issue_status': status}]
    other = {**receipt, 'listing': {**listing, 'id': 'branch2'}}
    flag, = ordering_review(tmp_path, catalog, [receipt, other], issues)
    assert flag['sitelinks'] == ['Order Online']
    assert flag['checkout_status'] == expected
    assert flag['checkout_issue'] == ('reported-timeout' if expected == 'unavailable_at_check' else None)
    assert flag['evidence'] == folder + '/page.txt'
    assert flag['platforms_in_discovery'] == receipt['record']['platforms'] == []
    # New captures may retain the homepage even if the original catalog moves.
    receipt['listing']['website'] = SITE
    catalog.unlink()
    assert ordering_review(tmp_path, catalog, [receipt], issues) == [flag]
