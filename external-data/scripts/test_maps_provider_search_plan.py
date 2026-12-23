"""Exercise the Maps fleet's search path using saved pickup and Locations snapshots."""
import json
from pathlib import Path
from urllib.parse import urlencode
from unittest.mock import Mock

import pytest

import google_maps_provider_session as session_module
from google_maps_provider_session import DiscoverySession, d, matches_search_page


FIXTURES = Path(__file__).parent / 'fixtures/maps-provider-search'
ENTRY = dict(id='einstein', source='google_maps', name='Einstein Bagels', street='5700 Mercury Drive',
             city='Dearborn', phone='3132719788', file_key='einstein')
ONLINE = 'Einstein Bagels 5700 Mercury Drive Dearborn order online'
DELIVERY = 'Einstein Bagels 5700 Mercury Drive Dearborn delivery'
RESULTS = '- heading "Search Results" [level=1]'


def serp(query, page=1):
    params = {'q': query}
    if page > 1:
        params['start'] = 10 * (page - 1)
    return 'https://www.google.com/search?' + urlencode(params)


def card(provider, url, address):
    return (f'- link "Einstein Bagels - Order online {provider} https://{provider}" [e51]:\n'
            f'    - /url: {url}\n    - heading "Einstein Bagels - Order online" [level=3]\n'
            f'  - button "About this result" [e52]\n  - text: Order from Einstein Bagels at {address}.')


class SearchTab:
    tab_id = 'saved-page'

    def __init__(self, pages):
        self.pages = pages
        self.url = ''
        self.queries = []
        self.clicks = []
        self.click_urls = {}

    def search(self, query):
        self.queries.append(query)
        self.load(serp(query))
        return self.snapshot()

    def load(self, url):
        self.url = url

    def snapshot(self):
        return self.url, self.pages[self.url]

    def current_url(self):
        return self.url

    def click(self, ref):
        self.clicks.append(ref)
        self.load(self.click_urls[ref])


def session_for(tmp_path, monkeypatch, tab):
    session = object.__new__(DiscoverySession)
    session.job, session.tab, session.client = tmp_path, tab, Mock()
    session.client.evaluate.return_value = ''
    monkeypatch.setattr(d, 'SNAPSHOT_DIR', tmp_path)
    monkeypatch.setattr(d, 'pause', lambda *_: None)
    monkeypatch.setattr(d, 'snapshot', lambda _: tab.snapshot())
    monkeypatch.setattr(d, 'search_google', lambda t, query: t.search(query))
    monkeypatch.setattr(d, 'inspect_first_party_site', lambda *args, **kwargs: (False, '', ''))
    monkeypatch.setattr(d, 'visit_external_link', lambda *args: ('', ''))
    monkeypatch.setattr(session, 'debug_screenshot', lambda *_: None)
    return session


def test_picker_with_closure_evidence_is_marked_for_review(tmp_path, monkeypatch):
    panel = (FIXTURES / 'einstein-locations.txt').read_text()
    pickup = (FIXTURES / 'einstein-pickup.txt').read_text()
    order = d.matching_location(ENTRY, panel).order
    next_link = f'\n- link "Next" [e99]:\n  - /url: {serp(ONLINE, 2)}'
    tab = SearchTab({serp(ONLINE): panel + next_link, serp(ONLINE, 2): RESULTS,
                     serp(DELIVERY): RESULTS, order.url: pickup})
    tab.click_urls = {'e99': serp(ONLINE, 2), order.ref: order.url}
    session = session_for(tmp_path, monkeypatch, tab)
    monkeypatch.setattr(d, 'address_matched_yelp_closure',
                        lambda entry, snap: 'CLOSED' if snap.startswith(panel) else None)
    monkeypatch.setattr(d, 'google_overview_closure', lambda *args: None)
    record, surfaces = session.investigate(ENTRY)
    assert record.result == 'pickup_chooser'
    assert any(s.get('label') == 'Conflicting closure evidence' and s['result'] == 'needs_review'
               for s in surfaces)
    assert 'review operating status' in record.note


