"""Regression tests for safe Camofox worker-tab handling.

These tests deliberately use no live browser or Google request.
"""

from __future__ import annotations

import importlib.util
import re
import sys
from pathlib import Path

import pytest


ROOT = Path(__file__).resolve().parent
MODULE_PATH = ROOT / "google_provider_discovery.py"
ORDER_FIXTURES = ROOT / 'external-data/scripts/fixtures/google-provider-discovery'


def ordering_fixture(name):
    return (ORDER_FIXTURES / f'einstein-{name}.txt').read_text()


def einstein_entry(**changes):
    return {'name': 'Einstein Bagels', 'city': 'Dearborn', 'id': '9719654210',
            'street': '5700 Mercury Drive', 'phone': '+1-313-271-9788', **changes}


def test_directory_excludes_bbox_spillover_without_requiring_country_on_michigan_rows(monkeypatch, tmp_path):
    import json
    d=load_module()
    path=tmp_path/'directory.jsonl'
    tags=[
        {'name':'Local Grill','addr:city':'Dearborn'},
        {'name':'Burger 67','addr:city':'Amherstburg','addr:province':'Ontario'},
        {'name':'Bullseye Pizza','addr:postcode':'N9V 1Z9'},
    ]
    path.write_text(''.join(json.dumps({'id':str(i),'lat':42.2,'lon':-83.2,'tags':t})+'\n'
                            for i,t in enumerate(tags)))
    monkeypatch.setattr(d,'DIRECTORY',path)
    assert [r['name'] for r in d.load_directory()]==['Local Grill']


def fast_ordering_poll(discovery, monkeypatch):
    original = discovery.poll_until
    monkeypatch.setattr(discovery, 'poll_until',
                        lambda read, **kwargs: original(read, timeout_s=.05, poll_s=.001, **kwargs))


class LocationsTab:
    """Native-input model driven by captured snapshots, never by live Google."""
    def __init__(self, discovery, *, search=None, viewer_url=None, challenge=False, initial_mode='pickup'):
        self.d = discovery
        # The cached resolver refs are intentionally stale before the click.
        self.search = (search or ordering_fixture('locations')).replace('[f2e', '[f99e')
        self.card = discovery.matching_location(einstein_entry(), self.search)
        self.viewer_url = viewer_url or self.card.order.url
        self.state = 'search'
        self.initial_mode = initial_mode
        self.challenge = challenge
        self.clicks = []

    def snapshot(self):
        if self.state == 'search':
            return 'https://www.google.com/search?q=einstein+bagels', self.search
        if self.challenge:
            return 'https://www.google.com/sorry/index', 'Our systems have detected unusual traffic'
        return self.viewer_url, ordering_fixture(self.state)

    def click(self, ref):
        self.clicks.append(ref)
        if self.state == 'search':
            assert ref == self.card.order.ref  # Never branch A, C, or stale f2 refs.
            self.state = self.initial_mode
        else:
            assert self.state == 'delivery'
            assert ref == self.d.find_button(ordering_fixture(self.state), 'Pickup')
            self.state = 'pickup'


def load_module():
    spec = importlib.util.spec_from_file_location("google_provider_discovery_test", MODULE_PATH)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def test_custom_menufy_chooser_domain_deduplicates_pickup_and_delivery_fee_labels():
    d = load_module()
    url = 'https://www.OrderTheSushiBarTaylor.com'
    labels = ['Menufy Service fee $2.49 Ready in 20 min',
              'Menufy Service fee $2.49 · Delivery fee $4.99–$4.99 Delivers in 30 min']
    assert {d.canonical_platform(url, label) for label in labels} == {'Menufy'}


def test_heartland_merchant_ordering_domain_is_recognized_without_matching_generic_or_lookalike_domains():
    d = load_module()
    assert d.canonical_platform('https://samisconeyisland.hrpos.heartland.us/menu',
                                'heartland.us') == 'Heartland Restaurant'
    assert d.match_domain('https://www.heartland.us/', d.POS_DOMAINS) is None
    assert d.match_domain('https://hrpos.heartland.us.example.com/menu', d.POS_DOMAINS) is None


def test_external_source_ids_round_trip_without_becoming_osm_ids():
    d = load_module()
    record = d.Record(name='New Place', city='Detroit', result='no_chooser',
                      source='overture', source_id='gers-uuid', source_release='2026-10-21.0')
    assert record.osm_id == ''
    assert d.Record(**record.to_json()) == record
    legacy = d.Record(name='OSM Place', city='Detroit', result='no_chooser', osm_id='123')
    assert not {'source','source_id','source_release'} & legacy.to_json().keys()
    assert legacy.to_json()['osm_id'] == '123'


def test_custom_provider_domain_strips_observed_service_fee_metadata():
    d = load_module()
    assert d.canonical_platform('https://restaurant.example/order',
                                'BeyondMenu Service fees up to $0.99') == 'BeyondMenu'


def test_unknown_website_provider_deduplicates_fees_may_apply_metadata():
    d = load_module()
    assert d.canonical_platform('https://www.tvsdelidiner.com/order',
                                'tvsdelidiner.com Fees may apply') == 'tvsdelidiner.com'


def test_locations_card_matches_address_and_scopes_its_order_link():
    d = load_module()
    snapshot = ordering_fixture('locations')
    cards = d.location_cards(snapshot)
    assert len(cards) == 3
    card = d.matching_location(einstein_entry(), snapshot)
    assert card.name == 'Einstein Bros. Bagels'
    assert '5700 Mercury Dr, Dearborn' in card.address
    assert card.phone == '(313) 271-9788'
    assert card.order.ref == 'f2e245'
    assert '750 N Telegraph' not in card.snapshot and '47 Monroe' not in card.snapshot


@pytest.mark.parametrize('changes', [
    {'street': '9999 Mercury Drive'}, {'city': 'Dearborn Heights'},
    {'name': 'Unrelated Coffee'}, {'street': '', 'phone': ''},
])
def test_locations_refuse_wrong_or_insufficient_location_identity(changes):
    d = load_module()
    assert d.matching_location(einstein_entry(**changes), ordering_fixture('locations')) is None


def test_locations_phone_fallback_cannot_override_a_contradictory_address():
    d = load_module()
    assert d.matching_location(einstein_entry(street=''), ordering_fixture('locations')).order.ref == 'f2e245'
    assert d.matching_location(einstein_entry(street='9999 Mercury Dr'), ordering_fixture('locations')) is None


def test_locations_refuse_two_matching_branches_instead_of_picking_first():
    d = load_module()
    ambiguous = ordering_fixture('locations').replace('750+N+Telegraph+Rd', '5700+Mercury+Dr')
    assert d.matching_location(einstein_entry(), ambiguous) is None


