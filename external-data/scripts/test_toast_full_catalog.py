import copy
from datetime import datetime, timedelta, timezone
import json
from types import SimpleNamespace

import pytest

import toast_full_catalog as tfc
import toast_options_api as api
from menu_capture_storage import read_artifact
from menu_daypart_merge import ledger_path, read_ledger
from menu_daypart_policy import DaypartAssessment
from toast_capture_storage import expand_toast_document
from toast_daypart import toast_scope

URL = 'https://order.toasttab.com/online/test-place?diningOption=takeout'
REST = '11111111-1111-4111-8111-111111111111'
NOW = datetime(2026, 12, 21, 15, tzinfo=timezone.utc)  # Monday, 10 a.m. in Detroit


def guid(n):
    return f'{n:08d}-0000-4000-8000-000000000000'


def dish(n, name, *prices):
    return {'guid': guid(n), 'name': name, 'description': None, 'prices': list(prices), 'itemGroupGuid': guid(900 + n)}


def answer(*menus, **page):
    groups = [{'name': menu, 'groups': [{'guid': guid(100 + g), 'name': section, 'items': items}]} for menu, g, section, items in menus]
    count = sum(len(m[3]) for m in menus)
    return {'http_status': 200, 'body': {'data': {'paginatedMenuItems': {'menus': groups, 'count': count, 'totalCount': count, **page}}}}


MAIN = ('Main Menu', 1, 'Dinners', [dish(1, 'Burrito', 12), dish(2, 'Fajitas', 14, 20.5)])
LUNCH = ('Lunch', 2, 'Lunch Plates', [dish(3, 'Lunch Taco', 8.5)])
HIDDEN = ('Staff Test', 3, 'Test', [dish(4, 'Do Not Use', 1)])
OPTIONS = {'modal_capture_status': 'confirmed_optionless', 'option_groups': []}


def page_entries():
    return [{'item_id': guid(n), 'section': 'Dinners', 'section_id': guid(101), 'name': name, 'price': price, **copy.deepcopy(OPTIONS)}
            for n, name, price in ((1, 'Burrito', '$12.00'), (2, 'Fajitas', '$14.00+'))]


@pytest.fixture
def run(tmp_path, monkeypatch):
    monkeypatch.setattr(tfc.api, 'parse_context', lambda _: api.OptionsContext(URL, REST, {}, 'session'))
    monkeypatch.setattr(tfc, 'has_options', lambda o: o.get('modal_capture_status') == 'confirmed_optionless')
    monkeypatch.setattr(tfc, 'load_ledger_valid_outcomes', lambda *a, **k: {})
    days = [{'date': f'2026-12-{d}', 'spans': []} for d in range(21, 28)]
    slots = [{'date': d['date'], 'times': [f"{d['date']}T{h:02d}:{m:02d}:00+0000" for h in range(15, 24) for m in (0, 15, 30, 45)]} for d in days]

    def go(everything, at, entries=None, capture=None, slots=slots):
        asked, read = [], []

        def evaluate(tab, js, **kw):
            if js == api.CONTEXT_JS:
                return {}
            given = json.loads(js[js.rindex('})(') + 3:-1])['body']['variables']['input']
            asked.append(given)
            if given['respectAvailability'] is False:
                return everything(given['offset']) if callable(everything) else everything
            return at(given['dateTime'])

        def options(entry):
            read.append(entry['name'])
            return capture(entry) if capture else copy.deepcopy(OPTIONS)
        client = SimpleNamespace(evaluate=evaluate, _toast_options_context=None)
        out = tmp_path / 'menu.json'
        state = tfc.capture_full_catalog(
            client=client, tab_id='t', output_path=out, source_url=URL, resolved_url=URL, entries=entries or page_entries(),
            harvest={'state': 'complete'}, ordering_schedule={'future_schedule_dates': slots, 'daily_schedules': []},
            ordering_state={'ROOT_QUERY': {'paginatedMenuItems:' + json.dumps({'input': {'restaurantGuid': REST, 'respectAvailability': True, 'offset': 0}}): {}}},
            assessment=DaypartAssessment('toast', 'unknown', 'B'), capture_options_fn=options, pacer=None, now=NOW)
        document = expand_toast_document(json.loads(out.read_text())) if out.exists() else None
        return SimpleNamespace(state=state, asked=asked, read=read, document=document, out=out)
    return go


