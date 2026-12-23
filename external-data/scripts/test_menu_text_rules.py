import json

import pytest

from menu_text_rules import BATCH, Reader, ai_written_descriptions, in_context, limit_conflicts, may_state_rule, meaning, problems, settle_by_site_limits, site_limits

NOTE = 'Lunches Served Tuesday thru Friday until 3 p.m. Add $1.00 after 3 p.m.'
SIDES = 'Choose TWO single sides or ONE double side'


def rule(**changes):
    return {'type': 'time', 'quote': 'until 3 p.m.', 'basis': 'stated', 'only_part': None, 'days': ['tue', 'wed', 'thu', 'fri'], 'start': None,
            'end': '15:00', 'outside': 'costs_more', 'extra_cents': 100, 'alternatives': [], **changes}


def choice(*pairs, **changes):
    return rule(type='choice', quote=SIDES, days=[], end=None, outside='not_said', extra_cents=None,
                alternatives=[{'min': a, 'max': b, 'what': 'sides'} for a, b in pairs], **changes)


def fake(answers, calls=None):
    """Reply per model from {model: {text: rules}}; an Exception value fails the request."""
    def post(payload, timeout):
        rows = [json.loads(x) for x in payload['messages'][0]['content'].split('Texts:\n')[1].splitlines()]
        if calls is not None:
            calls.append((payload['model'], [r['text'] for r in rows]))
        reply = answers[payload['model']]
        if isinstance(reply, Exception):
            raise reply
        return {'choices': [{'message': {'content': json.dumps(
            {'results': [{'id': r['id'], 'rules': reply.get(r['text'], [])} for r in rows]})}}]}
    return post


@pytest.mark.parametrize('kind,text,wanted', [
    ('item_name', 'Taco Lunch (UNTIL 2 PM ONLY)', True), ('section_name', 'Lunch Special (11am-3pm)', True),
    ('option_name', 'After 3 fee', True), ('option_name', 'SUB MAC (FRIDAYS ONLY)', True), ('option_title', SIDES, True),
    ('item_description', 'Deep-fried until crispy', True), ('section_note', 'Served with rice', True),
    ('item_description', 'Topped with sun-dried tomatoes', False), ('section_name', 'Lunch Specials', False),
    ('option_title', 'Sauce Choice', False), ('item_name', 'Choose 2 Combo', False), ('section_note', None, False),
])
def test_filter_keeps_anything_that_may_state_a_rule(kind, text, wanted):
    assert may_state_rule(kind, text) is wanted


def test_answers_that_the_text_does_not_support_are_rejected():
    assert problems(rule(), 'section_note', NOTE) == []
    assert problems(rule(quote='until 4 p.m.'), 'section_note', NOTE) == ['quote_not_in_text']
    assert problems(rule(end='3pm'), 'section_note', NOTE) == ['bad_end']
    assert problems(rule(days=[], end=None), 'section_note', NOTE) == ['no_day_or_time']
    assert problems(rule(outside='not_offered'), 'section_note', NOTE) == ['fee_without_higher_price']
    assert problems(choice((2, 2), (1, 1)), 'option_title', SIDES) == []
    assert problems(choice((2, 2)), 'item_name', SIDES) == ['choice_rule_outside_option_title']
    assert problems(choice((None, None)), 'option_title', SIDES) == ['choice_without_count']
    assert problems(choice((3, 1)), 'option_title', SIDES) == ['min_above_max']


def test_a_rule_may_cover_only_part_of_a_dish():
    text = 'Soup by the Cup: chicken noodle or lemon rice; clam chowder available Fridays'
    friday = rule(quote='clam chowder available Fridays', days=['fri'], end=None, outside='not_offered', extra_cents=None)
    assert problems({**friday, 'only_part': 'clam chowder'}, 'item_description', text) == []
    assert problems({**friday, 'only_part': 'beef barley'}, 'item_description', text) == ['part_not_in_text']
    assert meaning([friday]) != meaning([{**friday, 'only_part': 'clam chowder'}])


def test_title_rules_are_compared_with_the_site_limits():
    assert limit_conflicts(choice((2, 2)), 2, 2) == []
    assert limit_conflicts(choice((None, 3)), 0, 3) == []
    assert limit_conflicts(choice((2, 2), (1, 1)), 1, 2) == ['site_cannot_tell_alternatives_apart']
    assert limit_conflicts(choice((2, 2)), 1, 5) == ['site_allows_more', 'site_accepts_fewer']
    assert limit_conflicts(choice((2, 2)), 0, 1) == ['site_allows_too_few', 'site_accepts_fewer']
    assert limit_conflicts(choice((2, 2)), None, None) == []


@pytest.mark.parametrize('group,wanted', [
    ({'min_select': 0, 'max_select': 2}, (0, 2, False)),
    ({'min_selections': 1, 'max_selections': 6, 'selection': 'multi_select'}, (1, 6, False)),
    ({'min_selections': 1, 'max_selections': 21, 'quantity_settings': {'maximum_units': 2, 'minimum_units': 1}}, (1, 2, False)),
    ({'min_selections': 0, 'max_selections': 1, 'quantity_settings': {'maximum_units': 4, 'minimum_units': 0}}, (0, 4, False)),
    ({'min_selections': 1, 'max_selections': None, 'selection': 'multi_select'}, (1, None, True)),
    ({'min_select': 1, 'max_select': 0, 'selection_bounds_valid': False}, (None, None, False)),
    ({'required': False, 'selection': 'multi_select'}, (None, None, False)),
])
def test_site_limits_are_read_under_every_scrapers_field_names(group, wanted):
    assert tuple(site_limits(group).values()) == wanted


