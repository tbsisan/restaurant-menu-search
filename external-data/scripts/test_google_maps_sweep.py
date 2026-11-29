from argparse import Namespace
import json
import math
import os
from pathlib import Path
import struct
import subprocess
import sys
from uuid import uuid4

import pytest

import google_maps_sweep as sweep
import google_maps_sweep_browser as browser_mod
import google_maps_sweep_pins as pins_mod
from google_maps_sweep_metadata import enrich_card, place_from_preview, places_from_search
from google_maps_sweep_pins import FoodPin, PinHovers, food_pins, hover_receipt_path
from google_maps_sweep_plan import (
    CENTER_TOLERANCE, VISIBLE, Cell, contains, manifest, plan, project, read_shards, split_shards, view_scale,
)
from menu_capture_storage import atomic_json, capture_lock


def test_both_offset_passes_cover_region_even_with_landing_tolerance():
    bounds = (-83.4453, 42.0529, -83.1088, 42.3332)
    shards = plan(bounds, seed=16, cells_per_job=8)
    nw, se = project(bounds[3], bounds[0]), project(bounds[1], bounds[2])
    total_area = (se[0]-nw[0])*(se[1]-nw[1])
    assert len({cell.key for shard in shards for cell in shard.cells}) == 1323
    for label in ('p1', 'p2'):
        cells = [cell for shard in shards for cell in shard.cells if cell.key.startswith(label)]
        assert math.isclose(sum((c.core[2]-c.core[0])*(c.core[3]-c.core[1]) for c in cells),total_area)
        width, height = VISIBLE
        for cell in cells:
            x, y = cell.center
            assert contains((x-width/2+CENTER_TOLERANCE,y-height/2+CENTER_TOLERANCE,
                             x+width/2-CENTER_TOLERANCE,y+height/2-CENTER_TOLERANCE),cell.core)


def test_random_batches_keep_the_same_areas_and_a_valid_final_batch():
    bounds = (-83.4453, 42.0529, -83.1088, 42.3332)
    randomized = plan(bounds,seed=16)
    sizes = [len(shard.cells) for shard in randomized]
    assert len(set(sizes)) > 1 and all(5 <= size <= 15 for size in sizes)
    assert randomized == plan(bounds,seed=16)
    fixed = plan(bounds,seed=16,cells_per_job=8)
    assert [cell for shard in randomized for cell in shard.cells] == [cell for shard in fixed for cell in shard.cells]


def test_zoom_15_keyword_plan_saves_one_complete_pass(tmp_path):
    bounds = (-83.4453, 42.0529, -83.1088, 42.3332)
    boundary = tmp_path/'boundary.json'
    atomic_json(boundary, {'bbox_west_south_east_north':bounds})
    assert sweep.main(['--workspace',str(tmp_path),'--boundary',str(boundary),
                       '--zoom','15','--passes','1','--query','bubble tea']) == 0
    saved = sweep.read_json(tmp_path/'plan.json')
    assert (saved['zoom'],saved['passes'],saved['query']) == (15,1,'bubble tea')
    cells = [cell for shard in read_shards(saved) for cell in shard.cells]
    assert len(cells) == 168 and all(cell.key.startswith('p1-') for cell in cells)
    (left,top),(right,bottom) = project(bounds[3],bounds[0]),project(bounds[1],bounds[2])
    assert math.isclose(sum((c.core[2]-c.core[0])*(c.core[3]-c.core[1]) for c in cells),
                        (right-left)*(bottom-top))
    assert sweep.main(['--workspace',str(tmp_path)]) == 0
    with pytest.raises(SystemExit):
        sweep.main(['--workspace',str(tmp_path),'--query','boba'])


def test_worker_batch_limit_preserves_saved_area_identity():
    bounds = (-83.4453, 42.0529, -83.1088, 42.3332)
    saved = manifest(bounds, plan(bounds, seed=16, cells_per_job=168, zoom=15, passes=1), 16, zoom=15)
    original = read_shards(saved)
    split = split_shards(original, 15)
    assert len(original) == 1
    assert len(split) == len({shard.key for shard in split}) == 12
    assert all(1 <= len(shard.cells) <= 15 for shard in split)
    assert [cell for shard in split for cell in shard.cells] == list(original[0].cells)
    assert split == split_shards(read_shards(saved), 15)