def test_fleet_merges_all_three_serps_and_branch_pickup(tmp_path, monkeypatch):
    panel = (FIXTURES / 'einstein-locations.txt').read_text()
    pickup = (FIXTURES / 'einstein-pickup.txt').read_text()
    order = d.matching_location(ENTRY, panel).order
    toast = 'https://order.toasttab.com/online/einstein-bagels-dearborn'
    good = card('toasttab.com', toast, '5700 Mercury Dr, Dearborn')
    wrong = card('slicelife.com', 'https://slicelife.com/restaurants/mi/taylor/einstein-bagels/menu',
                 '999 Other Rd, Taylor')
    next_link = f'- link "Next" [e99]:\n  - /url: {serp(ONLINE, 2)}'
    tab = SearchTab({serp(ONLINE): panel + '\n' + next_link, serp(ONLINE, 2): RESULTS + '\n' + good,
                     serp(DELIVERY): RESULTS + '\n' + good + '\n' + wrong, order.url: pickup})
    tab.click_urls = {'e99': serp(ONLINE, 2), order.ref: order.url}
    session = session_for(tmp_path, monkeypatch, tab)

    record, surfaces = session.investigate(ENTRY)

    assert tab.queries == [ONLINE, DELIVERY]
    assert tab.clicks == ['e99', order.ref]
    assert [(s['query'], s['page']) for s in surfaces if s['label'] == 'Google search'] == [
        (ONLINE, 1), (ONLINE, 2), (DELIVERY, 1)]
    assert record.result == 'pickup_chooser' and 'DoorDash' in record.platforms
    assert record.platforms.count('Toast') == 1 and 'Slice' not in record.platforms
    assert {(row['query'], row['search_page']) for row in record.provider_sources['Toast']} == {
        (ONLINE, 2), (DELIVERY, 1)}
    assert any(row['query'] == ONLINE and row['method'] == 'google_locations_chooser'
               for row in record.provider_sources['DoorDash'])
    assert [json.loads((tmp_path / path / 'evidence.json').read_text())['url']
            for path in session.evidence_paths[:3]] == [serp(ONLINE), serp(ONLINE, 2), serp(DELIVERY)]


def test_missing_or_unrelated_next_page_still_runs_delivery(tmp_path, monkeypatch):
    entry = {**ENTRY, 'street': '13736 Michigan Ave'}
    online = ONLINE.replace(ENTRY['street'], entry['street'])
    delivery = DELIVERY.replace(ENTRY['street'], entry['street'])
    wrong_query = f'- link "Next" [e9]:\n  - /url: {serp("Other Branch", 2)}'
    tab = SearchTab({serp(online): RESULTS + '\n' + wrong_query, serp(delivery): RESULTS})
    session = session_for(tmp_path, monkeypatch, tab)
    record, surfaces = session.investigate(entry)
    assert tab.queries == [online, delivery] and not tab.clicks
    assert record.result == 'resolution_failed'
    assert [(s['page'], s['result']) for s in surfaces if s['label'] == 'Google search'] == [
        (1, 'captured'), (2, 'unavailable'), (1, 'captured')]
    assert surfaces[1]['reason'] == 'no_verified_page_two_control'


@pytest.mark.parametrize('next_url,expected_error', [
    (serp(ONLINE), d.SearchSubmissionError), ('https://www.google.com/sorry/index', d.BotCheckError)])
def test_page_two_must_reach_correct_offset_or_stop(tmp_path, monkeypatch, next_url, expected_error):
    snap = RESULTS + f'\n- link "Next" [e9]:\n  - /url: {serp(ONLINE, 2)}'
    tab = SearchTab({serp(ONLINE): snap, 'https://www.google.com/sorry/index': 'Unusual traffic'})
    tab.click_urls['e9'] = next_url
    session = session_for(tmp_path, monkeypatch, tab)
    poll = session_module.poll_until
    monkeypatch.setattr(session_module, 'poll_until', lambda callback, **kw: poll(callback, timeout_s=0, **kw))
    with pytest.raises(expected_error):
        session.investigate(ENTRY)
    assert tab.queries == [ONLINE]
    assert len(session.evidence_paths) == 1


@pytest.mark.parametrize('url', [serp(ONLINE), serp(DELIVERY, 2), serp(ONLINE, 3),
                                 serp(ONLINE, 2).replace('www.google.com', 'example.com')])
def test_pagination_target_must_match_host_query_and_offset(url):
    assert not matches_search_page(url, ONLINE, 2)


