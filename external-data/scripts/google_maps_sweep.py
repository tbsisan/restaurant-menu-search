#!/usr/bin/env python3
"""Plan, run, resume and inspect a two-pass Google Maps sweep."""
from __future__ import annotations

import argparse
import hashlib
import json
import math
import os
from pathlib import Path
import re
import signal
import subprocess
import time
from uuid import uuid4

from google_maps_sweep_pins import PIN_MIN_SETTLE_SECONDS, PIN_QUIET_SECONDS
from google_maps_sweep_plan import (
    BATCH_SIZE_RANGE, SUPPORTED_ZOOMS, ZOOM, coordinates, geographic_box, identifier, manifest,
    pilot, plan, read_shards, split_shards,
)
from menu_capture_storage import CaptureLockedError, atomic_json, capture_lock, validate_object
from menu_harvest_orchestrator_core import HarvestProvider, iso, parse_iso, profile_ids, read_state, run_dispatch, utcnow
from resolve_proxy_env import DEFAULT_POOL, DEFAULT_PROFILE_MAP, DEFAULT_SECRETS, load_export_file, resolve_profile
from scrape_network_policy import require_resolved_route

ROOT = Path(__file__).resolve().parents[2]
DEFAULT_BOUNDARY = ROOT/'external-data/derived/downriver-overture-extraction.json'
DEFAULT_WORKSPACE = ROOT/'external-data/raw-untracked/google-maps-sweep'
DEFAULT_PIN_STORE = DEFAULT_WORKSPACE/'pin-details'
DEFAULT_BROWSER = Path.home()/'.local/opt/camoufox-venv/bin/python'
DEFAULT_BROWSER_CACHE = Path(os.environ.get('XDG_CACHE_HOME') or Path.home()/'.cache')
DEFAULT_SEED = 16
COMPLETE_REASONS = {'explicit_end', 'verified_empty'}
INCOMPLETE_FEED_REASONS = {'bottom_unconfirmed', 'spinner_stalled'}
WORKER_PROCESS_TAG = 'RESTAURANT_MAPS_SWEEP_JOB'
BROWSER_EXIT_GRACE = 5


def owned_worker_pids(job_ids):
    tags = {f'{WORKER_PROCESS_TAG}={job_id}'.encode(): job_id for job_id in job_ids}
    if not tags:
        return {}
    owners = {}
    for process in Path('/proc').glob('[0-9]*'):
        try:
            matched = tags.keys() & set((process/'environ').read_bytes().split(b'\0'))
        except OSError:
            continue
        if matched:
            owners[int(process.name)] = tags[matched.pop()]
    return owners


def signal_owned_worker_pid(pid, job_id, sig):
    # A pidfd avoids signalling an unrelated process if a browser exits and
    # Linux reuses its PID between the ownership check and signal delivery.
    try:
        fd = os.pidfd_open(pid)
    except OSError:
        return False
    try:
        tag = f'{WORKER_PROCESS_TAG}={job_id}'.encode()
        if tag in Path(f'/proc/{pid}/environ').read_bytes().split(b'\0'):
            signal.pidfd_send_signal(fd, sig)
            return True
    except OSError:
        pass
    finally:
        os.close(fd)
    return False


def close_remaining_worker_processes(job_id):
    # Playwright can launch Firefox in a separate process group. The launch
    # tag is inherited by the driver, browser and subprocesses across groups.
    owned = set(owned_worker_pids([job_id])) - {os.getpid()}
    for pid in owned:
        signal_owned_worker_pid(pid, job_id, signal.SIGTERM)
    deadline = time.monotonic() + BROWSER_EXIT_GRACE
    while owned and time.monotonic() < deadline:
        time.sleep(.2)
        if not (set(owned_worker_pids([job_id])) - {os.getpid()}):
            return len(owned)
    survivors = set(owned_worker_pids([job_id])) - {os.getpid()}
    for pid in survivors:
        signal_owned_worker_pid(pid, job_id, signal.SIGKILL)
    return len(owned | survivors)


def read_json(path):
    return json.loads(path.read_text(encoding='utf-8'))