def test_a_site_without_a_maximum_allows_more_than_the_title():
    assert limit_conflicts(choice((1, 1)), 1, None, True) == ['site_allows_more']
    assert limit_conflicts(choice((1, 1)), 1, None) == []


@pytest.mark.parametrize('limits,wanted', [
    ([(1, 1), (1, 1)], 'no_rule'), ([(0, 3)], 'rule'), ([(0, 3), (1, 1)], 'review'), ([(None, None)], 'review'), ([], 'review'),
])
def test_the_site_maximum_settles_whether_a_number_is_a_count(limits, wanted):
    row = {'kind': 'option_title', 'text': 'Pick your Platter 3', 'status': 'review', 'rules': [], 'rejected': [],
           'readings': {'a': [], 'b': [choice((3, 3))]}}
    settled = settle_by_site_limits(row, limits)
    assert settled['status'] == wanted and bool(settled['rules']) == (wanted == 'rule')
    assert settle_by_site_limits({**row, 'readings': {'a': [choice((2, 2))], 'b': [choice((3, 3))]}}, [(3, 3)])['status'] == 'review'


def test_only_matching_readings_are_accepted(tmp_path):
    texts = [{'kind': 'section_note', 'text': t} for t in (NOTE, 'Fried until crispy', 'Fridays until 3 p.m.', 'Until 3 p.m. daily')]
    a = {NOTE: [rule()], 'Fridays until 3 p.m.': [rule(days=['fri'], outside='not_offered', extra_cents=None)],
         'Until 3 p.m. daily': [rule(quote='invented')]}
    b = {NOTE: [rule(quote='Add $1.00 after 3 p.m.', basis='implied')], 'Fridays until 3 p.m.': [], 'Until 3 p.m. daily': [rule()]}
    rows = Reader(tmp_path, fake({'a': a, 'b': b}), models=('a', 'b')).read(texts)
    assert [r['status'] for r in rows] == ['rule', 'no_rule', 'review', 'review']
    assert rows[0]['rules'][0]['end'] == '15:00' and rows[2]['rules'] == []
    assert rows[3]['rejected'][0]['problems'] == ['quote_not_in_text']


def test_an_agreed_day_survives_a_split_over_other_days(tmp_path):
    text = 'Selection of burritos available every Wednesday.'
    wednesday = rule(quote='available every Wednesday', days=['wed'], end=None, outside='not_offered', extra_cents=None)
    a, b = {text: [wednesday]}, {text: [{**wednesday, 'outside': 'not_said'}]}
    row = Reader(tmp_path, fake({'a': a, 'b': b}), models=('a', 'b')).read([{'kind': 'item_description', 'text': text}])[0]
    assert row['status'] == 'rule' and row['rules'][0]['days'] == ['wed'] and row['rules'][0]['outside'] == 'not_said'
    b[text][0]['days'] = ['thu']
    assert Reader(tmp_path / 'new', fake({'a': a, 'b': b}), models=('a', 'b')).read(
        [{'kind': 'item_description', 'text': text}])[0]['status'] == 'review'


def test_naming_the_whole_option_as_its_part_is_not_a_disagreement(tmp_path):
    text = 'Clam Chowder (only Fridays)'
    friday = rule(quote='only Fridays', days=['fri'], end=None, outside='not_offered', extra_cents=None)
    a, b = {text: [{**friday, 'only_part': 'Clam Chowder'}]}, {text: [friday]}
    row = Reader(tmp_path, fake({'a': a, 'b': b}), models=('a', 'b')).read([{'kind': 'option_name', 'text': text}])[0]
    assert row['status'] == 'rule' and row['rules'][0]['only_part'] is None


def test_a_text_is_read_with_its_surroundings(tmp_path):
    use = {'kind': 'item_name', 'text': 'Burritos  (WEDNESDAY)', 'section': 'Daily Specials', 'description': '', 'menu': 'a.json', 'item': 'x'}
    assert in_context(use) == {'kind': 'item_name', 'text': 'Burritos (WEDNESDAY)', 'context': {'section': 'Daily Specials'}}
    rows = Reader(tmp_path, fake({'a': {}}), models=('a',)).read([use, {**use, 'menu': 'b.json'}, {**use, 'section': 'Burritos'}])
    assert [r['context']['section'] for r in rows] == ['Daily Specials', 'Burritos']


def test_descriptions_doordash_wrote_are_recognised():
    label = 'Description generated by DoorDash using AI'
    assert ai_written_descriptions({'items': [{'description': 'Available  every Wednesday.', 'secondaryDescription': label},
                                              {'description': 'Until 3 p.m.', 'secondaryDescription': None}]}) == {'Available every Wednesday.'}


def test_each_text_is_asked_once_and_failures_are_asked_again(tmp_path):
    texts = [{'kind': 'item_name', 'text': f'Dish {n} until 2 PM'} for n in range(BATCH + 1)] * 2
    calls = []
    first = Reader(tmp_path, fake({'a': {}, 'b': RuntimeError('HTTP 500')}, calls), models=('a', 'b'))
    assert {r['status'] for r in first.read(texts)} == {'unread'} and len(first.errors) == 2
    assert sorted(len(t) for m, t in calls if m == 'a') == [1, BATCH]
    calls.clear()
    assert {r['status'] for r in Reader(tmp_path, fake({'a': {}, 'b': {}}, calls), models=('a', 'b')).read(texts)} == {'no_rule'}
    assert {m for m, _ in calls} == {'b'}