def test_zoom_18_plan_covers_each_core_with_a_zoom_18_viewport():
    bounds = (-83.2558, 42.3028, -83.2406, 42.3141)
    shards = plan(bounds, seed=16, zoom=18)
    assert read_shards(manifest(bounds, shards, 16, zoom=18)) == shards
    left, top = project(bounds[3], bounds[0])
    right, bottom = project(bounds[1], bounds[2])
    for pass_label in ('p1', 'p2'):
        cells = [cell for shard in shards for cell in shard.cells if cell.key.startswith(pass_label)]
        assert math.isclose(sum((c.core[2]-c.core[0])*(c.core[3]-c.core[1]) for c in cells),
                            (right-left)*(bottom-top))
        dx, dy = ((size/2 - CENTER_TOLERANCE)*view_scale(18) for size in VISIBLE)
        assert all(contains((x-dx,y-dy,x+dx,y+dy),cell.core) for cell in cells for x,y in [cell.center])


def test_interrupted_receipt_is_pending_and_archived_on_resume(tmp_path):
    args = Namespace(workspace=tmp_path,manifest_id='test',retry_incomplete_before=None)
    cell = Cell('p1-r000-c000',(0,0),(-1,-1,1,1))
    path, value = sweep.start_receipt(args,Path('first.done.json'),cell,'profile','route')
    value['cards'] = [{'key':'first-page-listing'}]
    atomic_json(path,value)
    assert sweep.needs_work(args,cell)
    _, resumed = sweep.start_receipt(args,Path('next.done.json'),cell,'other-profile','other-route')
    archived = sweep.read_json(tmp_path/'attempts'/cell.key/'first.json')
    assert archived['cards'] == value['cards']
    assert resumed['cards'] == []
    resumed.update(status='incomplete',reason='spinner_stalled',finished_at='2026-11-19T00:00:00Z')
    atomic_json(path,resumed)
    assert not sweep.needs_work(args,cell)
    args.retry_incomplete_before='2026-11-20T00:00:00Z'
    assert sweep.needs_work(args,cell)


def test_scheduler_limits_headed_workers_and_reuses_the_slot(tmp_path,monkeypatch):
    args = sweep.parser().parse_args(['--workspace',str(tmp_path),'--headed-slots','1'])
    args.log_dir = tmp_path/'logs'
    commands = []

    def launch_process(command,**_kwargs):
        commands.append(command)
        return Namespace(pid=len(commands)+100)

    monkeypatch.setattr(sweep.subprocess,'Popen',launch_process)
    state = {'jobs':{}}
    first = sweep.launch(args,'first',Namespace(key='batch-a'),state)
    second = sweep.launch(args,'second',Namespace(key='batch-b'),state)
    del state['jobs'][first['job_id']]
    third = sweep.launch(args,'third',Namespace(key='batch-c'),state)
    assert [job['headful'] for job in (first,second,third)] == [True,False,True]
    assert ['--headful' in command for command in commands] == [True,False,True]


def test_refresh_reuses_sidebar_from_old_pin_timing_receipt(tmp_path):
    args = Namespace(workspace=tmp_path,manifest_id='test',refresh_pin_checks=True,
                     retry_incomplete_before=None,_done_file=Path('refresh.done.json'),
                     profile_id=['profile'],pin_settle_seconds=8,pin_watch_seconds=4)
    state = dict(local_state(),limited=False,refresh={'map_response_finished':True})
    view = browser_mod.view_for(state)
    cell = Cell('cell',view.center,view.rect)
    path, previous = sweep.start_receipt(args,Path('old.done.json'),cell,'profile','route')
    previous.update(status='complete',reason='explicit_end',cards=state['cards'],
                    pin_capture={'settle_min_seconds':8,'watch_seconds':4})
    atomic_json(path,previous)
    args.refresh_pin_area = ['another-cell']
    assert not sweep.needs_work(args,cell)
    args.refresh_pin_area = [cell.key]
    assert sweep.needs_work(args,cell)
    reads = []
    dismissals = iter([False,True,False])

    def observe_loaded(minimum, watch):
        reads.append((minimum,watch))
        return {},[],True,8,0

    browser = Namespace(zoom=16,read=lambda:state,position=lambda _:state,
                        scroll_results=lambda *_:pytest.fail('re-read a completed sidebar'),
                        dismiss_feedback_prompt=lambda:next(dismissals),
                        pin_hovers=Namespace(observe_loaded=observe_loaded))
    assert sweep.capture_cell(args,browser,cell,{'CAMOFOX_PROXY_ROUTE_ID':'route'},
                              {'verified':True},lambda:False,previous) == 'complete'
    value = sweep.read_json(path)
    assert value['cards'] == previous['cards']
    assert value['sidebar_reused_from_attempt'] == previous['attempt']
    assert value['pin_capture']['settle_min_seconds'] == 8
    assert value['pin_capture']['watch_seconds'] == 4
    assert reads == [(8,4),(8,4)]
    assert not sweep.needs_work(args,cell)