def area_path(args, cell):
    return args.workspace/'areas'/f'{cell.key}.json'


def receipt(args, cell):
    path = area_path(args, cell)
    try:
        value = read_json(path)
    except FileNotFoundError:
        return None
    validate_object(value, schema_version=1,
                    fields={'cell':str,'manifest':str,'attempt':str,'status':str,'cards':list})
    if (value['cell'],value['manifest']) != (cell.key,args.manifest_id):
        raise ValueError(f'Receipt identity mismatch at {path}')
    if (not re.fullmatch(r'[a-zA-Z0-9_-]{1,40}',value['attempt'])
            or value['status'] == 'complete' and value.get('reason') not in COMPLETE_REASONS
            or value['status'] not in ('complete','incomplete','in_progress')):
        raise ValueError(f'Invalid receipt state at {path}')
    return value


def needs_work(args, cell):
    value = receipt(args, cell)
    if value is None or value['status'] == 'in_progress':
        return True
    if getattr(args,'refresh_pin_checks',False) and pin_check_needs_refresh(args,value):
        return True
    if value['status'] == 'incomplete' and args.retry_incomplete_before:
        finished = parse_iso(value.get('finished_at'))
        return finished is None or finished < parse_iso(args.retry_incomplete_before)
    return False


def pin_check_needs_refresh(args, area):
    pins = area.get('pin_capture',{})
    selected = getattr(args,'refresh_pin_area',())
    if area['status'] != 'complete' or (selected and area['cell'] not in selected):
        return False
    if (selected and args.retry_incomplete_before and pins.get('status') in ('partial','unavailable')):
        finished = parse_iso(area.get('finished_at'))
        if finished is None or finished < parse_iso(args.retry_incomplete_before):
            return True
    return (not pins.get('feedback_prompt_handling')
            or pins.get('settle_min_seconds',0) < args.pin_settle_seconds
            or pins.get('watch_seconds',0) < args.pin_watch_seconds)


def profile_directory(args, profile):
    return args.workspace/'profiles'/hashlib.sha256(profile.encode()).hexdigest()[:20]


def profile_lock(args, profile):
    return profile_directory(args,profile)/'worker.lock'


def profile_busy(args, profile):
    try:
        with capture_lock(profile_lock(args,profile)):
            return False
    except CaptureLockedError:
        return True


def resolve_datacenter(args, profile):
    pool, profile_map = read_json(args.pool), read_json(args.profile_map)
    values = resolve_profile(pool,profile_map,profile,load_export_file(args.secrets))
    if values.get('CAMOFOX_PROXY_KIND') not in ('static','datacenter'):
        raise ValueError(f'Expected configured datacenter egress for {profile}')
    require_resolved_route(values, 'Google Maps discovery')
    return values


def launch(args, profile, shard, state):
    job_id = uuid4().hex[:12]
    log_path = args.log_dir/f'{job_id}.log'
    done = args.log_dir/f'{job_id}.done.json'
    args.log_dir.mkdir(parents=True,exist_ok=True)
    command = [str(args.browser_python), '-u', str(Path(__file__).resolve()),
               '--workspace',str(args.workspace),'--pool',str(args.pool),
               '--profile-map',str(args.profile_map),'--secrets',str(args.secrets),
               '--pin-store',str(args.pin_store),
               '--pin-settle-seconds',str(args.pin_settle_seconds),
               '--pin-watch-seconds',str(args.pin_watch_seconds),
               '--_worker',shard.key,'--profile-id',profile,'--_done-file',str(done)]
    headful = args.headful
    if args.headed_slots is not None:
        active_headed = sum(job.get('headful',True) for job in state['jobs'].values())
        headful = active_headed < args.headed_slots
    if headful:
        command.append('--headful')
    if args.retry_incomplete_before:
        command.extend(('--retry-incomplete-before',args.retry_incomplete_before))
    if args.worker_batch_limit is not None:
        command.extend(('--worker-batch-limit', str(args.worker_batch_limit)))
    if args.query_variant:
        command.extend(('--query-variant', args.query_variant))
    if args.refresh_pin_checks:
        command.append('--refresh-pin-checks')
        for area in args.refresh_pin_area:
            command.extend(('--refresh-pin-area',area))
    env = dict(os.environ, XDG_CACHE_HOME=str(args.browser_cache))
    env[WORKER_PROCESS_TAG] = job_id
    with log_path.open('w',encoding='utf-8') as log:
        process = subprocess.Popen(command, stdout=log, stderr=subprocess.STDOUT,
                                   start_new_session=True, env=env)
    job = {'job_id':job_id,'pid':process.pid,'profile_id':profile,'mode':'viewport','headful':headful,
           'started_at':iso(),'log':str(log_path),'done_file':str(done),'status':'running'}
    state['jobs'][job_id] = job
    return job


