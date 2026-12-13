from unittest.mock import Mock

import pytest

from google_maps_provider_session import DiscoverySession, d


HOME = 'https://thejaggedfork.com/'
LOCATOR = 'https://jagged-fork.curated.menu/restaurant-locator/69964ffe926819e20a30a6e7'
HEADER = f'- banner:\n  - link "Order Now" [e1]:\n    - /url: {LOCATOR}\n'
WIDGET = '''  - iframe [e3]:
    - checkbox "I'm not a robot" [e4]
    - generic: I'm not a robot
    - generic: reCAPTCHA
'''
SIGNUP = ('- generic:\n  - heading "REWARDS PROGRAM"\n  - textbox "Email *" [e2]\n'
          + WIDGET + '  - button "Submit" [e5]')


def test_public_order_link_survives_rewards_widget_in_fleet_receipt(monkeypatch):
    raw = HEADER + SIGNUP
    entry = {'name': 'The Jagged Fork', 'city': 'Dearborn Heights', 'street': '27235 Ford Rd'}
    session = object.__new__(DiscoverySession)
    session.tab, session.current = object(), entry
    session.blocked_sites, session.site_platforms = [], set()
    saved = []

    def save(stage, *, observed):
        saved.append((stage, observed))
        return observed

    session.evidence = save
    monkeypatch.setattr(d, 'visit_external_link', lambda tab, url: (HOME, raw))
    assert d.inspect_first_party_site(session.tab, HOME) == (True, '', LOCATOR)
    monkeypatch.setattr(d, 'inspect_first_party_site', session.inspect_first_party_site)
    record = d.Record(entry['name'], entry['city'], 'no_chooser')
    pending = d.GoogleOrderingLinks()
    session.finish_sources(entry, f'- link "Website" [e6]:\n  - /url: {HOME}',
                           'https://www.google.com/search?q=the+jagged+fork+order', record, pending)
    assert record.pos_url == LOCATOR and record.platforms == ['curated.menu']
    assert not record.pos_identified and not session.blocked_sites
    assert saved == [('first-party', (HOME, raw))]
    row, = record.provider_sources['curated.menu']
    assert (row['query'], row['method']) == ('the jagged fork order', 'merchant_website')
    assert row['source_url'] == HOME and row['link_url'] == LOCATOR and row['website_found_via'] == 'google_sidebar'


@pytest.mark.parametrize('snapshot', [
    SIGNUP,
    '- heading "Verify you are human"\n' + HEADER + SIGNUP,
    '- link "Privacy" [e1]:\n  - /url: /privacy\n' + SIGNUP,
    '- link "Menu" [e1]:\n  - /url: #\n' + SIGNUP,
])
def test_verification_screen_has_no_usable_merchant_content(snapshot):
    assert d.readable_merchant_content(HOME, snapshot) is None


def test_cloudflare_merchant_verification_is_recorded_as_blocked():
    snapshot = ('- heading "Performing security verification" [level=1]\n'
                '- text: This website uses a security service to protect against malicious bots.\n'
                '- text: Performance and Security by Cloudflare')
    assert d.is_bot_check(HOME, snapshot)
    assert d.readable_merchant_content(HOME, snapshot) is None


def test_fleet_saves_cloudflare_verification_as_incomplete_surface(monkeypatch):
    from pathlib import Path
    raw = '- text: Performing security verification\n- text: Performance and Security by Cloudflare'
    session = object.__new__(DiscoverySession)
    session.current = {'name': 'Local Cafe', 'city': 'Trenton', 'street': '10 Fort St'}
    session.job = Path('/tmp/job-123')
    session.evidence_paths = ['listing/first-party']
    session.blocked_sites = []
    session.debug_screenshot = Mock()
    session.evidence = Mock(return_value=(HOME, raw))
    monkeypatch.setattr(d, 'visit_external_link', lambda *args, **kwargs: (HOME, raw))
    assert session.inspect_first_party_site(object(), HOME) == (False, '', '')
    assert session.blocked_sites == [{'label': 'Restaurant website', 'result': 'incomplete',
                                     'reason': 'cloudflare_verification', 'requested_url': HOME,
                                     'landed_url': HOME, 'evidence': 'jobs/job-123/listing/first-party'}]



def test_named_contact_form_does_not_contribute_provider_links():
    contact = ('- form "Contact us":\n  - checkbox "I\'m not a robot"\n'
               '  - link "Order" [e3]:\n    - /url: https://toasttab.com/unrelated')
    menu = '- link "Our Menu" [e1]:\n  - /url: /menu'
    assert d.readable_merchant_content(HOME, menu + '\n' + contact) == menu
    assert d.is_bot_check('https://www.google.com/sorry/index', HEADER + SIGNUP)


def test_google_result_quoting_merchant_verification():
    url = 'https://www.google.com/search?q=Density+Desserts&start=10'
    result = ('    - link "Untitled Yummies Desserts" [e1]:\n'
              '      - /url: /goto?url=opaque\n'
              '      - heading "Untitled" [level=3]\n'
              '    - button "About this result"\n'
              '  - generic:\n'
              '    - text: "To continue, we need to verify that you are not a robot."')
    assert not d.is_bot_check(url, result)
    assert d.is_bot_check(url, result + '\n  - dialog:\n    - text: Verify you are human.')
    assert d.is_bot_check(url, '- text: Our systems have detected unusual traffic.')


def test_placeholder_order_button_does_not_hide_real_ordering_link():
    snap = '- link "Order" [e7]:\n  - /url: #\n' + HEADER + SIGNUP
    content = d.readable_merchant_content(HOME, snap)
    assert d.first_party_ordering(HOME, content) == (True, '', LOCATOR)