def test_targeted_pin_retry_only_revisits_checks_finished_before_cutoff():
    args = Namespace(refresh_pin_area=['target'],retry_incomplete_before='2026-11-20T12:00:00Z',
                     pin_settle_seconds=8,pin_watch_seconds=4)
    area = {'cell':'target','status':'complete','finished_at':'2026-11-20T11:59:00Z',
            'pin_capture':{'status':'unavailable','feedback_prompt_handling':True,
                           'settle_min_seconds':8,'watch_seconds':4}}
    assert sweep.pin_check_needs_refresh(args,area)
    assert not sweep.pin_check_needs_refresh(args,dict(area,cell='other'))
    assert not sweep.pin_check_needs_refresh(args,dict(area,finished_at=args.retry_incomplete_before))
    area['pin_capture']['status'] = 'complete'
    assert not sweep.pin_check_needs_refresh(args,area)


class Mouse:
    def move(self, *_position):
        pass

    def wheel(self, *_scroll):
        pass


class ReplayPage:
    frames = ()

    def __init__(self, state):
        self.mouse = Mouse()
        self.state = state
        self.elapsed = 0
        self.url = 'https://www.google.com/maps'

    def on(self, *_listener):
        pass

    def evaluate(self, _script):
        return self.state

    def wait_for_timeout(self, duration):
        self.elapsed += duration/1000


def local_state():
    return {'path':'/maps/search/Restaurants/@42.214663,-83.188500,16z','map':
            {'left':0,'top':0,'right':1197,'bottom':711,'width':1197,'height':711},
            'visibleLeft':490,'feedId':1,'top':0,'extent':600,'remaining':0,
            'blocked':False,'empty':False,'busy':False,'loader':True,'explicitEnd':False,
            'cards':[{'key':'listing','url':'https://www.google.com/maps/place/example'}],
            'pane':{'left':72,'top':72,'width':408,'height':587}}


@pytest.mark.parametrize(('draw','dx','expected_moves'),[(1,240,1),(2,240,2),(3,240,3),(3,42,1)])
def test_native_drag_moves_directly_to_the_requested_endpoint(monkeypatch,draw,dx,expected_moves):
    page = ReplayPage(local_state())
    events = []
    page.mouse = Namespace(move=lambda x,y:events.append(('move',x,y,page.elapsed)),
                           down=lambda:events.append(('down',)),
                           up=lambda:events.append(('up',)))
    monkeypatch.setattr(page,'evaluate',lambda *_:True)
    monkeypatch.setattr(browser_mod.time,'monotonic',lambda:page.elapsed)
    maps = browser_mod.MapsBrowser(page)
    monkeypatch.setattr(maps.random,'choices',lambda *_,**__: [draw])
    dy = -30
    maps.drag(page.state,dx,dy)
    assert [e[0] for e in events] == ['move','down']+['move']*expected_moves+['up']
    _,x,y,_ = events[0]
    for index,(_,target_x,target_y,_) in enumerate(events[2:-1],1):
        assert (target_x,target_y) == pytest.approx((x+dx*index/expected_moves,y+dy*index/expected_moves))
    assert len({event[3] for event in events[2:-1]}) == 1