def test_ambiguous_locations_cannot_pass_a_loose_panel_identity_check(monkeypatch):
    d = load_module()
    ambiguous = ordering_fixture('locations').replace('750+N+Telegraph+Rd', '5700+Mercury+Dr')
    monkeypatch.setattr(d, 'panel_matches_target', lambda *args: True)
    assert not d.restaurant_matches_target(einstein_entry(), ambiguous)
    assert d.restaurant_matches_target(einstein_entry(), '- heading "Single panel" [level=2]')


def test_unmatched_locations_do_not_fall_back_to_another_branches_organic_links(monkeypatch):
    d = load_module()
    monkeypatch.setattr(d, 'organic_platforms', lambda *args: pytest.fail('Other branches cannot contribute'))
    result = d.investigate(object(), einstein_entry(street='9999 Mercury Drive'),
                          cached=('https://www.google.com/search', ordering_fixture('locations')))
    assert result.result == 'resolution_failed' and not result.platforms


def test_locations_ignore_order_links_outside_the_locations_section():
    d = load_module()
    no_section = ordering_fixture('locations').replace('Locations:', 'Nearby web results:')
    assert d.location_cards(no_section) == []
    foreign = ordering_fixture('locations').replace('https://www.google.com/searchviewer/',
                                                  'https://google.com.attacker.example/searchviewer/')
    assert d.matching_location(einstein_entry(), foreign).order is None


@pytest.mark.parametrize('mode,expected', [
    ('pickup', {'DoorDash', 'Seamless', 'Grubhub', 'Uber Eats', 'Postmates', 'locations.einsteinbros.com'}),
    ('delivery', {'DoorDash', 'Seamless', 'Grubhub', 'Uber Eats', 'Postmates'}),
])
def test_standalone_picker_parses_saved_provider_links_without_a_dialog(mode, expected):
    d = load_module()
    snap = ordering_fixture(mode)
    card = d.matching_location(einstein_entry(), ordering_fixture('locations'))
    assert d.dialog_links(snap) == []
    links = d.ordering_provider_links(card.order.url, snap)
    actual = {d.domain_of(link.url) if 'Business website' in link.text else
              d.canonical_platform(link.url, link.text) for link in links}
    assert actual == expected
    assert d.selected_order_mode(snap) == mode.title()


def test_standalone_provider_parser_rejects_other_pages_and_outside_links():
    d = load_module()
    snap = ordering_fixture('pickup')
    assert d.ordering_provider_links('https://www.google.com/search?q=einstein', snap) == []
    assert d.ordering_provider_links('https://attacker.example/searchviewer/42', snap) == []
    url = d.matching_location(einstein_entry(), ordering_fixture('locations')).order.url
    assert d.ordering_provider_links(url, snap.replace('Place order with:', 'Unrelated links:')) == []
    # Same body, different container: a footer or ordinary web link is not a provider.
    footer = '\n  - generic [e900]:\n    - link "Unrelated site" [e901]:\n      - /url: https://unrelated.example/\n'
    assert len(d.ordering_provider_links(url, snap + footer)) == 6


def test_resolver_accepts_matching_locations_on_first_search(monkeypatch):
    d = load_module()
    calls = []
    snap = ordering_fixture('locations')
    monkeypatch.setattr(d, 'search_google', lambda tab, query:
                        calls.append(query) or ('https://www.google.com/search?q=einstein', snap))
    monkeypatch.setattr(d, 'pause', lambda *args: pytest.fail('No retry should be needed'))
    assert d.resolve_restaurant(object(), einstein_entry())[1] == snap
    assert len(calls) == 1


@pytest.mark.parametrize(('initial_mode', 'clicks'), [('pickup', 1), ('delivery', 2)])
def test_locations_reads_only_pickup_with_its_query_and_branch(monkeypatch, tmp_path, initial_mode, clicks):
    import json
    d = load_module()
    monkeypatch.setattr(d, 'SNAPSHOT_DIR', tmp_path)
    monkeypatch.setattr(d, 'pause', lambda *args: None)
    monkeypatch.setattr(d, 'save_state', lambda *args: pytest.fail('Classification must not publish state'))
    tab = LocationsTab(d, initial_mode=initial_mode)
    record = d.investigate(tab, einstein_entry(),
                           cached=('https://www.google.com/search?q=einstein', ordering_fixture('locations')))
    assert len(tab.clicks) == clicks and tab.clicks[0] == 'f99e245'
    assert set(record.platforms) == {'DoorDash', 'Seamless', 'Grubhub', 'Uber Eats', 'Postmates', 'einsteinbros.com'}
    assert len(record.providers) == 6
    assert record.result == 'pickup_chooser' and record.osm_id == '9719654210'
    assert record.doordash and record.pos == 'einsteinbros.com' and not record.pos_identified
    assert 'Locations Order link' in record.note and 'observed modes: Pickup.' in record.note
    receipt = json.loads(d.snapshot_path(record.name, record.city, 'locations-providers').with_suffix('.json').read_text())
    assert [len(mode['providers']) for mode in receipt['modes']] == [6]
    assert receipt['incomplete'] == []
    assert not d.read_snapshot(record.name, record.city, 'locations-delivery')
    assert set(record.provider_sources) == set(record.platforms)
    for sources in record.provider_sources.values():
        row, = sources
        assert (row['query'], row['method'], row['mode']) == ('einstein bagels', 'google_locations_chooser', 'Pickup')
        assert row['source_url'] == tab.viewer_url and row['control'] == 'Locations Order'


def test_other_locations_closure_cannot_close_the_matching_restaurant(monkeypatch, tmp_path):
    d = load_module()
    monkeypatch.setattr(d, 'SNAPSHOT_DIR', tmp_path)
    monkeypatch.setattr(d, 'pause', lambda *args: None)
    snap = ordering_fixture('locations').replace('Closed · Opens 5 AM Thu', 'Permanently closed')
    assert d.closure_status(snap, 'Einstein Bagels') == 'permanently_closed'
    tab = LocationsTab(d, search=snap)
    assert d.investigate(tab, einstein_entry(), cached=('https://www.google.com/search', snap)).result == 'pickup_chooser'


def test_facebook_closed_label_does_not_suppress_taste_the_smoke_ordering():
    d=load_module()
    snap=(ORDER_FIXTURES/'taste-the-smoke-open-panel.txt').read_text()
    assert d.panel_street_matches({'street':'35445 W Michigan Ave'},snap)
    assert d.find_order_button(snap)
    assert d.yelp_closed_title(snap,'Taste The Smoke') is None
    assert d.closure_status(snap,'Taste The Smoke') is None


def test_google_omitted_street_type_matches_without_phone():
    d=load_module()
    snap=(ORDER_FIXTURES/'halal-eatery-abbreviated-address.txt').read_text()
    entry={'name':'Halal Eatery','city':'Melvindale','street':'3822 Oakwood Blvd',
           'phone':'+13134066300','source':'overture'}
    assert d.restaurant_matches_target(entry,snap)
    assert d.panel_street_matches({**entry,'phone':''},snap)
    assert d.panel_street_matches({**entry,'phone':'3135550000'},snap)


