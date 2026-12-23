"""Canonical output, time-of-day assessment and completion for whole-document Owner captures."""
from datetime import datetime, timedelta, timezone
import json

import pytest

from menu_capture_storage import atomic_json, read_artifact
from menu_daypart_policy import assess_owner_dayparting, collect_paired_daypart_assessments
from menu_matcher.adapters import load_menu
from orchestrate_owner_harvests import Target, batch_path, metrics
from owner_browser import OwnerBrowser
import owner_browser
from owner_contract import OwnerError, SCHEMA_VERSION, SOURCE_SCHEMA, bulk_receipt, verify_fulfillment
from owner_lifecycle import fresh
from owner_menu_data import location_listing, parse_menu, unpack
from parse_owner_menu import parse_capture
from scrape_owner_menu import selected_output, sibling, source_artifact
from test_owner_menu_data import fixture


def publish(root, name, *, limit=0, slot_hours=4):
    """Write the same files a successful worker leaves for one fixture storefront."""
    source = fixture(name)
    location = location_listing(unpack(source)[1])[0]
    target = Target(location['name'], location['city'], location['street_address'], source['documentUrl'])
    output = batch_path(root, target)
    output.parent.mkdir(parents=True, exist_ok=True)
    reference = source_artifact(output, source)
    source = json.loads(read_artifact(reference))  # The worker also publishes from the saved copy.
    catalog = parse_menu(source, location=location)
    from zoneinfo import ZoneInfo
    slot = (datetime.now(timezone.utc) + timedelta(hours=slot_hours)).astimezone(ZoneInfo(location['timezone']))
    slot = slot.replace(second=0, microsecond=0)
    fulfillment = verify_fulfillment({'mode': 'pickup', 'kind': 'scheduled', 'accepted_at': slot.isoformat(),
        'location_id': location['location_id'], 'street_address': location['street_address']}, catalog['identity'])
    acquired = min(datetime.now(timezone.utc), slot - timedelta(hours=1)).isoformat()
    receipt = bulk_receipt(identity=catalog['identity'], fulfillment=fulfillment,
                           source=reference, acquired_at=acquired)
    eligible = set(catalog['eligible_item_ids'])
    stage = {'schema_version': SCHEMA_VERSION, 'source_schema': SOURCE_SCHEMA, 'target_key': target.key,
             'requested_pickup_at': None, 'run_id': 'run', 'receipt': receipt, 'egress': {'verified': True},
             'native_evidence': {'pickupSelected': True, 'documentUrl': source['documentUrl'], 'pickupButtons': [
                 {'label': slot.strftime('Pickup time: %b %d, %I:%M %p'), 'disabled': False}]},
             'eligible_count': len(eligible),
             'validated_option_count': sum(i['item_id'] in eligible and i['options_complete'] for i in catalog['items'])}
    payload = selected_output(catalog, limit)
    capture = {'schema_version': SCHEMA_VERSION, 'source_schema': SOURCE_SCHEMA, 'provider': 'owner', 'run_id': 'run',
               'receipt': receipt, 'fulfillment': fulfillment,
               'selection': {'limit_items': limit, 'item_slug': None}, **payload}
    atomic_json(sibling(output, '.checkpoint.json'), stage)
    atomic_json(sibling(output, '.attempt.json'), {
        'target_key': target.key, 'requested_pickup_at': None, 'run_id': 'run', 'receipt': receipt,
        'status': 'complete' if payload['coverage']['served_menu_complete'] else 'partial',
        'stage': atomic_json(output.parent / 'receipts' / 'run.json', stage),
        'publication': atomic_json(output, capture)})
    return target, output, capture