def test_drag_pause_counts_time_already_spent_between_gestures(monkeypatch):
    page = ReplayPage(local_state())
    approaches = []
    page.mouse = Namespace(move=lambda *_:approaches.append(page.elapsed),down=lambda:None,up=lambda:None)
    monkeypatch.setattr(page,'evaluate',lambda *_:True)
    monkeypatch.setattr(browser_mod.time,'monotonic',lambda:page.elapsed)
    maps = browser_mod.MapsBrowser(page)
    monkeypatch.setattr(maps.random,'uniform',lambda low,high:(low+high)/2)
    maps.drag(page.state,42,0)
    released_at = page.elapsed
    page.elapsed += 2
    maps.drag(page.state,42,0)
    assert approaches[2] == pytest.approx(released_at+5.5)
    page.elapsed += 8
    ready_at = page.elapsed
    maps.drag(page.state,42,0)
    assert approaches[4] == pytest.approx(ready_at)


def test_zoom_18_drag_converts_reference_pixels_to_css_pixels(monkeypatch):
    state = local_state()
    state['path'] = state['path'].replace('16z','18z')
    landed = {**state, 'path':state['path'].replace('-83.188500','-83.187500')}
    start_view, end_view = (browser_mod.view_for(x) for x in (state,landed))
    cell = Cell('cell',end_view.center,end_view.rect)
    maps = browser_mod.MapsBrowser(ReplayPage(state),zoom=18)
    drags = []
    monkeypatch.setattr(maps,'drag',lambda _state,dx,dy: drags.append((dx,dy)) or 1)
    monkeypatch.setattr(maps,'settle_camera',lambda:landed)
    assert maps.move_to(cell,state) == (state,1)
    assert drags == [((start_view.center[0]-end_view.center[0])*4,0)]


def test_stalled_spinner_checkpoints_the_listings_and_stays_incomplete(monkeypatch):
    state=local_state()
    page=ReplayPage(state)
    maps=browser_mod.MapsBrowser(page)
    monkeypatch.setattr(browser_mod.time,'monotonic',lambda:page.elapsed)
    view=browser_mod.view_for(state)
    cell=Cell('cell',view.center,view.rect)
    writes=[]
    assert maps.scroll_results(maps.read(),cell,lambda _state,cards:writes.append(cards)) == 'spinner_stalled'
    assert writes == [state['cards']]


def test_unchanged_ids_need_fresh_move_evidence(monkeypatch):
    state=local_state()
    page=ReplayPage(state)
    maps=browser_mod.MapsBrowser(page)
    monkeypatch.setattr(browser_mod.time,'monotonic',lambda:page.elapsed)
    view=browser_mod.view_for(state)
    cell=Cell('cell',view.center,view.rect)
    assert maps.refreshed(cell,state,since=0) is None
    page.elapsed=0
    maps.finished.append(1.0)
    assert maps.refreshed(cell,state,since=0) == state


def test_native_zoom_recovery_restores_the_planned_level(monkeypatch):
    state = local_state()
    base = state['path'].removesuffix('16z')
    state['path'] = f'{base}14z'
    page = ReplayPage(state)
    maps = browser_mod.MapsBrowser(page)
    clicks = []

    def zoom(name):
        clicks.append(name)
        _, previous_zoom = browser_mod.camera(state)
        state['path'] = f'{base}{previous_zoom + 1}z'

    monkeypatch.setattr(page, 'get_by_role', lambda role, name, exact: name, raising=False)
    monkeypatch.setattr(maps, 'press_control', zoom)

    assert browser_mod.camera(maps.restore_zoom())[1] == 16
    assert clicks == ['Zoom in', 'Zoom in']


def test_seed_retries_one_view_failure_in_the_same_browser(monkeypatch):
    page = ReplayPage(local_state())
    maps = browser_mod.MapsBrowser(page)
    urls = []

    def seed_view(url, restaurants_open):
        urls.append(url)
        assert not restaurants_open
        if len(urls) == 1:
            raise browser_mod.ViewUnavailable('seed_auto_update_checkbox_timeout')

    monkeypatch.setattr(maps, 'seed_view', seed_view)
    view = browser_mod.view_for(page.state)
    maps.seed(Cell('cell', view.center, view.rect))

    assert len(urls) == 2 and urls[0] == urls[1]