def lunch_only(slot):
    return answer(MAIN, LUNCH) if slot[10:13] in ('T16', 'T17', 'T18') else answer(MAIN)


def test_menus_not_offered_now_are_added_with_the_times_they_are_offered(run):
    result = run(answer(MAIN, LUNCH, HIDDEN), lunch_only)
    items = {e['name']: e for e in result.document['result']}
    assert set(items) == {'Burrito', 'Fajitas', 'Lunch Taco', 'Do Not Use'}
    assert items['Lunch Taco']['price'] == '$8.50' and items['Lunch Taco']['menu'] == 'Lunch'
    assert result.read == ['Lunch Taco', 'Do Not Use']  # Options already read are not read again.
    assert items['Burrito']['dayparts'] == ['All menus']
    lunch = items['Lunch Taco']['dayparts']
    assert 'Wednesday 12:00' in lunch and 'Saturday 11:30' in lunch and not any('18:' in label for label in lunch)
    assert items['Do Not Use']['dayparts'] == ['No sampled time']
    assert result.state['menus_never_offered'] == ['Staff Test'] and result.state['added_items'] == 2
    assert result.asked[0]['respectAvailability'] is False and all(a['respectAvailability'] for a in result.asked[1:])


def test_a_menu_for_one_weekday_is_found_by_looking_at_the_other_days(run):
    wednesday = ('Wednesday Special', 4, 'Specials', [dish(5, 'Meatloaf', 11)])
    result = run(answer(MAIN, wednesday), lambda slot: answer(MAIN, wednesday) if slot.startswith('2026-12-23') else answer(MAIN))
    meatloaf = next(e for e in result.document['result'] if e['name'] == 'Meatloaf')
    assert meatloaf['dayparts'] and all('Wednesday' in label for label in meatloaf['dayparts'])
    assert result.state['menus_never_offered'] == []


def test_options_for_a_dish_not_offered_now_are_requested_regardless_of_the_time():
    context = api.OptionsContext(URL, REST, {guid(3): [{'group_id': guid(102), 'name': 'Lunch Plates'}]}, 'session')
    item = {'item_id': guid(3), 'section': 'Lunch Plates', 'section_id': guid(102)}
    usual, any_time = (api.request_body(api.item_target(context, i)) for i in (item, {**item, 'any_time': True}))
    assert all('respectAvailability' not in q['variables']['input'] for q in usual)
    assert all(q['variables']['input']['respectAvailability'] is False for q in any_time)


def test_a_list_sent_in_pages_is_read_to_its_end(run):
    pages = {0: answer(MAIN, totalCount=6), 2: answer(LUNCH, totalCount=6), 3: answer(totalCount=6)}
    result = run(lambda offset: pages[offset], lunch_only)
    assert [a['offset'] for a in result.asked if a['respectAvailability'] is False] == [0, 2, 3]
    assert result.state['errors'] == [] and result.state['all_items'] == 3  # Toast said 6 but sent 3 and then nothing.


def test_preselected_options_count_toward_the_price_but_are_not_a_time_difference(run):
    milk = {'modal_capture_status': 'confirmed_optionless', 'option_groups': [
        {'group': 'Milk', 'options': [{'name': 'Oat', 'price': 0.5, 'selected': True}, {'name': 'Whole', 'price': 9, 'selected': False}]}]}
    entries = page_entries(); entries[0].update(copy.deepcopy(milk), price='$12.50')  # Toast lists 12 and shows 12.50.
    result = run(answer(MAIN, LUNCH), lunch_only, entries=entries, capture=lambda e: copy.deepcopy(milk))
    prices = {e['name']: e['price'] for e in result.document['result']}
    assert prices == {'Burrito': '$12.50', 'Fajitas': '$14.00+', 'Lunch Taco': '$9.00'}
    assert result.state['windows_with_other_prices'] == []