def test_only_explicit_spelling_correction_with_same_location_can_paginate(tmp_path, monkeypatch):
    entry = {**ENTRY, 'name': 'Mexican Fiesta - Dearborn Hgts.', 'street': '24310 Ford Rd', 'city': 'Dearborn Heights'}
    location = '24310 Ford Rd Dearborn Heights order online'
    query = f"{entry['name']} {location}"
    corrected = query.replace('Hgts.', 'Heights.')
    delivery = query.removesuffix('order online') + 'delivery'
    notice = (f'- text: These are results for\n  - button "{corrected}" [e3]\n'
              f'- text: Search instead for\n  - button "{query}" [e4]\n')
    next_link = f'- link "Next" [e9]:\n  - /url: {serp(corrected, 2)}'
    tab = SearchTab({serp(query): RESULTS + '\n' + notice + next_link, serp(corrected, 2): RESULTS,
                     serp(delivery): RESULTS})
    tab.click_urls['e9'] = serp(corrected, 2)
    session = session_for(tmp_path, monkeypatch, tab)
    results = list(session.search_pages(entry, []))
    assert [(q, page) for q, page, _ in results] == [(query, 1), (query, 2), (delivery, 1)]
    assert results[1][2][0] == serp(corrected, 2)
    assert session_module.pagination_queries(query, notice.replace('24310', '99999', 1), location) == {query}


def test_page_two_url_with_old_results_is_not_a_second_capture(tmp_path, monkeypatch):
    snap = RESULTS + f'\n- link "Next" [e9]:\n  - /url: {serp(ONLINE, 2)}'
    tab = SearchTab({serp(ONLINE): snap, serp(ONLINE, 2): snap})
    tab.click_urls['e9'] = serp(ONLINE, 2)
    session = session_for(tmp_path, monkeypatch, tab)
    poll = session_module.poll_until
    monkeypatch.setattr(session_module, 'poll_until', lambda read, **kw: poll(read, timeout_s=0, **kw))
    with pytest.raises(d.SearchSubmissionError):
        session.investigate(ENTRY)
    assert len(session.evidence_paths) == 1


@pytest.mark.parametrize('family_count,with_next', [(2, True), (3, True), (4, True), (3, False)])
def test_delivery_pagination_uses_its_own_distinct_organic_providers(tmp_path, monkeypatch, family_count, with_next):
    address = '5700 Mercury Dr, Dearborn'
    hosts = ['grubhub.com', 'doordash.com', 'ubereats.com', 'toasttab.com']
    cards = [card(host, f'https://{host}/store/einstein-bagels', address) for host in hosts]
    delivery = [RESULTS, *cards[:family_count], cards[0],
                card('seamless.com', 'https://seamless.com/menu/einstein-bagels', address),
                card('postmates.com', 'https://postmates.com/store/other-place', address)
                .replace('Einstein Bagels', 'Another Cafe'),
                '- text: "Order:"\n  - link "clover.com" [e8]:\n    - /url: https://clover.com/online-ordering/einstein']
    if with_next:
        delivery.append(f'- link "Next" [e71]:\n  - /url: {serp(DELIVERY, 2)}')
    extra = card('slicelife.com', 'https://slicelife.com/restaurants/mi/dearborn/einstein-bagels/menu', address)
    tab = SearchTab({serp(ONLINE): '\n'.join([RESULTS, *cards, f'- link "Next" [e70]:\n  - /url: {serp(ONLINE, 2)}']),
                     serp(ONLINE, 2): RESULTS, serp(DELIVERY): '\n'.join(delivery),
                     serp(DELIVERY, 2): RESULTS + '\n' + extra})
    tab.click_urls = {'e70': serp(ONLINE, 2), 'e71': serp(DELIVERY, 2)}
    session = session_for(tmp_path, monkeypatch, tab)
    record, surfaces = session.investigate(ENTRY)

    decision, = [s for s in surfaces if s['label'] == 'Delivery pagination']
    assert decision['page_one_providers'] == sorted(['Grubhub', 'DoorDash', 'Uber Eats', 'Toast'][:family_count])
    assert decision['result'] == ('requested_page_two' if family_count >= 3 else 'skipped_page_two')
    captured = family_count >= 3 and with_next
    assert tab.queries == [ONLINE, DELIVERY]
    assert tab.clicks == (['e70', 'e71'] if captured else ['e70'])
    assert ('Slice' in record.platforms) == captured
    if captured:
        evidence, = record.provider_sources['Slice']
        assert (evidence['query'], evidence['search_page']) == (DELIVERY, 2)
    if not with_next:
        missing, = [s for s in surfaces if s.get('reason') == 'no_verified_page_two_control']
        assert (missing['query'], missing['page']) == (DELIVERY, 2)
        assert DELIVERY in record.note and ONLINE not in record.note