def adapter(args, shards):
    return HarvestProvider(
        name='google-maps', modes=('viewport',), load_targets=lambda:shards,
        completed=lambda targets: [(s.key,'viewport') for s in targets
                                   if all(not needs_work(args,c) for c in s.cells)],
        recent=lambda _targets,_cooldown:[],
        output_path=lambda shard,_mode:area_path(args,shard.cells[0]),
        launch=lambda profile,shard,_mode,_mean,state:launch(args,profile,shard,state),
    )


def start_receipt(args, done, cell, profile, route, egress=None):
    path = area_path(args,cell)
    previous = receipt(args,cell)
    if previous is not None:
        archive = args.workspace/'attempts'/cell.key
        atomic_json(archive/f'{previous["attempt"]}.json',previous)
    value = {'schema_version':1,'manifest':args.manifest_id,'cell':cell.key,'attempt':done.name.split('.')[0],
             'status':'in_progress','started_at':iso(),'profile':profile,'route':route,'egress':egress,
             'planned_center':coordinates(*cell.center),'assigned_bounds':geographic_box(cell.core),'cards':[]}
    atomic_json(path,value)
    return path,value


def capture_cell(args, browser, cell, values, proof, should_stop, previous=None):
    from google_maps_sweep_browser import ViewUnavailable, view_for
    path, value = start_receipt(args,args._done_file,cell,args.profile_id[0],values['CAMOFOX_PROXY_ROUTE_ID'],proof)
    if getattr(args,'query_variant',None):
        value['query_variant'] = args.query_variant

    def publish(state,cards):
        view = view_for(state)
        value.update(view.evidence())
        value.update(path=state['path'].split('/data=')[0],limited_view=state['limited'],
                     cards=cards, last_saved_at=iso())
        atomic_json(path,value)

    if previous and args.refresh_pin_checks and pin_check_needs_refresh(args,previous):
        value.update(cards=previous['cards'],sidebar_reused_from_attempt=previous['attempt'])
        atomic_json(path,value)
    try:
        if (previous and previous.get('limited_view')
                and previous.get('reason') in INCOMPLETE_FEED_REASONS and browser.query
                and previous.get('refresh',{}).get('trigger') != 'query_navigation'):
            # Give a limited feed a fresh document at the planned center.
            state = browser.position_query_view(cell)
        else:
            state = browser.position(cell)
        value['refresh'] = state['refresh']
        if 'sidebar_reused_from_attempt' in value:
            reason = previous['reason']
            publish(state,value['cards'])
        else:
            reason = browser.scroll_results(state,cell,publish)
        if browser.pin_hovers is None:
            value['pin_capture'] = {'status':'skipped','reason':'keyword_search'}
        else:
            capture_cell_pins(browser,cell,value,path,should_stop,
                              minimum=args.pin_settle_seconds,watch_seconds=args.pin_watch_seconds)
    except ViewUnavailable as exc:
        reason = str(exc)
        state = browser.read()
        view = view_for(state)
        if view:
            value.update(view.evidence())
            value.update(path=state['path'].split('/data=')[0],limited_view=state['limited'])
    value.update(reason=reason,finish_count=len(value['cards']),finished_at=iso(),
                 status='complete' if reason in COMPLETE_REASONS else 'incomplete')
    atomic_json(path,value)
    pins = value.get('pin_capture',{})
    print(f'{cell.key}: {value["status"]} ({reason}), {len(value["cards"])} listings, '
          f'pin hovers {pins.get("status","unavailable")} '
          f'({pins.get("loaded",0)} loaded, {pins.get("visible",0)} visible, '
          f'{pins.get("late_discoveries",0)} late, {pins.get("captured",0)} captured, '
          f'{pins.get("reused",0)} reused, {pins.get("settle_seconds",0)}s settling)',flush=True)
    return value['status']