def test_two_sections_with_the_same_name_keep_their_repeated_dish(run):
    twice = answer(MAIN, ('Main Menu', 9, 'Dinners', [dish(1, 'Burrito', 12)]))
    cheap = answer(('Main Menu', 1, 'Dinners', [dish(1, 'Burrito', 12), dish(2, 'Fajitas', 13, 20.5)]))
    entries = [*page_entries(), {**page_entries()[0], 'section_id': guid(109)}]
    result = run(twice, lambda slot: cheap if slot[10:13] in ('T16', 'T17', 'T18') else twice, entries=entries)
    assert {e['section_id'] for e in result.document['result'] if e['name'] == 'Burrito'} == {guid(101), guid(109)}


def test_one_dish_id_at_two_prices_on_two_menus_loads_as_two_prices(run):
    import sys
    sys.path.insert(0, str(tfc.Path(tfc.__file__).resolve().parents[2]))
    from menu_matcher.adapters import load_menu
    weekend = ('Weekend Menu', 5, 'Dinners', [dish(1, 'Burrito', 11), dish(2, 'Fajitas', 14, 20.5)])
    other = ('Other App Menu', 6, 'Dinners', [dish(1, 'Burrito', 13)])
    result = run(answer(MAIN, weekend, other), lambda slot: answer(MAIN))
    burritos = {e['item_id']: e['price'] for e in result.document['result'] if e['name'] == 'Burrito'}
    assert burritos[guid(1)] == '$12.00' and sorted(burritos.values()) == ['$11.00', '$12.00', '$13.00']
    assert {i.price_cents for i in load_menu(result.out, 'x', 'toast', 'pickup') if i.name == 'Burrito'} == {1100, 1200, 1300}
    assert len(tfc.proven_cards(result.document, [])) == len(result.document['result'])


def test_a_weekday_without_pickup_times_is_named_or_found_later(run):
    friday = ('Friday Specials', 7, 'Specials', [dish(6, 'Perch', 13)])
    times = lambda date: {'date': date, 'times': [f'{date}T{h}:00:00+0000' for h in (17, 23)]}
    closed_friday = [times(f'2026-12-{d}') for d in (21, 22, 23, 24, 26, 27)]
    served = lambda slot: answer(MAIN, friday) if slot[:10] == '2027-01-01' else answer(MAIN)
    result = run(answer(MAIN, friday), served, slots=closed_friday)
    perch = next(e for e in result.document['result'] if e['name'] == 'Perch')
    assert result.state['weekdays_not_checked'] == ['Friday'] and 'Friday' in perch['dayparts'][0]


def test_a_menu_is_found_on_a_later_date_when_a_holiday_closes_the_first(run):
    friday = ('Friday Specials', 7, 'Specials', [dish(6, 'Perch', 13)])
    times = lambda date: {'date': date, 'times': [f'{date}T{h}:00:00+0000' for h in (17, 23)]}
    dates = [times(d) for d in ('2026-12-21', '2026-12-22', '2026-12-23', '2026-12-24', '2026-12-26', '2026-12-27', '2027-01-01')]
    result = run(answer(MAIN, friday), lambda slot: answer(MAIN, friday) if slot[:10] == '2027-01-01' else answer(MAIN), slots=dates)
    assert result.state['menus_never_offered'] == [] and 'Friday' in result.state['timed_menus']['Friday Specials'][0]