@pytest.mark.parametrize('name,count', [('mi-pueblo', 111), ('pizza-connect', 121)])
def test_canonical_output_loads_with_shared_options_and_shown_prices(tmp_path, name, count):
    _, output, capture = publish(tmp_path, name)
    parsed = parse_capture(capture)
    path = tmp_path / 'parsed.json'
    path.write_text(json.dumps(parsed))
    items = load_menu(path, 'r', 'owner', 'pickup')
    assert len({item.id for item in items}) == count and parsed['source']['complete']
    shown = {row['item_id']: row['display_price_cents'] for row in capture['items']}
    assert all(item.price_cents == shown[item.id] for item in items)
    # Each source group is stored once however many items use it.
    references = [key for item in parsed['items'] for key in item['option_group_ids']]
    assert set(references) <= set(parsed['option_groups_table'])
    assert len(parsed['option_groups_table']) == len(capture['modifier_groups']) < len(references)
    for item in items:
        for group in item.options:
            assert isinstance(group, dict) and group['name'] and isinstance(group['options'], list)


def test_nested_groups_and_required_minimum_prices_survive(tmp_path):
    parsed = parse_capture(publish(tmp_path, 'pizza-connect')[2])
    table = parsed['option_groups_table']
    nested = [key for group in table.values() for option in group['options'] for key in option.get('nested_group_ids', [])]
    assert nested and set(nested) <= set(table)
    taco = next(row for row in parsed['items'] if row['name'] == 'Taco Pizza')
    assert (taco['base_price_cents'], taco['price_cents'], taco['price_basis']) == (0, 1199, 'required_minimum')


def test_parser_rejects_an_edited_publication(tmp_path):
    capture = publish(tmp_path, 'mi-pueblo')[2]
    capture['items'][0]['display_price_cents'] += 1
    with pytest.raises(OwnerError, match='invalid_publication'):
        parse_capture(capture)
    assert parse_capture(capture, validate=False)['items']
    older = publish(tmp_path / 'older', 'mi-pueblo')[2]
    del older['unlisted_items'], older['special_hours']  # Captured before these were recorded.
    assert parse_capture(older)['items']
    older['unlisted_items'] = [{'item_id': 'x', 'name': 'Invented', 'price_cents': 1}]
    with pytest.raises(OwnerError, match='invalid_publication'):
        parse_capture(older)


def test_time_of_day_assessment_uses_category_schedules(tmp_path):
    deal = assess_owner_dayparting(publish(tmp_path, 'pizza-connect')[2])
    assert deal.verdict == 'confirmed_dayparting' and deal.tier == 'A'
    assert deal.daypart_categories == ['Monday - Thursday Deal']
    assert {row['day'] for row in deal.windows_hint} == {'friday', 'saturday', 'sunday'}
    # Mi Pueblo's "Dinner" section is open all day, so its name alone proves nothing.
    assert assess_owner_dayparting(publish(tmp_path, 'mi-pueblo')[2]).verdict == 'no_dayparting'
    assert assess_owner_dayparting({'categories': [{'name': 'Dinner'}]}).verdict == 'confirmed_dayparting'
    assert assess_owner_dayparting({'categories': [{'name': 'Pizza'}]}).verdict == 'unknown'
    # Beirut Gardens leaves the menu hours blank and repeats the same hours on every section.
    def schedule(end):
        return {'monday': {'open': True, 'hours': [{'start': '10:00 AM', 'end': end}]}}
    blank = {'monday': {'open': True, 'hours': []}}
    same = [{'name': name, 'declared_hours': schedule('8:45 PM')} for name in ('Burgers', 'Kids', 'Sides')]
    assert assess_owner_dayparting({'declared_hours': blank, 'categories': same}).verdict == 'no_dayparting'
    lunch = {'name': 'Boxes', 'declared_hours': schedule('3:00 PM')}
    assert assess_owner_dayparting({'declared_hours': blank, 'categories': [lunch, *same]}).daypart_categories == ['Boxes']
    hidden = [{'item_id': 'x', 'name': 'Burritos After Lunch', 'price_cents': 1100}]
    held = assess_owner_dayparting({'declared_hours': blank, 'categories': same, 'unlisted_items': hidden})
    assert (held.verdict, held.reasons) == ('unknown', ['owner_unlisted_daypart_items:1'])
    drift = {'inventories': {'a': {'categories': {'1': 'Pizza', '2': 'Lunch'}}, 'b': {'categories': {'1': 'Pizza'}}}}
    assert assess_owner_dayparting({'categories': [{'name': 'Pizza'}]}, history=drift).daypart_categories == ['Lunch']