def capture_cell_pins(browser, cell, value, path, should_stop, *, minimum, watch_seconds):
    from google_maps_sweep_browser import view_for
    from google_maps_sweep_plan import contains

    state = browser.read()
    view = view_for(state)
    report = {'status':'unavailable','feedback_prompt_handling':True,
              'loaded':0,'visible':0,'loaded_only':0,'late_discoveries':0,
              'captured':0,'reused':0,'unverified':0,'in_use':0,'invalid_receipt':0,
              'settle_min_seconds':minimum,'settle_seconds':0,'settled':False,'watch_seconds':watch_seconds}
    value['pin_capture'] = report
    if not view or view.zoom != browser.zoom or not contains(view.rect,cell.core):
        return
    if should_stop():
        raise KeyboardInterrupt
    browser.dismiss_feedback_prompt()
    pins, live, settled, waited, late = browser.pin_hovers.observe_loaded(minimum,watch_seconds)
    if browser.dismiss_feedback_prompt():
        # The overlay was present during the first observations. Give the
        # uncovered viewport the entire settling and observation window.
        pins, live, settled, waited, late = browser.pin_hovers.observe_loaded(minimum,watch_seconds)
        if browser.dismiss_feedback_prompt():
            raise ViewUnavailable('maps_feedback_prompt_reappeared')
    report.update(settled=settled,settle_seconds=round(waited,2))
    current = browser.read()
    if view_for(current) != view:
        report.update(settled=False,reason='viewport_changed')
        return
    if live is None:
        report['reason']='renderer_unavailable'
        if not pins:
            return
    cards = {card['key'] or card['url']:card for card in value['cards']}
    west,south,east,north = geographic_box(view.rect)
    surface = current['map']
    visible = {pin.key for pin in live or ()
               if south <= pin.point[0] <= north and west <= pin.point[1] <= east
               and current['visibleLeft'] < pin.cursor[0] < surface['right']
               and surface['top'] < pin.cursor[1] < surface['bottom']}
    report.update(status='in_progress',loaded=len(pins),visible=len(visible),late_discoveries=late)
    visible_successes = 0
    for pin in sorted(pins.values(),key=lambda pin:pin.key not in visible):
        if should_stop():
            raise KeyboardInterrupt
        can_hover = pin.key in visible
        if can_hover and browser.dismiss_feedback_prompt() and view_for(browser.read()) != view:
            raise ViewUnavailable('viewport_changed')
        outcome, saved = browser.pin_hovers.capture(pin,current['pane'],allow_hover=can_hover)
        report[outcome] += 1
        if can_hover and saved:
            visible_successes += 1
        card = pin.card()
        if saved:
            card.update(saved['place'],pin_hover_captured_at=saved['captured_at'])
        if old := cards.get(pin.key):
            card.update({key:field for key,field in old.items() if field is not None})
            card['discovery_sources'] = list(dict.fromkeys([*old.get('discovery_sources',['sidebar']),'map_pin']))
            if saved and saved['place'].get('has_ordering_action'):
                card['has_ordering_action'] = True
        cards[pin.key] = dict(card,pin_hover_status=outcome)
        value.update(cards=list(cards.values()),last_saved_at=iso())
        atomic_json(path,value)
    report['status'] = 'complete' if settled and live is not None and visible_successes == len(visible) else 'partial'