def test_a_price_special_on_one_weekday_names_that_day(run):
    thursday = ('Main Menu', 1, 'Dinners', [dish(1, 'Burrito', 9), dish(2, 'Fajitas', 14, 20.5)])
    lunch_too = ('Main Menu', 1, 'Dinners', [dish(1, 'Burrito', 9), dish(2, 'Fajitas', 11, 20.5)])
    served = lambda slot: answer(MAIN) if slot[:10] != '2026-12-24' else answer(lunch_too if slot[10:13] == 'T17' else thursday)
    rows = run(answer(MAIN), served).document['result']
    special = [e for e in rows if e['name'] == 'Burrito' and e['price'] == '$9.00']
    assert len(special) == 1  # One entry for the price, even though the lunch and dinner reads differ.
    assert sorted(special[0]['dayparts']) == ['Thursday 12:00', 'Thursday 18:00']


def test_a_store_with_one_menu_is_proven_to_have_no_timed_menus(run):
    result = run(answer(MAIN), lambda slot: answer(MAIN))
    assert result.state['has_dayparting'] is False and result.state['added_items'] == 0
    assert result.document['daypart_assessment']['tier'] == 'A'
    assert result.document['daypart_assessment']['verdict'] == 'no_dayparting'


def test_a_dish_priced_differently_at_some_times_keeps_both_prices(run):
    cheap = ('Main Menu', 1, 'Dinners', [dish(1, 'Burrito', 9), dish(2, 'Fajitas', 14, 20.5)])
    result = run(answer(MAIN), lambda slot: answer(cheap) if slot[10:13] in ('T16', 'T17', 'T18') else answer(MAIN))
    burritos = {e['item_id']: (e['price'], e['dayparts']) for e in result.document['result'] if e['name'] == 'Burrito'}
    assert len(burritos) == 2 and burritos[guid(1)] == ('$12.00', ['All menus'])  # The usual price stays the main one.
    price, times = next(v for k, v in burritos.items() if k != guid(1))
    assert price == '$9.00' and 'Wednesday 12:00' in ' '.join(times) and '18:' not in ' '.join(times)
    assert sum(e['name'] == 'Fajitas' for e in result.document['result']) == 1
    assert result.state['windows_with_other_prices']


@pytest.mark.parametrize('everything,reason', [
    (answer(LUNCH), 'page_items_missing_from_full_list:2'),
    (answer(MAIN, LUNCH, count=1), 'menu_list_miscounted'),
    (answer(MAIN, LUNCH, totalCount=1000), 'menu_list_partial'),
    ({'http_status': 403, 'error': 'response_not_json'}, 'menu_request_failed'),
    ({'http_status': 200, 'body': {'errors': [{'message': 'PersistedQueryNotFound'}]}}, 'menu_request_rejected'),
])
def test_a_doubtful_answer_publishes_nothing(run, everything, reason):
    result = run(everything, lambda slot: answer(MAIN))
    assert result.document is None and result.state['scheduler_probe_status'] == 'full_catalog_failed'
    assert reason in result.state['errors'][0]['reason']


def test_a_missing_option_read_publishes_nothing(run):
    result = run(answer(MAIN, LUNCH), lunch_only, capture=lambda e: {'modal_capture_status': 'failed'})
    assert result.document is None and 'options_missing:Lunch Taco' in result.state['errors'][0]['reason']


def test_every_added_dish_needs_proof_from_toasts_saved_answer(run):
    document = run(answer(MAIN, LUNCH), lunch_only).document
    page = [{k: e.get(k) for k in ('item_id', 'section', 'section_id', 'name', 'price')} for e in page_entries()]
    assert len(tfc.proven_cards(document, page)) == 3
    changed = copy.deepcopy(document); changed['result'][-1]['price'] = '$1.00'
    invented = copy.deepcopy(document); invented['result'].append({**document['result'][-1], 'item_id': guid(77)})
    dropped = copy.deepcopy(document); dropped['result'].pop()
    elsewhere = {**document, 'source_url': URL + '&x=1'}
    assert [tfc.proven_cards(d, page) for d in (changed, invented, dropped, elsewhere)] == [None] * 4