def test_missing_restaurants_control_retries_with_the_local_search(monkeypatch):
    page = ReplayPage(local_state())
    maps = browser_mod.MapsBrowser(page)
    urls = []

    def seed_view(url, restaurants_open):
        urls.append(url)
        if not restaurants_open:
            raise browser_mod.ViewUnavailable('seed_restaurants_control_timeout')

    monkeypatch.setattr(maps, 'seed_view', seed_view)
    view = browser_mod.view_for(page.state)
    maps.seed(Cell('cell', view.center, view.rect))

    assert len(urls) == 2
    assert urls[1].replace('/maps/search/Restaurants/', '/maps/') == urls[0]


def test_keyword_seed_retries_at_the_target_center(monkeypatch):
    page = ReplayPage(local_state())
    maps = browser_mod.MapsBrowser(page, zoom=15, query='hot food counters')
    urls = []

    def seed_view(url, restaurants_open):
        assert restaurants_open
        urls.append(url)
        if len(urls) == 1:
            raise browser_mod.ViewUnavailable('seed_query_results_timeout')

    monkeypatch.setattr(maps, 'seed_view', seed_view)
    view = browser_mod.view_for(page.state)
    maps.seed(Cell('cell', view.center, view.rect))

    assert len(urls) == 2
    assert urls[0] != urls[1]
    assert all('/maps/search/hot%20food%20counters/' in url for url in urls)


def test_position_reopens_local_view_after_a_distant_recenter(monkeypatch):
    state = local_state()
    view = browser_mod.view_for(state)
    cell = Cell('cell', view.center, view.rect)
    page = ReplayPage({**state, 'path':'/maps/search/Restaurants/@41.3450,-78.8374,16z'})
    maps = browser_mod.MapsBrowser(page)
    reopened = []

    def seed(target, *, restaurants_open):
        reopened.append((target.key, restaurants_open))
        page.state = state

    monkeypatch.setattr(maps, 'seed', seed)
    monkeypatch.setattr(maps, 'move_to', lambda cell,current: (current,0))
    monkeypatch.setattr(maps, 'refreshed', lambda *_args: {**state,'refresh':{}})

    assert maps.position(cell)['path'] == state['path']
    assert reopened == [('cell', True)]


def test_keyword_position_requires_the_requested_search_path(monkeypatch):
    state = local_state()
    view = browser_mod.view_for(state)
    cell = Cell('cell',view.center,view.rect)
    maps = browser_mod.MapsBrowser(ReplayPage(state),zoom=15,query='bagel shop')
    urls = []
    monkeypatch.setattr(maps,'seed_view',lambda url,_opened:urls.append(url))
    monkeypatch.setattr(maps,'restore_zoom',lambda:state)
    monkeypatch.setattr(maps,'refreshed',lambda *_args:{**state,'refresh':{}})
    with pytest.raises(browser_mod.ViewUnavailable,match='area_refresh_unverified'):
        maps.position_query_view(cell)
    state['path'] = '/maps/search/bagel+shop/@42.21466,-83.1885,15z'
    assert maps.position_query_view(cell)['refresh']['trigger'] == 'query_navigation'
    assert all('/maps/search/bagel%20shop/' in url and ',15z?' in url for url in urls)


def test_successful_final_drag_is_checked(monkeypatch):
    state = local_state()
    view = browser_mod.view_for(state)
    cell = Cell('cell', view.center, view.rect)
    before = {**state, 'path':state['path'].replace('-83.188500', '-83.185000')}
    page = ReplayPage(before)
    maps = browser_mod.MapsBrowser(page)
    landings = iter([before]*5 + [state])
    monkeypatch.setattr(maps, 'drag', lambda *_args: 1)
    monkeypatch.setattr(maps, 'settle_camera', lambda: next(landings))

    assert maps.move_to(cell, before) == (before, 1)


def test_worker_cleanup_reaches_detached_owned_processes_only():
    job_id = uuid4().hex
    env = {**os.environ, sweep.WORKER_PROCESS_TAG: job_id}
    command = [sys.executable, '-c', 'import time; time.sleep(30)']
    with subprocess.Popen(command, env=env, start_new_session=True) as owned:
        with subprocess.Popen(command, start_new_session=True) as unrelated:
            try:
                assert sweep.close_remaining_worker_processes(job_id) == 1
                assert owned.wait(timeout=5) != 0
                assert unrelated.poll() is None
            finally:
                if owned.poll() is None:
                    owned.kill()
                unrelated.terminate()