def test_halal_eatery_opaque_google_results_retain_listing_providers_without_guessing_urls():
    d=load_module()
    snap=(ORDER_FIXTURES/'halal-eatery-abbreviated-address.txt').read_text()
    found=d.organic_provider_observations(snap,'Halal Eatery',city='Melvindale',street='3822 Oakwood Blvd')
    assert {r['platform'] for r in found}=={'DoorDash','Grubhub'}
    assert all(r['target_url']=='' and r['result_url'].startswith('/goto?') for r in found)
    assert d.organic_ordering_links(snap,'Halal Eatery',city='Melvindale',street='3822 Oakwood Blvd')==('','','')


def test_organic_redirect_domains_require_a_real_provider_source_and_matching_restaurant():
    d=load_module()
    snap='''- link "Order Local Grill Dearborn DoorDash https://www.doordash.com › store › local" [e1]:
  - /url: /goto?url=opaque
- button "About this result" [e13]
- link "Review of DoorDash https://www.example.org" [e2]:
  - /url: /goto?url=opaque
- link "Order Other Diner Grubhub https://www.grubhub.com" [e3]:
  - /url: /goto?url=opaque
- link "Local Grill got a review on Uber Eats" [e4]:
  - /url: /goto?url=opaque
- link "Local Grill https://www.grubhub.com.evil.test" [e5]:
  - /url: /goto?url=opaque
- link "Local Grill Toast https://www.toasttab.com" [e6]:
  - /url: https://example.org/goto?url=opaque
- link "Order Local Grill Toast" [e7]:
  - /url: /url?q=https%3A%2F%2Fwww.toasttab.com%2Flocal-grill
- button "About this result" [e14]
- link "Order Local Grill Ohio Grubhub https://www.grubhub.com › Ohio" [e8]:
  - /url: /goto?url=opaque
- link "Local Grill Chocolate 150g Dearborn DoorDash https://www.doordash.com › products › chocolate" [e9]:
  - /url: /goto?url=opaque
- link "Local Grill Delivery in Dearborn Grubhub https://www.grubhub.com › Chains › Local Grill" [e10]:
  - /url: /goto?url=opaque
- link "Local Grill snack Dearborn" [e11]:
  - /url: /url?q=https%3A%2F%2Fwww.doordash.com%2Fproducts%2Fsnack
- link "Local Grill delivery in Dearborn" [e12]:
  - /url: /url?q=https%3A%2F%2Fwww.grubhub.com%2Fchains%2Flocal-grill
'''
    assert set(d.organic_platforms(snap,'Local Grill',city='Dearborn'))=={'DoorDash','Toast'}
    assert d.organic_ordering_links(snap,'Local Grill',city='Dearborn')==('','https://www.toasttab.com/local-grill','Toast')


def test_a_conflicting_google_street_type_is_not_an_omission():
    d=load_module()
    snap=(ORDER_FIXTURES/'halal-eatery-abbreviated-address.txt').read_text()
    snap=snap.replace('3822 Oakwood, Melvindale','3822 Oakwood Rd, Melvindale')
    assert not d.panel_street_matches({'city':'Melvindale','street':'3822 Oakwood Blvd',
                                      'phone':'+13134066300'},snap)


def test_closure_requires_business_evidence_and_google_controls_take_precedence():
    d=load_module()
    facebook='- link "Taste the Smoke BBQ in Wayne is a must-visit Facebook · CLOSED" [e1]:\n  - /url: https://www.facebook.com/groups/example\n'
    assert d.closure_status(facebook,'Taste The Smoke') is None
    yelp='- link "Taste the Smoke BBQ - CLOSED - Yelp" [e1]:\n  - /url: https://www.yelp.com/biz/taste-the-smoke-wayne\n'
    assert d.closure_status(yelp,'Taste The Smoke')=='permanently_closed'
    order='- button "Order pickup" [e2]\n'
    assert d.closure_status(yelp+order,'Taste The Smoke') is None
    assert d.closure_status(order+'- button "Temporarily closed" [e3]\n','Taste The Smoke')=='temporarily_closed'
    assert d.closure_status('- text: Is Taste The Smoke permanently closed?\n','Taste The Smoke') is None


def test_unresolved_panel_can_use_address_matched_yelp_closure(monkeypatch, tmp_path):
    d = load_module()
    entry = {'id': 'bellacinos', 'name': "Bellacino's Pizza & Grinders",
             'street': '17064 Fort Street', 'city': 'Wyandotte'}
    title = "BELLACINO'S PIZZA & GRINDERS - CLOSED - Yelp"
    snapshot = f"""
      - listitem:
        - generic:
          - link "{title}" [e1]:
            - /url: /goto?url=yelp-listing
          - button "About this result" [e2]
          - generic [e3]: 17064 Fort St, Wyandotte, Michigan - Pizza
      - listitem:
        - generic:
          - link "Another result" [e4]:
            - /url: /goto?url=other-listing
          - generic [e5]: 17064 Fort St, Wyandotte, Michigan
    """
    assert d.address_matched_yelp_closure(entry, snapshot) == title
    assert d.address_matched_yelp_closure(entry, snapshot.replace('17064 Fort St', '17063 Fort St', 1)) is None
    assert d.address_matched_yelp_closure(entry, snapshot.replace('Wyandotte', 'Riverview', 1)) is None
    assert d.address_matched_yelp_closure(entry, snapshot.replace(' - CLOSED', ' menu photos')) is None
    assert d.address_matched_yelp_closure({**entry, 'name': "Bellacino's Bakery"}, snapshot) is None

    class UnresolvedTab:
        tab_id = 'tab'
        def snapshot(self):
            return 'https://www.google.com/search', snapshot

    monkeypatch.setattr(d, 'resolve_restaurant', lambda *_: None)
    monkeypatch.setattr(d, 'SNAPSHOT_DIR', tmp_path)
    result = d.investigate(UnresolvedTab(), entry)
    assert result.result == 'permanently_closed'
    assert result.osm_id == entry['id']
    assert not result.platforms