def worker(args, shard):
    from camoufox.sync_api import Camoufox
    from google_maps_sweep_browser import MapsBrowser, browser_options, verify_egress
    from google_maps_sweep_pins import OBSERVER_ADDON
    profile, = args.profile_id
    stopping = False

    def interrupt(_signum,_frame):
        nonlocal stopping
        stopping = True

    signal.signal(signal.SIGTERM,interrupt)
    totals = {'complete':0,'incomplete':0}
    code, unproductive = 0, False
    stage = 'open capture locks'
    try:
        with capture_lock(profile_lock(args,profile)), capture_lock(args.workspace/'jobs'/f'{shard.key}.lock'):
            pending = [c for c in shard.cells if needs_work(args,c)]
            if pending and not stopping:
                stage = 'resolve proxy'
                values = resolve_datacenter(args,profile)
                stage = 'launch Camoufox'
                options = browser_options(values,args.headful)
                if args.query and not args.headful:
                    # Parallel background Maps queries need less rendering work
                    # between settled view checks.
                    options['firefox_user_prefs'] = {'layout.frame_rate': 20}
                with Camoufox(persistent_context=True, user_data_dir=str(profile_directory(args,profile)/'browser'),
                              addons=[] if args.query else [str(OBSERVER_ADDON)],
                              **options) as context:
                    try:
                        stage = 'verify browser egress'
                        page = context.pages[0] if context.pages else context.new_page()
                        proof = verify_egress(page)
                        browser = MapsBrowser(page,zoom=args.zoom,query=args.query,
                                              pin_store=None if args.query else args.pin_store)
                        for index, cell in enumerate(pending):
                            if index and not stopping:
                                browser.pause_between_areas()
                            if stopping:
                                break
                            previous = receipt(args,cell)
                            retry_feed = bool(previous and previous.get('reason') in INCOMPLETE_FEED_REASONS)
                            if not index or retry_feed:
                                stage = 'initialize Maps search'
                                browser.seed(cell,restaurants_open=retry_feed)
                            stage = 'capture areas'
                            totals[capture_cell(args,browser,cell,values,proof,lambda:stopping,previous)] += 1
                        stage = 'close Camoufox context'
                    finally:
                        print('Closing owned Camoufox context',flush=True)
                print('Closed owned Camoufox context',flush=True)
            if stopping:
                raise KeyboardInterrupt
    except KeyboardInterrupt:
        code = 130
        print('Interrupted. Durable area receipts will be reused.',flush=True)
    except Exception as exc:
        code, unproductive = 1, True
        # Browser exceptions can include launch arguments. Log only their type.
        from google_maps_sweep_browser import ViewUnavailable
        detail = f' ({exc})' if isinstance(exc,ViewUnavailable) else ''
        print(f'Worker stopped during {stage} with {type(exc).__name__}{detail}',flush=True)
    finally:
        job_id = args._done_file.name.split('.')[0]
        if os.environ.get(WORKER_PROCESS_TAG) == job_id:
            stopped = close_remaining_worker_processes(job_id)
            if stopped:
                print(f'Cleaned up {stopped} remaining owned processes',flush=True)
        atomic_json(args._done_file,{'finished_at':iso(),'exit_code':code,
                                    'unproductive':unproductive,'metrics':totals})
    return code


def summary(args, shards):
    counts = {'pending':0,'in_progress':0,'complete':0,'incomplete':0}
    for shard in shards:
        for cell in shard.cells:
            value = receipt(args,cell)
            counts[value['status'] if value else 'pending'] += 1
    print(f'{len(shards)} browser jobs, {sum(counts.values())} areas: '
          + ', '.join(f'{count} {status}' for status,count in counts.items()),flush=True)
    return counts