def test_owner_section_note_with_a_clock_limit_counts_as_time_of_day():
    week = {day: {'open': True, 'hours': []} for day in ('monday', 'tuesday')}
    def store(note):
        return assess_owner_dayparting({'declared_hours': week, 'categories': [
            {'name': 'Tacos', 'declared_hours': week}, {'name': 'Specials', 'declared_hours': week, 'description': note}]})
    lunch = store('Lunches Served Tuesday thru Friday until 3 p.m. Add $1.00 after 3 p.m.')
    assert lunch.verdict == 'confirmed_dayparting' and lunch.daypart_categories == ['Specials']
    assert lunch.windows_hint[0]['note'].startswith('Lunches Served')
    assert store('Available 11am-3pm').verdict == 'confirmed_dayparting'
    for plain in (None, 'Served after 12 hours in the smoker', 'Comes with 2 to 3 sides', '10 piece or 20 piece'):
        assert store(plain).verdict == 'no_dayparting'


def test_owner_assessment_is_shared_with_paired_providers(tmp_path):
    target, output, _ = publish(tmp_path / 'owner_spike', 'pizza-connect')
    slug = output.name.rsplit('-', 1)[0]
    found = collect_paired_daypart_assessments(slug, menu_scraping_root=tmp_path)
    assert [(row.provider, row.verdict) for row in found] == [('owner', 'confirmed_dayparting')]


def test_finished_menu_stays_complete_after_its_pickup_slot(tmp_path):
    target, output, capture = publish(tmp_path, 'mi-pueblo', slot_hours=-2)
    assert metrics(output, target)['menu_complete']
    assert metrics(output, target, age_hours=1)['state'] == 'stale'
    # Replaying an interrupted capture still needs a slot that has not passed.
    assert not fresh(capture['receipt'], 24) and fresh(capture['receipt'], 24, slot_must_be_ahead=False)


def test_unsupported_options_block_refetching_but_keep_the_rest(tmp_path):
    target, output, capture = publish(tmp_path, 'joes-west-hollywood')
    result = metrics(output, target)
    assert result['accepted'] and not result['menu_complete'] and result['successful'] == 73
    assert result['target_failure'] == {'reason': 'unsupported_options', 'items': 32}
    assert len(parse_capture(capture)['items']) == 73
    limited = publish(tmp_path / 'limited', 'mi-pueblo', limit=1)
    assert metrics(limited[1], limited[0])['target_failure'] is None


def test_automatic_check_may_clear_but_is_never_retried(monkeypatch):
    class Client:
        def __init__(self, states):
            self.states, self.calls = states, []

        def evaluate(self, _tab, script, **_):
            self.calls.append(script)
            return self.states.pop(0) if len(self.states) > 1 else self.states[0]

    check = {'documentUrl': 'https://example.com/', 'menuIsland': False, 'botCheck': True}
    monkeypatch.setattr(owner_browser, 'BOT_CHECK_WAIT', 0.01)
    client = Client([check])
    with pytest.raises(OwnerError, match='bot_check'):
        OwnerBrowser(client, 'tab', 'https://example.com/menu').prepare(address='1 Main St', city='Detroit')
    assert set(client.calls) == {owner_browser.STATE_JS}
    monkeypatch.setattr(owner_browser, 'BOT_CHECK_WAIT', 5)
    ready = {'documentUrl': 'https://example.com/', 'menuIsland': True, 'botCheck': False, 'dialog': None}
    source = {'documentUrl': 'https://example.com/', 'ownerFooter': False}
    client = Client([check, ready, ready, source])
    with pytest.raises(OwnerError, match='unsupported_storefront'):  # Past the check, at the source read.
        OwnerBrowser(client, 'tab', 'https://example.com/menu').prepare(address='1 Main St', city='Detroit')