def test_closure_can_come_from_address_matched_yelp_description():
    d = load_module()
    entry = {'name': "Papa Romano's", 'street': '2041 Middlebelt Rd', 'city': 'Garden City'}
    snapshot = '''
    - generic:
      - generic:
        - link "Papa Romano's - Garden City, MI Yelp" [e1]:
          - /url: /goto?url=yelp-listing
          - heading "Papa Romano's - Garden City, MI" [level=3] [e2]
        - button "About this result" [e3]
      - generic:
        - emphasis [e4]: PAPA ROMANO'S
        - text: "- CLOSED - Updated November 2026 -"
        - emphasis [e5]: 2041 Middlebelt Rd
        - text: ", Garden City, MI 48135"
    '''
    assert d.address_matched_yelp_closure(entry, snapshot) == "PAPA ROMANO'S - CLOSED"
    assert d.address_matched_yelp_closure(entry, snapshot.replace('2041 Middlebelt Rd', '2042 Middlebelt Rd')) is None
    assert d.address_matched_yelp_closure(entry, snapshot.replace('CLOSED -', 'CLOSED UNTIL FRIDAY -')) is None
    assert d.address_matched_yelp_closure(entry, snapshot.replace('Yelp', 'MapQuest')) is None
    assert d.address_matched_yelp_closure(entry, snapshot.replace("emphasis [e4]: PAPA ROMANO'S", "emphasis [e4]: Another business")) is None
    location_description = re.sub(
        r"- emphasis \[e4\]: PAPA ROMANO'S\n\s*- text: .*",
        r"- text: CLOSED in Garden City, Yelpers report this location has closed.", snapshot)
    assert d.address_matched_yelp_closure(entry, location_description) == (
        'CLOSED in Garden City, Yelpers report this location has closed.')
    assert d.address_matched_yelp_closure(
        entry, location_description.replace('CLOSED in Garden City', 'CLOSED in Livonia')) is None
    assert d.address_matched_yelp_closure(
        entry, location_description.replace('Yelpers report this location has closed.', 'opens at 11 AM.')) is None
    assert d.address_matched_yelp_closure(
        entry, location_description.replace('2041 Middlebelt Rd', '2042 Middlebelt Rd')) is None


def test_panel_closure_recovers_omitted_street_direction(monkeypatch, tmp_path):
    d = load_module()
    entry = {'id': 'shaheya', 'name': 'Shaheya Restaurant', 'street': '601 S Schaefer Hwy',
             'city': 'Detroit', 'source': 'foursquare'}
    result_url = 'https://www.google.com/search?q=shaheya'
    snapshot = '''
    - main:
      - generic:
        - generic:
          - link "Shaheya Restaurant MapQuest" [e1]:
            - /url: /goto?url=shaheya-mapquest
            - heading "Shaheya Restaurant" [level=3] [e2]
          - button "About this result" [e3]
        - generic:
          - emphasis [e4]: 601 South Schaefer Highway
          - text: ", Detroit, MI 48217"
      - generic:
        - heading "Shaheya Restaurant" [level=2] [e5]
        - button "Permanently closed" [e6]
        - generic:
          - link "Address" [e7]
          - text: 601 Schaefer Hwy, Detroit, MI 48217
    '''
    assert d.panel_closure_with_omitted_direction(entry, snapshot) == ('permanently_closed', 'Shaheya Restaurant')
    assert d.panel_closure_with_omitted_direction(
        entry, snapshot.replace('Permanently closed', 'Temporarily closed')) == ('temporarily_closed', 'Shaheya Restaurant')
    for changed in (
        snapshot.replace('601 Schaefer Hwy', '601 N Schaefer Hwy'),
        snapshot.replace('601 South Schaefer Highway', '601 North Schaefer Highway'),
        snapshot.replace('601 South Schaefer Highway', '602 South Schaefer Highway'),
        snapshot.replace('"Shaheya Restaurant MapQuest"', '"Another Restaurant MapQuest"'),
        snapshot.replace('"Permanently closed"', '"Open"'),
        snapshot.replace('button "Permanently closed" [e6]', 'text: permanently closed'),
    ):
        assert d.panel_closure_with_omitted_direction(entry, changed) is None

    class UnresolvedTab:
        tab_id = 'tab'
        def snapshot(self):
            return result_url, snapshot

    monkeypatch.setattr(d, 'resolve_restaurant', lambda *_: None)
    monkeypatch.setattr(d, 'SNAPSHOT_DIR', tmp_path)
    record = d.investigate(UnresolvedTab(), entry)
    assert record.result == 'permanently_closed' and not record.platforms
    assert d.read_snapshot(entry['name'], entry['city'], 'google-closure') == (result_url, snapshot)


def test_yelp_closure_retains_earlier_result_with_apostrophe_free_title(monkeypatch, tmp_path):
    d = load_module()
    entry = {'id': 'adelitas', 'name': 'Adelita’s Mexican Cocina', 'street': '19458 Van Horn Rd', 'city': 'Woodhaven'}
    title = 'ADELITAS MEXICAN COCINA - CLOSED'
    snapshot = f"""
    - generic [e1]:
      - generic [e2]:
        - link "{title} Yelp https://www.yelp.com › Restaurants › Mexican" [e3]:
          - /url: /goto?url=yelp-listing
          - heading "{title}" [level=3] [e4]
          - generic [e5]: Yelp
        - button "About this result" [e6]
      - generic [e7]:
        - text: 19458 Van Horn Rd,
        - emphasis [e8]: Woodhaven
        - text: ", MI"
    """
    assert d.address_matched_yelp_closure(entry, snapshot) == title
    assert d.address_matched_yelp_closure(entry, snapshot.replace('Yelp', 'Example').replace('yelp.com', 'example.com')) is None
    assert d.address_matched_yelp_closure(entry, snapshot.replace('CLOSED', 'CLOSED UNTIL FRIDAY')) is None
    assert d.address_matched_yelp_closure(entry, snapshot.replace('19458 Van Horn Rd', '19457 Van Horn Rd')) is None
    assert d.address_matched_yelp_closure(entry, snapshot.replace('Woodhaven', 'Riverview')) is None

    url = 'https://www.google.com/search'
    attempts = iter(((url+'?q=name', ''), (url+'?q=city', snapshot), (url+'?q=address', '')))
    monkeypatch.setattr(d, 'search_google', lambda *args, **kwargs: next(attempts))
    monkeypatch.setattr(d, 'pause', lambda *args: None)
    monkeypatch.setattr(d, 'SNAPSHOT_DIR', tmp_path)

    class UnresolvedTab:
        tab_id = 'tab'
        def snapshot(self):
            return url+'?q=address', ''

    result = d.investigate(UnresolvedTab(), entry)
    assert result.result == 'permanently_closed'
    assert (tmp_path/'adelita-s-mexican-cocina-woodhaven.yelp-closure.txt').read_text().startswith(f'# url: {url}?q=city\n')


def test_locations_recheck_identity_before_clicking(monkeypatch, tmp_path):
    d = load_module()
    monkeypatch.setattr(d, 'SNAPSHOT_DIR', tmp_path)
    changed = ordering_fixture('locations').replace('5700+Mercury+Dr', '9999+Mercury+Dr')
    class ChangedTab:
        def snapshot(self):
            return 'https://www.google.com/search?q=einstein', changed
        def click(self, ref):
            pytest.fail('No other branch may be clicked')
    result = d.investigate(ChangedTab(), einstein_entry(),
                          cached=('https://www.google.com/search', ordering_fixture('locations')))
    assert result.result == 'resolution_failed' and not result.platforms