def parser():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument('--workspace', type=Path, default=DEFAULT_WORKSPACE)
    p.add_argument('--pin-store', type=Path, default=DEFAULT_PIN_STORE,
                   help='shared location for successful pin hover receipts across sweeps')
    p.add_argument('--pin-settle-seconds', type=float, default=PIN_MIN_SETTLE_SECONDS,
                   help='minimum time after sidebar capture for the pin renderer to settle')
    p.add_argument('--pin-watch-seconds', type=float, default=0,
                   help='additional observation window for late food pins')
    p.add_argument('--boundary', type=Path, default=DEFAULT_BOUNDARY)
    p.add_argument('--zoom', type=int, choices=SUPPORTED_ZOOMS, help='zoom for a new plan (default 16)')
    p.add_argument('--query', type=lambda value:value.strip(), help='Google Maps search term for a new plan')
    p.add_argument('--passes', type=int, choices=(1,2), help='coverage passes for a new plan (default 2)')
    p.add_argument('--pilot', action='store_true', help='plan just four areas near Southgate in two jobs')
    p.add_argument('--cells-per-job', type=int, help='use a fixed batch size for a new plan instead of drawing 5–15')
    p.add_argument('--worker-batch-limit', type=int,
                   help='split saved batches into smaller assignments without changing area receipts')
    p.add_argument('--query-variant', type=str.strip,
                   help='use alternate wording for outstanding areas in a saved keyword sweep')
    p.add_argument('--random-seed', type=int, default=DEFAULT_SEED)
    p.add_argument('--run', action='store_true', help='launch or resume the saved sweep')
    p.add_argument('--status', action='store_true', help='inspect receipts and scheduler state')
    p.add_argument('--once', action='store_true', help='perform one scheduler poll')
    p.add_argument('--headful', action='store_true', help='show native browser windows')
    p.add_argument('--headed-slots', type=int,
                   help='show up to this many worker windows and run additional workers headless')
    p.add_argument('--average-concurrency', type=int, default=2)
    p.add_argument('--min-concurrency', type=int, help='immediately refill slots below this floor')
    p.add_argument('--max-concurrency', type=int, help='hard cap for stochastic launches')
    p.add_argument('--poll-seconds', type=float, default=3)
    p.add_argument('--profile-id', action='append', help='repeat to select configured egress profiles')
    p.add_argument('--pool', type=Path, default=DEFAULT_POOL)
    p.add_argument('--profile-map', type=Path, default=DEFAULT_PROFILE_MAP)
    p.add_argument('--secrets', type=Path, default=DEFAULT_SECRETS)
    p.add_argument('--browser-python', type=Path, default=DEFAULT_BROWSER)
    p.add_argument('--browser-cache', type=Path, default=DEFAULT_BROWSER_CACHE)
    p.add_argument('--unpause-profile', action='append')
    p.add_argument('--clear-blocked-work', action='store_true')
    p.add_argument('--retry-incomplete-before', metavar='UTC_TIMESTAMP',
                   help='revisit incomplete areas finished before this fixed date/time')
    p.add_argument('--refresh-pin-checks', action='store_true',
                   help='refresh older pin checks while reusing saved sidebar results')
    p.add_argument('--refresh-pin-area', action='append', default=[], metavar='AREA',
                   help='narrow --refresh-pin-checks to a planned area, repeat for multiple areas')
    p.add_argument('--_worker', help=argparse.SUPPRESS)
    p.add_argument('--_done-file', type=Path, help=argparse.SUPPRESS)
    # Area workers own a fixed geographic batch and dispatch when a slot opens.
    p.set_defaults(continuous=True, mean_per_section=1, mean_per_section_jitter=0,
                   same_restaurant_cooldown_hours=0, duration_ema_alpha=.25,
                   max_unproductive_attempts=2)
    return p