def test_search_metadata_joins_exact_listing_and_preserves_dated_hours():
    # Shape observed in the browser-loaded Maps search result for Galindo's.
    row=[None]*260
    row[4]=[None]*7+[4.4,1306]
    row[7]=['https://www.galindosmexican.com/']
    row[9]=[None,None,42.2077675,-83.1812248]
    row[10]='0x883b3741339bc9b3:0x49b789553913068'
    row[11]="Galindo's A Taste of Mexico"
    row[13]=['Mexican restaurant','Restaurant']
    row[30]='America/Detroit'
    row[39]='13754 Fort St, Southgate, MI 48195'
    row[75]=[[[4,None,None,None,1,['Order online','ignored Google chooser URL']]]]
    row[78]='ChIJs8mbM0E3O4gRaDCRU5V4mwQ'
    row[178]=[['(734) 324-1141',None,None,'+17343241141']]
    row[203]=[[['Thursday',4,[2026,11,19],[['11 AM–9 PM',[[11],[21]]]]],
              ['Friday',5,[2026,11,20],[['Closed']]]],
              [None,None,None,None,['Open · Closes 9 PM']]]
    payload=[None]*65
    payload[64]=[[None,row]]

    places=places_from_search(b")]}'\n"+json.dumps(payload).encode())
    matched=enrich_card({'key':row[10],'text':["Galindo's A Taste of Mexico"]},places)
    assert (matched['rating'],matched['review_count']) == (4.4,1306)
    assert matched['hours_status'] == 'Open · Closes 9 PM'
    assert matched['opening_hours'] == [
        {'date':'2026-11-19','day':'Thursday','intervals':['11 AM–9 PM']},
        {'date':'2026-11-20','day':'Friday','intervals':['Closed']},
    ]
    assert matched['address'] == row[39]
    assert matched['website'] == row[7][0]
    assert matched['phone'] == '+17343241141'
    assert matched['has_ordering_action'] is True
    assert 'ignored Google chooser URL' not in repr(matched)
    unmatched=enrich_card({'key':'0x1:0x2','text':[]},places)
    assert unmatched['rating'] is None and unmatched['opening_hours'] is None
    assert not unmatched['has_ordering_action']


def test_current_card_rating_wins_and_unknown_does_not_mean_zero_reviews():
    card={'key':'0x1:0x2','rating_label':'4.7 stars 1,249 Reviews','text':['Open · Closes 2 AM','Order online']}
    place={'0x1:0x2':{'rating':4.6,'review_count':1240}}
    observed=enrich_card(card,place)
    assert (observed['rating'],observed['review_count']) == (4.7,1249)
    assert observed['hours_status'] == 'Open · Closes 2 AM'
    assert observed['has_ordering_action']
    assert enrich_card({'key':'other','text':['No reviews']},place)['review_count'] == 0
    assert enrich_card({'key':'other','text':['4.8(1.2K)']},place)['review_count'] is None
    assert places_from_search(b'unknown response shape') == {}


def test_hover_preview_validates_exact_listing_id():
    row = [None]*260
    row[9] = [None,None,42.303262,-83.2558283]
    row[10:12] = ['0x1:0x2','Detroit Perk Coffee House']
    row[13] = ['Coffee shop']
    body = b")]}'\n"+json.dumps([None]*6+[row]).encode()
    place = place_from_preview(body,'0x1:0x2')
    assert place['categories'] == ['Coffee shop']
    assert place['point'] == row[9][2:]
    assert place_from_preview(body,'0x1:0x3') is None