def test_a_later_ordinary_read_keeps_the_known_times(run):
    first = run(answer(MAIN, LUNCH), lunch_only)
    known = next(e['dayparts'] for e in first.document['result'] if e['name'] == 'Lunch Taco')
    page = {'schema_version': 1, 'source_url': URL, 'final_url': URL, 'complete': True, 'options_captured': True,
            'result': page_entries(), 'harvest': {'state': 'complete'}}
    tfc.publish_merged_toast_slice(first.out, slice_id='live:weekday_dinner', kind='live', label='Live Dinner', document=page,
                                   source_url=URL, observed_at=NOW + timedelta(hours=8), complete=True)
    items = {e['name']: e for e in expand_toast_document(json.loads(first.out.read_text()))['result']}
    assert items['Lunch Taco']['dayparts'] == known and items['Lunch Taco']['menu'] == 'Lunch'
    assert items['Burrito']['dayparts'] == ['Live Dinner', 'All menus'] and items['Burrito']['menu'] == 'Main Menu'


def test_a_dropped_connection_is_retried_and_earlier_reads_are_kept(run, tmp_path, monkeypatch):
    failures = []

    def capture(entry):
        if entry['name'] == 'Do Not Use' and len(failures) < 2:
            failures.append(entry['name'])
            raise tfc.ToastBatchError('stopped', kind='x', artifact=artifact)
        return copy.deepcopy(OPTIONS)
    artifact = tfc.atomic_json(tmp_path / 'receipt.json', {'response': {'error': 'request_failed'}})
    everything = answer(MAIN, LUNCH, HIDDEN)
    with pytest.raises(tfc.ToastBatchError):  # Two failures in a row stop the visit so it can be resumed.
        run(everything, lunch_only, capture=capture)
    assert run(everything, lunch_only, capture=capture).read == ['Do Not Use']

    artifact = tfc.atomic_json(tmp_path / 'receipt.json', {'response': {'http_status': 403}})
    assert not tfc.dropped(tfc.ToastBatchError('stopped', kind='x', artifact=artifact))


def test_a_price_read_must_hold_exactly_the_dishes_that_changed(run):
    cheap = ('Main Menu', 1, 'Dinners', [dish(1, 'Burrito', 9), dish(2, 'Fajitas', 14, 20.5)])
    out = run(answer(MAIN), lambda slot: answer(cheap) if slot[10:13] in ('T16', 'T17', 'T18') else answer(MAIN)).out
    saved = [s for s in read_ledger(ledger_path(out), scope=toast_scope(URL))['slices'].values() if s['kind'] == 'window']
    assert len(saved) == 1  # Several times with the same prices are one read.
    document = expand_toast_document(json.loads(read_artifact(saved[0]['receipt'])))
    assert [e['price'] for e in document['result']] == ['$9.00'] and len(tfc.proven_cards(document, [])) == 1
    usual_price = copy.deepcopy(document); usual_price['result'][0]['price'] = '$12.00'
    assert tfc.proven_cards(usual_price, []) is None and tfc.proven_cards({**document, 'result': []}, []) is None


def test_a_recent_full_read_is_not_repeated(run):
    first = run(answer(MAIN, LUNCH), lunch_only)
    again = run(answer(MAIN, LUNCH), lunch_only)
    assert first.asked and again.asked == [] and again.state['last_probed_at'] == first.state['last_probed_at']
    assert read_ledger(ledger_path(first.out), scope=toast_scope(URL))['probe_state']['scheduler_probe_status'] == 'full_catalog'


@pytest.mark.parametrize('prices,text', [([], None), (None, None), ([14.99], '$14.99'), ([18], '$18.00'), ([3.45, 5.45], '$3.45+'), ([1200], '$1,200.00')])
def test_prices_read_as_the_card_shows_them(prices, text):
    assert tfc.price_text(prices) == text