def main(argv=None):
    p = parser()
    args = p.parse_args(argv)
    if args.query == '':
        p.error('--query requires a nonempty search term')
    args.workspace = args.workspace.expanduser().resolve()
    args.pin_store = args.pin_store.expanduser().resolve()
    if args.min_concurrency is not None or args.max_concurrency is not None:
        args.continuous = False
    if (args.cells_per_job is not None and args.cells_per_job < 2) or args.average_concurrency < 1:
        p.error('--cells-per-job needs at least two and --average-concurrency must be positive')
    if args.worker_batch_limit is not None and args.worker_batch_limit < 1:
        p.error('--worker-batch-limit must be positive')
    if args.headed_slots is not None and args.headed_slots < 0:
        p.error('--headed-slots cannot be negative')
    if not math.isfinite(args.pin_settle_seconds) or args.pin_settle_seconds < PIN_QUIET_SECONDS:
        p.error(f'--pin-settle-seconds must be finite and at least {PIN_QUIET_SECONDS:g}')
    if not math.isfinite(args.pin_watch_seconds) or args.pin_watch_seconds < 0:
        p.error('--pin-watch-seconds must be finite and nonnegative')
    if args.retry_incomplete_before:
        stamp = parse_iso(args.retry_incomplete_before)
        if stamp is None or stamp.utcoffset() is None or stamp > utcnow():
            p.error('--retry-incomplete-before requires an ISO date/time with UTC offset no later than now')
    plan_file = args.workspace/'plan.json'
    try:
        document = read_json(plan_file)
    except FileNotFoundError:
        if args._worker or args.status:
            p.error(f'No sweep plan at {plan_file}')
        with capture_lock(args.workspace/'plan.lock'):
            if plan_file.exists():
                document = read_json(plan_file)
            else:
                bounds = read_json(args.boundary)['bbox_west_south_east_north']
                zoom = args.zoom or ZOOM
                shards = plan(bounds,seed=args.random_seed,cells_per_job=args.cells_per_job,zoom=zoom,passes=args.passes or 2)
                if args.pilot:
                    shards = pilot(shards,(42.21466,-83.18850))
                document = manifest(bounds,shards,args.random_seed,zoom=zoom)
                document['pilot'] = args.pilot
                document['batch_size'] = args.cells_per_job or list(BATCH_SIZE_RANGE)
                if args.query:
                    document['query'] = args.query
                if args.passes == 1:
                    document['passes'] = 1
                atomic_json(plan_file,document)
    if args.pilot and not document.get('pilot'):
        p.error('--pilot requires a workspace with no plan or an existing pilot plan')
    shards = split_shards(read_shards(document), args.worker_batch_limit)
    if args.refresh_pin_area:
        area_keys = {cell.key for shard in shards for cell in shard.cells}
        if not args.refresh_pin_checks or set(args.refresh_pin_area) - area_keys:
            p.error('--refresh-pin-area needs --refresh-pin-checks and an area key from the saved plan')
    if args.zoom is not None and args.zoom != document['zoom']:
        p.error('The saved plan uses a different zoom. Use a separate workspace for a new plan.')
    if args.query is not None and args.query != document.get('query'):
        p.error('The search term must be nonempty and match the saved plan.')
    if args.passes is not None and args.passes != document.get('passes',2):
        p.error('The coverage pass count must match the saved plan.')
    args.zoom = document['zoom']
    args.query = document.get('query')
    if args.query_variant is not None:
        if not args.query or not args.query_variant:
            p.error('--query-variant requires a keyword plan and nonempty alternate wording')
        args.query = args.query_variant
    if args.query and args.refresh_pin_checks:
        p.error('Keyword sweeps capture search results and do not collect unrelated map pins.')
    args.manifest_id = identifier(document)
    if args._worker:
        shard = next((s for s in shards if s.key == args._worker),None)
        if shard is None or not args._done_file or len(args.profile_id or []) != 1:
            p.error('Invalid worker arguments')
        return worker(args,shard)
    args.state = args.workspace/'scheduler.json'
    args.log_dir = args.workspace/'logs'
    summary(args,shards)
    if args.run and not args.status:
        assigned = {shard.key for shard in shards}
        previous_jobs = read_state(args.state)['jobs'].values()
        if owned_worker_pids([job['job_id'] for job in previous_jobs if job['target_name'] not in assigned]):
            p.error('Stop workers with the previous batch assignments before changing the batch limit.')
        if not os.access(args.browser_python,os.X_OK):
            p.error('Set --browser-python to the installed official Camoufox Python environment')
        profiles = profile_ids(args.profile_map,args.profile_id,prefix='doordash-warmup-')
        routes = [resolve_datacenter(args,name)['CAMOFOX_PROXY_ROUTE_ID'] for name in profiles]
        if len(routes) != len(set(routes)):
            p.error('Each selected browser profile needs a distinct datacenter route')
    if args.run or args.status or args.unpause_profile or args.clear_blocked_work:
        result = run_dispatch(args,[adapter(args,shards)],namespaced=True,
                              profile_busy=lambda name:profile_busy(args,name))
        if args.run and not args.status:
            counts = summary(args,shards)
            if not args.once and counts['incomplete']:
                return result or 2
        return result
    print(f'Plan saved to {plan_file}')
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