def test_locations_reject_provider_picker_for_a_different_place_id(monkeypatch, tmp_path):
    d = load_module()
    monkeypatch.setattr(d, 'SNAPSHOT_DIR', tmp_path)
    monkeypatch.setattr(d, 'pause', lambda *args: None)
    fast_ordering_poll(d, monkeypatch)
    wrong_url = d.location_cards(ordering_fixture('locations'))[0].order.url
    tab = LocationsTab(d, viewer_url=wrong_url)
    result = d.investigate(tab, einstein_entry(),
                          cached=('https://www.google.com/search', ordering_fixture('locations')))
    assert result.result == 'chooser_did_not_open' and not result.platforms
    assert len(tab.clicks) == 1


def test_mode_readiness_rejects_old_pickup_links_after_delivery_is_pressed(monkeypatch):
    d = load_module()
    fast_ordering_poll(d, monkeypatch)
    pending = ordering_fixture('pickup').replace('button "Pickup" [pressed]', 'button "Pickup"')
    pending = pending.replace('button "Delivery" [', 'button "Delivery" [pressed] [')
    url = d.matching_location(einstein_entry(), ordering_fixture('locations')).order.url
    snapshots = iter([(url, pending), (url, ordering_fixture('delivery'))])
    class Tab:
        def snapshot(self):
            return next(snapshots)
    _, _, links = d.wait_for_ordering_providers(Tab(), expected_viewer=url, mode='Delivery')
    assert len(links) == 5 and d._links_match_mode(links, 'Delivery')


def test_locations_challenge_handoff_stops_input_and_preserves_evidence(monkeypatch, tmp_path):
    d = load_module()
    monkeypatch.setattr(d, 'SNAPSHOT_DIR', tmp_path)
    monkeypatch.setattr(d, 'pause', lambda *args: None)
    tab = LocationsTab(d, challenge=True)
    with pytest.raises(d.BotCheckError):
        d.investigate(tab, einstein_entry(),
                      cached=('https://www.google.com/search', ordering_fixture('locations')))
    assert len(tab.clicks) == 1
    assert d.read_snapshot('Einstein Bagels', 'Dearborn', 'google-challenge')


def test_failed_switch_to_pickup_never_counts_delivery_or_retries(monkeypatch, tmp_path):
    import json
    d = load_module()
    monkeypatch.setattr(d, 'SNAPSHOT_DIR', tmp_path)
    monkeypatch.setattr(d, 'pause', lambda *args: None)
    class FailedPickupTab(LocationsTab):
        def click(self, ref):
            if self.state != 'search':
                self.clicks.append(ref)
                raise RuntimeError('POST /tabs/owned/click -> HTTP 504: session retained')
            super().click(ref)
    tab = FailedPickupTab(d, initial_mode='delivery')
    result = d.investigate(tab, einstein_entry(),
                          cached=('https://www.google.com/search', ordering_fixture('locations')))
    assert len(tab.clicks) == 2
    assert result.result == 'chooser_did_not_open' and not result.platforms
    assert not result.provider_sources
    receipt = json.loads(d.snapshot_path(result.name, result.city, 'locations-providers').with_suffix('.json').read_text())
    assert receipt['incomplete'] == ['Pickup: native action failed; not retried'] and not receipt['modes']


def test_matched_card_without_order_does_not_use_another_locations_order(monkeypatch, tmp_path):
    d = load_module()
    monkeypatch.setattr(d, 'SNAPSHOT_DIR', tmp_path)
    snap = ordering_fixture('locations').replace('- link "Order" [f2e245]', '- link "Unavailable" [f2e245]')
    class Tab:
        def snapshot(self):
            return 'https://www.google.com/search?q=einstein', snap
        def click(self, ref):
            pytest.fail('Another location must not be used')
    result = d.investigate(Tab(), einstein_entry(), cached=('https://www.google.com/search', snap))
    assert result.result == 'no_chooser' and not result.platforms


def test_current_official_frame_refs_keep_native_identity_and_parse_chooser_links():
    d=load_module()
    snapshot='''- combobox "Search" [active] [f1e49]
- button "Order pickup" [expanded] [f1e60] [cursor=pointer]
- dialog "Order online" [f1e70]:
  - link "Menufy Service fee $1.75" [f1e71] [cursor=pointer]:
    - /url: https://example.menufy.com/
  - link "DoorDash" [e72]:
    - /url: https://www.doordash.com/store/example-123/
'''
    assert d.find_search_box(snapshot)=='f1e49'
    assert d.find_order_button(snapshot)==('Order pickup','f1e60')
    links=d.dialog_links(snapshot)
    assert [(l.ref,l.url) for l in links]==[('f1e71','https://example.menufy.com/'),('e72','https://www.doordash.com/store/example-123/')]


def test_current_google_homepage_fixture_has_a_usable_native_search_ref():
    import json
    d=load_module()
    saved=ROOT/'artifacts/provider-discovery-until-tier3-20261111/homepage-debug.json'
    snapshot=json.loads(saved.read_text())['snapshot']['snapshot']
    assert d.find_search_box(snapshot)=='f1e49'


def test_open_tab_500_becomes_non_retryable_tab_open_error(monkeypatch: pytest.MonkeyPatch) -> None:
    discovery = load_module()
    calls: list[tuple[str, str]] = []

    def failed_request(method, path, body=None, timeout=30):
        calls.append((method, path))
        raise RuntimeError("POST /tabs -> HTTP 500: page.goto failed")

    monkeypatch.setattr(discovery, "_request", failed_request)

    with pytest.raises(discovery.TabOpenError, match="could not open"):
        discovery.open_tab("https://www.google.com/")

    assert calls == [("POST", "/tabs")]


def test_open_tab_preserves_proxy_on_context_conflict(monkeypatch: pytest.MonkeyPatch) -> None:
    discovery = load_module()
    monkeypatch.setenv("CAMOFOX_PROXY_HOST", "p.webshare.io")
    monkeypatch.setenv("CAMOFOX_PROXY_PORT", "80")
    monkeypatch.setenv("CAMOFOX_PROXY_USERNAME", "proxy-user")
    monkeypatch.setenv("CAMOFOX_PROXY_PASSWORD", "proxy-password")
    bodies: list[dict] = []

    def request(method, path, body=None, timeout=30):
        assert (method, path) == ("POST", "/tabs")
        bodies.append(body)
        if len(bodies) == 1:
            raise RuntimeError("POST /tabs -> HTTP 409: context override conflict")
        return {"tabId": "replacement-tab"}

    monkeypatch.setattr(discovery, "_request", request)

    assert discovery.open_tab("https://www.google.com/") == "replacement-tab"
    assert bodies[0]["proxy"] == {
        "host": "p.webshare.io",
        "port": 80,
        "username": "proxy-user",
        "password": "proxy-password",
    }
    assert bodies[1]["proxy"] == bodies[0]["proxy"]
    assert "geolocation" not in bodies[1]