def test_pin_tint_distinguishes_orange_and_red_with_the_same_icon():
    def varint(number):
        output = bytearray()
        while number >= 128:
            output.append((number & 127) | 128)
            number >>= 7
        output.append(number)
        return bytes(output)

    def field(number,value,wire=2):
        size = varint(len(value)) if wire == 2 else b''
        return varint(number*8+wire)+size+value

    def pair(left,top,wire_format,wire):
        return field(1,struct.pack(wire_format,left),wire)+field(2,struct.pack(wire_format,top),wire)

    def pin_record(listing_id,tint):
        icon = field(1,field(1,b'/modern_pinlet/restaurant_pinlet_v4-2-medium.png&scale=4'))
        window = field(1,field(1,b'forage_window_v1-2-medium.png'))+field(3,tint,5)
        box = field(1,pair(-14,-29,'<f',5))+field(2,pair(28,32,'<f',5))
        component = field(2,box)+field(4,field(1,window)+field(1,icon))
        render = field(4,component)+field(10,field(1,pair(600,350,'<f',5)))
        device_rect = field(6,field(1,pair(1000,600,'<f',5)))
        feature = (field(25000004,field(1,field(2,b'Example Restaurant')))
                   +field(25000019,field(20,field(1,field(1,listing_id))))
                   +field(25000048,device_rect+field(13,pair(42.3,-83.2,'<d',1))))
        return field(2,field(1,feature)+field(10000,field(1,render)))

    frame = field(42,pin_record(b'0x1:0x2',bytes.fromhex('2681ff00'))
                  +pin_record(b'0x1:0x3',bytes.fromhex('3543ea00')))
    assert food_pins(frame) == [
        FoodPin('0x1:0x2','Example Restaurant','restaurant',(42.3,-83.2),(614,366))
    ]
    assert food_pins(frame,device_pixel_ratio=2) == [
        FoodPin('0x1:0x2','Example Restaurant','restaurant',(42.3,-83.2),(514,316))
    ]


def test_pin_hover_reuses_success_across_workers_and_map_positions(tmp_path, monkeypatch):
    first = PinHovers(ReplayPage(local_state()),tmp_path)
    second = PinHovers(ReplayPage(local_state()),tmp_path)
    key = '0x1:0x2'
    pin = FoodPin(key,'Example Café','cafe',(42.3,-83.2),(550,340))
    moved = FoodPin(key,pin.name,pin.icon,pin.point,(780,440))
    attempted = []

    def preview(target, pane):
        attempted.append(target.cursor)
        assert second.capture(moved,pane) == ('in_use',None)
        if len(attempted) == 2:
            return {'key':key,'name':target.name,'point':list(target.point)}

    monkeypatch.setattr(first,'preview',preview)
    monkeypatch.setattr(second,'preview',lambda *_:pytest.fail('unexpected repeated hover'))
    assert first.capture(pin,None,allow_hover=False) == ('loaded_only',None)
    assert first.capture(pin,None) == ('unverified',None)
    assert not hover_receipt_path(tmp_path,key).exists()
    status, saved = first.capture(moved,None)
    assert status == 'captured'
    assert second.capture(pin,None) == ('reused',saved)
    assert second.capture(pin,None,allow_hover=False) == ('reused',saved)
    assert attempted == [pin.cursor,moved.cursor]


def test_pin_settling_waits_for_a_late_orange_pin(tmp_path,monkeypatch):
    page = ReplayPage(local_state())
    hovers = PinHovers(page,tmp_path)
    pin = FoodPin('0x1:0x2','Example Café','cafe',(42.3,-83.2),(550,340))
    monkeypatch.setattr(pins_mod.time,'monotonic',lambda:page.elapsed)
    monkeypatch.setattr(hovers,'visible_pins',lambda _: [pin] if page.elapsed >= 4.1 else [])
    visible,settled,elapsed = hovers.settled_visible_pins(page.state)
    assert visible == [pin] and settled
    assert elapsed == pytest.approx(5.3)


def test_pin_watch_preserves_late_pins_even_if_they_exit_the_final_frame(tmp_path,monkeypatch):
    page = ReplayPage(local_state())
    hovers = PinHovers(page,tmp_path)
    pin = FoodPin('0x1:0x2','Late Café','cafe',(42.3,-83.2),(550,340))
    monkeypatch.setattr(pins_mod.time,'monotonic',lambda:page.elapsed)
    monkeypatch.setattr(hovers,'loaded_pins',lambda: [pin] if 10 <= page.elapsed < 12 else [])
    seen, latest, settled, elapsed, late = hovers.observe_loaded(8,4)
    assert (seen,latest,settled,elapsed,late) == ({pin.key:pin},[],True,8,1)
    assert page.elapsed == 12