def test_load_result_never_retries_after_unregistered_tab_open_failure(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    discovery = load_module()

    class FailedOpenTab:
        def __init__(self) -> None:
            self.loads = 0

        def load(self, _url: str) -> None:
            self.loads += 1
            raise discovery.TabOpenError("no worker tab")

    tab = FailedOpenTab()
    monkeypatch.setattr(discovery, "pause", lambda *_args, **_kwargs: None)

    with pytest.raises(discovery.TabOpenError):
        discovery.load_result(tab, "https://www.google.com/")

    assert tab.loads == 1


def test_main_does_not_record_a_restaurant_when_tab_open_fails(monkeypatch: pytest.MonkeyPatch) -> None:
    discovery = load_module()
    entry = {"name": "Example Restaurant", "city": "Detroit", "id": "example", "brand": ""}
    recorded: list[object] = []

    monkeypatch.setattr(discovery, "health", lambda: {"browserConnected": True})
    monkeypatch.setattr(discovery, "load_state", lambda: [])
    monkeypatch.setattr(discovery, "load_directory", lambda: [entry])
    monkeypatch.setattr(discovery, "pause", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(
        discovery,
        "investigate",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(discovery.TabOpenError("tab open failed")),
    )
    monkeypatch.setattr(discovery, "record_result", lambda *_args: recorded.append(_args))
    monkeypatch.setattr(discovery, "write_discovery_md", lambda *_args: None)
    monkeypatch.setattr(discovery, "write_candidates_md", lambda *_args: None)
    monkeypatch.setattr(sys, "argv", ["google_provider_discovery.py", "--limit", "1", "--seed", "1"])

    assert discovery.main() == 0
    assert recorded == []


def test_main_skips_an_unchecked_location_when_its_exact_name_was_already_checked(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    discovery = load_module()
    records = [
        discovery.Record(
            name="Detroit Wing Company", city="Taylor", result="pickup_chooser",
            checked_at="2026-09-10T00:00:00Z",
        ),
    ]
    directory = [
        {"name": "Detroit Wing Company", "city": "Woodhaven", "id": "dwc-woodhaven", "brand": ""},
        {"name": "Fresh Example", "city": "Southgate", "id": "fresh", "brand": ""},
    ]
    investigated: list[str] = []

    monkeypatch.setattr(discovery, "health", lambda: {"browserConnected": True})
    monkeypatch.setattr(discovery, "load_state", lambda: records)
    monkeypatch.setattr(discovery, "load_directory", lambda: directory)
    monkeypatch.setattr(discovery, "pause", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(
        discovery,
        "investigate",
        lambda _tab, entry: investigated.append(entry["name"]) or discovery.Record(
            name=entry["name"], city=entry["city"], result="no_chooser", checked_at="now",
        ),
    )
    monkeypatch.setattr(discovery, "record_result", lambda current, record: [*current, record])
    monkeypatch.setattr(discovery, "write_discovery_md", lambda *_args: None)
    monkeypatch.setattr(discovery, "write_candidates_md", lambda *_args: None)
    monkeypatch.setattr(sys, "argv", ["google_provider_discovery.py", "--limit", "1", "--target", "100"])

    assert discovery.main() == 0
    assert investigated == ["Fresh Example"]


def test_only_open_tab_id_requires_one_api_visible_tab(monkeypatch: pytest.MonkeyPatch) -> None:
    discovery = load_module()
    monkeypatch.setattr(discovery, "list_tabs", lambda: [{"tabId": "existing-tab"}])
    assert discovery.only_open_tab_id() == "existing-tab"

    monkeypatch.setattr(discovery, "list_tabs", lambda: [])
    with pytest.raises(RuntimeError, match="requires exactly one"):
        discovery.only_open_tab_id()


def test_chooser_business_website_counts_as_first_party_provider(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A direct site in Google's picker is ordering evidence, not decoration."""
    discovery = load_module()
    links = [
        discovery.Link(
            text="cameorestaurant.com Business website",
            ref="e2",
            url="https://cameorestaurant.com/order",
        ),
        discovery.Link(
            text="DoorDash",
            ref="e3",
            url="https://www.doordash.com/store/cameo",
        ),
    ]
    monkeypatch.setattr(discovery, "read_chooser", lambda *_args: ("https://www.google.com/search?q=cameo", "", links))

    class FakeTab:
        def click(self, _ref: str) -> None:
            pass

    record = discovery.investigate(
        FakeTab(),
        {"name": "Cameo Restaurant", "city": "Lincoln Park", "id": "example"},
        cached=("https://www.google.com/search?q=cameo", '- button "Order pickup" [e1]'),
    )

    assert record.providers == ["cameorestaurant.com Business website", "DoorDash"]
    assert record.platforms == ["cameorestaurant.com", "DoorDash"]
    assert record.pos == "cameorestaurant.com"
    assert record.pos_url == "https://cameorestaurant.com/order"
    assert not record.pos_identified
    assert record.doordash
    assert record.qualifies()


def test_search_google_returns_to_google_before_using_a_non_google_search_box(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A restaurant site's search field must never receive the Google query."""
    discovery = load_module()
    google_snapshot = '- textbox "Search" [e1]'
    loaded: list[str] = []

    class FakeTab:
        on_google = False
        submitted = False

        def alive(self) -> bool:
            return True

        def snapshot(self) -> tuple[str, str]:
            if self.submitted:
                return "https://www.google.com/search?q=new+restaurant", google_snapshot
            return ("https://www.google.com/" if self.on_google else
                    "https://polloslosgallosmi.com/order"), google_snapshot

        def click(self, ref: str) -> None:
            assert ref == "e1"

        def press(self, key: str) -> None:
            assert key in {"Control+A", "Backspace", "Enter"}
            if key == 'Enter':
                self.submitted = True

        def type(self, ref: str, text: str) -> None:
            assert ref == "e1"
            assert text == "new restaurant"

    tab = FakeTab()

    # Start on a restaurant page that also has a search field. The guard must
    # navigate to Google before interacting with that field.
    def load_result(_tab, url: str) -> tuple[str, str]:
        loaded.append(url)
        tab.on_google = True
        return "https://www.google.com/", google_snapshot

    monkeypatch.setattr(discovery, "load_result", load_result)
    monkeypatch.setattr(discovery, "pause", lambda *_args, **_kwargs: None)

    resolved, _ = discovery.search_google(tab, "new restaurant")

    assert loaded == ["https://www.google.com/"]
    assert resolved == "https://www.google.com/search?q=new+restaurant"


def test_next_google_search_uses_url_metadata_before_snapshotting_a_hung_site(monkeypatch):
    d = load_module()
    snapshot = '- textbox "Search" [e1]'
    loaded = []
    class Tab:
        on_google = False
        def alive(self):
            return True
        def current_url(self):
            return 'https://bishermarket.com/'
        def snapshot(self):
            assert self.on_google, 'Do not snapshot the stuck third-party page'
            return 'https://www.google.com/search?q=Next+Restaurant', snapshot
        def click(self, ref):
            assert ref == 'e1'
        def press(self, key):
            pass
        def type(self, ref, query):
            assert query == 'Next Restaurant'
    tab = Tab()
    def load_result(_tab, url):
        loaded.append(url)
        tab.on_google = True
        return url, snapshot
    monkeypatch.setattr(d, 'load_result', load_result)
    monkeypatch.setattr(d, 'pause', lambda *args: None)
    assert d.search_google(tab, 'Next Restaurant')[0].startswith('https://www.google.com/')
    assert loaded == ['https://www.google.com/']


@pytest.mark.parametrize('current_query', ["Piper's Restaurant", 'Other Restaurant', ''])
def test_city_retry_appends_only_to_the_expected_existing_name(monkeypatch, current_query):
    d = load_module()
    name = "Piper's Restaurant"
    query = name + ' Brownstown Township MI'
    url = 'https://www.google.com/'
    if current_query:
        url += 'search?' + d.urllib.parse.urlencode({'q': current_query})
    snap = '- textbox "Search" [e1]\n- button "Clear" [e2]'

    class Tab:
        value = current_query
        selected = False
        clicks = []
        keys = []
        typed = []
        submitted = False

        def alive(self):
            return True

        def snapshot(self):
            if self.submitted:
                return 'https://www.google.com/search?' + d.urllib.parse.urlencode({'q': self.value}), snap
            return url, snap

        def click(self, ref):
            self.clicks.append(ref)
            if ref == 'e2':
                self.value = ''
            else:
                # A focus click may select all; appending must collapse this.
                self.selected = True

        def press(self, key):
            self.keys.append(key)
            if key == 'Enter':
                self.submitted = True
            elif key == 'Control+End':
                self.selected = False
            elif len(key) == 1:
                self.value = ('' if self.selected else self.value) + key
                self.selected = False

        def type(self, ref, text):
            self.typed.append(text)
            self.value = text  # REST /type replaces, rather than appends.

    tab = Tab()
    monkeypatch.setattr(d, 'pause', lambda *args: None)
    monkeypatch.setattr(d.time, 'sleep', lambda *args: None)
    d.search_google(tab, query, append_to=name)
    assert tab.value == query
    assert tab.keys[-1] == 'Enter'
    if current_query == name:
        assert tab.clicks == ['e1']
        assert tab.typed == []
        assert tab.keys == ['Control+End', *' Brownstown Township MI', 'Enter']
    else:
        assert tab.typed == [query]
        assert 'e2' in tab.clicks


def test_resolver_requests_append_for_city_retry(monkeypatch):
    d = load_module()
    calls = []

    def search(tab, query, **kwargs):
        calls.append((query, kwargs))
        return 'https://www.google.com/search', 'matched' if len(calls) == 2 else ''

    monkeypatch.setattr(d, 'search_google', search)
    monkeypatch.setattr(d, 'pause', lambda *args: None)
    monkeypatch.setattr(d, 'restaurant_matches_target', lambda entry, snap: snap == 'matched')
    entry = {'name': "Piper's Restaurant", 'city': 'Brownstown Township'}
    assert d.resolve_restaurant(object(), entry)[1] == 'matched'
    assert calls == [
        ("Piper's Restaurant", {}),
        ("Piper's Restaurant Brownstown Township MI", {'append_to': "Piper's Restaurant"}),
    ]


@pytest.mark.parametrize('completion', ['homepage', 'stale_results', 'delayed', 'challenge'])
def test_search_submission_is_verified_before_classifying_a_restaurant(monkeypatch, completion):
    d = load_module()
    snap = '- combobox "Search" [e1]'
    homepage = ('https://www.google.com/?zx=123', snap)
    stale = ('https://www.google.com/search?q=Previous+Restaurant', snap)
    expected = ('https://www.google.com/search?q=New+Restaurant', snap)
    challenge = ('https://www.google.com/sorry/index', 'Our systems have detected unusual traffic')

    class Tab:
        submitted = False
        keys = []
        reads = 0

        def alive(self):
            return True

        def snapshot(self):
            if not self.submitted:
                return homepage
            self.reads += 1
            if completion == 'delayed':
                return [homepage, stale, expected][min(self.reads - 1, 2)]
            return {'homepage': homepage, 'stale_results': stale, 'challenge': challenge}[completion]

        def click(self, ref):
            assert ref == 'e1'

        def type(self, ref, text):
            assert text == 'New Restaurant'

        def press(self, key):
            self.keys.append(key)
            if key == 'Enter':
                self.submitted = True

    tab = Tab()
    original_poll = d.poll_until
    monkeypatch.setattr(d, 'poll_until', lambda read, **kwargs:
                        original_poll(read, **kwargs, timeout_s=1, max_attempts=3))
    monkeypatch.setattr(d, 'pause', lambda *args: None)
    monkeypatch.setattr(d.time, 'sleep', lambda *args: None)
    if completion == 'delayed':
        assert d.search_google(tab, 'New Restaurant') == expected
        assert tab.reads == 3
    elif completion == 'challenge':
        with pytest.raises(d.BotCheckError):
            d.search_google(tab, 'New Restaurant')
    else:
        monkeypatch.setattr(d, 'restaurant_matches_target', lambda *args:
                            pytest.fail('An unsubmitted query must never classify a restaurant'))
        with pytest.raises(d.SearchSubmissionError):
            d.resolve_restaurant(tab, {'name': 'New Restaurant', 'city': 'Detroit'})
        assert tab.reads == 3
    assert tab.keys.count('Enter') == 1  # Read polling never resubmits input.


def test_overture_panel_requires_labelled_street_even_when_name_and_city_match(monkeypatch):
    d = load_module()
    monkeypatch.setattr(d, 'panel_matches_target', lambda *args: True)
    entry = {'source': 'overture', 'name': 'Pizza Bella', 'city': 'Westland', 'street': '906 S Wayne Rd'}
    wrong = '''- generic [a]:
  - generic [b]:
    - link "Address" [c]:
      - /url: /search?q=bella+address
    - text: ":"
  - text: 8028 N Middlebelt Rd, Westland, MI 48185'''
    correct = wrong.replace('8028 N Middlebelt Rd', '906 South Wayne Road')
    assert not d.restaurant_matches_target(entry, wrong)
    assert d.restaurant_matches_target(entry, correct)
    assert not d.restaurant_matches_target(entry, '- text: 906 S Wayne Rd, Westland, MI')
    assert not d.restaurant_matches_target({**entry, 'source': 'osm'}, wrong)
    assert d.restaurant_matches_target({**entry, 'source': 'osm', 'street': ''}, wrong)
    # An AI summary can mention the source address above a different local panel.
    assert not d.restaurant_matches_target(entry, '- strong: "Address:"\n- text: 906 S Wayne Rd, Westland, MI\n' + wrong)


def test_panel_street_unit_conflict_is_not_accepted():
    d = load_module()
    snap = '''- generic [a]:
  - link "Address" [b]
  - text: 906 South Wayne Road, Suite B, Westland, MI 48185'''
    assert d.panel_street_matches({'street': '906 S Wayne Rd'}, snap)
    assert d.panel_street_matches({'street': '906 S Wayne Rd #B'}, snap)
    assert not d.panel_street_matches({'street': '906 S Wayne Rd Unit A'}, snap)
    assert not d.panel_street_matches({'street': '906 S Wayne Roadway'}, snap)


def test_vitara_uses_labelled_side_panel_city_instead_of_search_text():
    d = load_module()
    snap = (ORDER_FIXTURES / 'vitara-side-panel.txt').read_text()
    entry = {'source':'overture', 'name':"Vitara's Pizza", 'city':'Grosse Ile Township', 'street':'8535 Macomb St'}
    # Keep a misleading query phrase before the real panel, as on the live page.
    assert d.result_city(snap).casefold() == 'grosse ile township'
    assert d.restaurant_matches_target(entry, snap)
    assert d.find_order_button(snap)[0] in {'Order pickup', 'Order delivery'}
    assert d.restaurant_matches_target(entry, snap.replace('8535 Macomb St, Grosse Ile Township, MI 48138', '8535 Macomb St, Grosse Ile, MI 48138'))
    assert not d.restaurant_matches_target({**entry, 'street':'9999 Macomb St'}, snap)
    # Correct locality in the search/AI text cannot override a contradictory panel.
    wrong = snap.replace('8535 Macomb St, Grosse Ile Township, MI 48138', '8535 Macomb St, Independence, KY 41051')
    assert not d.restaurant_matches_target(entry, wrong)


def test_city_aliases_do_not_generically_merge_distinct_cities_and_townships():
    d = load_module()
    snap = '- generic [a]:\n  - link "Address" [b]\n  - text: 123 Main St, Plymouth Township, MI 48170'
    assert d.panel_address_matches_city(snap, 'Plymouth Township')
    assert not d.panel_address_matches_city(snap, 'Plymouth')


def test_organic_only_listing_uses_address_in_its_own_title_or_snippet():
    d = load_module()
    restaurant = {'id': 'sabs-id', 'name': 'Sabs Kitchen', 'city': 'Dearborn',
                  'street': '5703 Schaefer Road'}
    snapshot = """
      - link "Sabs Kitchen - 5703 Schaefer Rd Dearborn Grubhub https://www.grubhub.com › Dearborn" [e1]:
        - /url: /goto?url=example1
        - heading "Sabs Kitchen - 5703 Schaefer Rd Dearborn" [level=3]
      - button "About this result" [e2]
      - link "Sabs Kitchen - Order Online order.online https://order.online › store" [e3]:
        - /url: /goto?url=example2
        - heading "Sabs Kitchen - Order Online" [level=3]
      - button "About this result" [e4]
      - generic:
        - emphasis: 5703 Schaefer Road
        - text: in Dearborn
      - link "Sabs Kitchen Dearborn Seamless https://www.seamless.com › Dearborn" [e5]:
        - /url: /goto?url=unverified
      - button "About this result" [e6]
      - text: 5707 Schaefer Road in Dearborn.
      - link "Other Restaurant Dearborn https://www.seamless.com › Dearborn" [e7]:
        - /url: /goto?url=other
      - text: 5703 Schaefer Road in Dearborn.
    """
    result = d.address_matched_organic_listings(restaurant, snapshot)
    assert [r['platform'] for r in result] == ['DoorDash', 'Grubhub']
    assert all(not r['target_url'] for r in result)
    record = d.record_from_address_matched_listings(restaurant, result)
    assert record.result == 'organic_links_only'
    assert record.platforms == ['DoorDash', 'Grubhub'] and record.doordash


def test_address_matching_store_url_requires_corroborating_organic_result():
    d = load_module()
    restaurant = {'id': 'queso-id', 'name': 'Queso Mexican Grill', 'city': 'Wayne',
                  'street': '33970 Van Born Rd'}
    snapshot = """
      - link "Queso Mexican Grill Delivery Menu - Wayne Grubhub https://www.grubhub.com › Restaurants" [e1]:
        - /url: /goto?url=example
      - button "About this result" [e2]
    """
    grubhub = 'https://www.grubhub.com/restaurant/queso-mexican-grill-33970-van-born-rd-wayne/325715'
    assert not d.address_matched_organic_listings(restaurant, snapshot)
    direct = snapshot.replace('/goto?url=example', grubhub)
    result = d.address_matched_organic_listings(restaurant, direct)
    assert [(r['platform'], r['target_url']) for r in result] == [('Grubhub', grubhub)]
    assert not d.address_matched_organic_listings(restaurant, direct.replace('33970', '33971'))


def test_panel_phone_only_corroborates_the_address_in_its_own_section():
    d = load_module()
    entry = {'source':'foursquare','name':'Karma Coffee','city':'Wayne',
             'street':'35634 W Michigan Ave','phone':'7345550123'}
    address = ('- heading "Karma Coffee" [level=2] [e0]\n- generic:\n'
               '  - link "Address" [e1]\n  - text: 35634 Michigan Ave, Wayne, MI\n')
    phone = '- link "Phone: (734) 555-0123" [e2]:\n  - /url: tel:7345550123'
    assert d.restaurant_matches_target(entry, address+phone)
    assert d.restaurant_matches_target(entry, address)
    assert d.restaurant_matches_target(entry, address+'- heading "Another location" [level=3] [e3]\n'+phone)
    assert not d.restaurant_matches_target(entry, address.replace('35634 Michigan', '35634 E Michigan')+phone)


def test_foursquare_phone_uses_saved_source_id_address_and_unique_number(tmp_path, monkeypatch):
    d = load_module()
    monkeypatch.setattr(d, 'FOURSQUARE_EXPORTS', tmp_path)
    release = tmp_path/'2026-11-17'
    release.mkdir()
    (release/'downriver-food-places.csv').write_text(
        'fsq_place_id,address,locality,tel\na,100 West Road,Trenton,7345550100\n'
        'b,200 West Road,Trenton,7345550101\nc,300 West Road,Trenton,7345550101\n')
    entry = {'source':'foursquare','source_id':'a','street':'100 W Rd','city':'Trenton'}
    assert d.branch_phone(entry) == '7345550100'
    assert d.branch_phone({**entry,'street':'105 W Rd'}) == ''
    assert d.branch_phone({**entry,'city':'Detroit'}) == ''
    assert d.branch_phone({**entry,'source_id':'b','street':'200 W Rd'}) == ''
    assert d.branch_phone({**entry,'source':'osm'}) == ''
    assert d.branch_phone({**entry,'tel':'+1 734 555 0123'}) == '7345550123'
