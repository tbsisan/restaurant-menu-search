"""The home connection must not be a full-capture fallback at any entry point."""
import argparse
import ast
import importlib.util
import json
from pathlib import Path
from unittest.mock import Mock

import pytest

import scrape_network_policy as policy
import menu_harvest_orchestrator_core as core
import orchestrate_menu_harvests as fleet
import orchestrate_doordash_harvests as dd
import orchestrate_toast_harvests as toast_fleet
import orchestrate_grubhub_harvests as gh_fleet
import orchestrate_ubereats_harvests as ue_fleet
import orchestrate_clover_harvests as clover_fleet
import spike_doordash_network_capture as dd_capture
import scrape_toast_menu as toast
import scrape_clover_menu as clover
import scrape_beyondmenu_menu as beyondmenu
import scrape_spoton_menu as spoton

ROOT=Path(__file__).resolve().parents[2]
PROXY={'host':'proxy.test','port':8000,'username':'fixture','password':'fixture'}
RESOLVED={'CAMOFOX_PROXY_'+k.upper():str(v) for k,v in PROXY.items()}


@pytest.mark.parametrize('proxy',[None,{}, {'host':'proxy.test'}, {**PROXY,'port':0}, {**PROXY,'password':''}])
def test_missing_or_partial_proxy_is_not_direct_permission(proxy):
    with pytest.raises(RuntimeError,match='home/direct captures are disabled'):
        policy.require_capture_proxy(proxy)


def test_complete_proxy_can_be_used_but_not_inherited_to_mask_bad_worker_resolution(monkeypatch):
    assert policy.require_capture_proxy(PROXY)==PROXY
    for k,v in RESOLVED.items():monkeypatch.setenv(k.replace('CAMOFOX_','CAMOUFOX_'),v)
    with pytest.raises(RuntimeError):policy.require_resolved_route({})
    policy.require_resolved_route(RESOLVED)


@pytest.mark.parametrize('command',[dd_capture.cmd_harvest,dd_capture.cmd_items])
def test_doordash_full_commands_reject_direct_existing_tabs_without_touching_browser(command):
    c=Mock();c.proxy=None
    with pytest.raises(RuntimeError,match='home/direct'):
        command(c,argparse.Namespace())
    c.current_tab.assert_not_called();c.evaluate.assert_not_called();c.open_tab.assert_not_called()


def test_resumed_doordash_context_gets_a_route_probe_and_only_the_probe_is_closed():
    c=Mock();c.proxy=PROXY;c.open_tab.return_value='probe'
    policy.verify_existing_capture_profile(c,argparse.Namespace(),'DoorDash harvest')
    c.open_tab.assert_called_once()
    assert c.open_tab.call_args.args[0]=='https://icanhazip.com/'
    c.close_tab.assert_called_once_with('probe')
    c.close_session.assert_not_called()


def test_failed_existing_profile_route_probe_does_not_touch_menu():
    c=Mock();c.proxy=PROXY;c.open_tab.side_effect=RuntimeError('route verification failed')
    with pytest.raises(RuntimeError,match='route verification failed'):
        policy.verify_existing_capture_profile(c,argparse.Namespace(),'DoorDash harvest')
    c.evaluate.assert_not_called()


def test_toast_direct_full_capture_stops_before_backend_and_navigation(monkeypatch):
    c=Mock();c.proxy=None
    monkeypatch.setattr(toast,'proxy_from_environment',lambda:None)
    monkeypatch.setattr(toast,'CamoufoxRestClient',lambda *a:c)
    with pytest.raises(RuntimeError,match='home/direct'):
        toast.scrape(argparse.Namespace(server='http://service',user='test'))
    c.health.assert_not_called();c.open_tab.assert_not_called()


@pytest.mark.parametrize('no_options',[False,True])
def test_clover_direct_full_capture_stops_before_backend_or_navigation(monkeypatch,no_options):
    c=Mock();c.proxy=None
    monkeypatch.setattr(clover,'CamoufoxRestClient',lambda *a:c)
    with pytest.raises(RuntimeError,match='home/direct'):
        clover.scrape(argparse.Namespace(server='http://service',user='test',no_options=no_options))
    c.health.assert_not_called();c.open_tab.assert_not_called();c.evaluate.assert_not_called()


def test_grubhub_direct_full_capture_stops_before_sources_or_output(monkeypatch):
    path=ROOT/'.agents/skills/grubhub-menu-scraper-v2/scripts/scrape_grubhub_menu.py'
    spec=importlib.util.spec_from_file_location('gh_policy_probe',path);gh=importlib.util.module_from_spec(spec);spec.loader.exec_module(gh)
    c=Mock();c.proxy=None;monkeypatch.setattr(gh,'CamoufoxRestClient',lambda *a:c)
    with pytest.raises(RuntimeError,match='home/direct'):
        gh.scrape(argparse.Namespace(server='http://service',user='test',restaurant_slug='test'))
    c.health.assert_not_called();c.open_tab.assert_not_called()


@pytest.mark.parametrize('module',[fleet,dd,toast_fleet,gh_fleet,ue_fleet,clover_fleet])
def test_all_live_dispatchers_reject_unmapped_routes_before_backend_state_or_launch(tmp_path,monkeypatch,module):
    args=module.parser().parse_args(['--run','--once','--mean-per-section','1','--average-concurrency','1','--profile-id','unmapped'])
    args.state=tmp_path/'state.json';args.profile_map=tmp_path/'map.json';args.pool=tmp_path/'pool.json';args.secrets=tmp_path/'secrets.env'
    args.profile_map.write_text('{"profiles":[]}');args.pool.write_text('{"providers":{}}');args.secrets.write_text('')
    backend=Mock(side_effect=AssertionError('Preflight must reject before backend inspection'))
    monkeypatch.setattr(core,'is_official_backend',backend)
    with pytest.raises(RuntimeError,match='every selected profile needs a valid proxy route'):
        module.scheduler(args)
    assert not args.state.exists()
    assert not args.state.with_name(args.state.name+'.lock').exists()
    backend.assert_not_called()


def test_defined_profile_with_unknown_endpoint_is_not_a_verified_proxy(tmp_path):
    args=argparse.Namespace(pool=tmp_path/'pool',profile_map=tmp_path/'map',secrets=tmp_path/'secrets')
    args.pool.write_text('{"providers":{}}')
    args.profile_map.write_text('{"profiles":[{"profile_id":"p","route_id":"direct"}]}')
    args.secrets.write_text('')
    with pytest.raises(RuntimeError,match='every selected profile'):
        policy.validate_dispatch_routes(args,['p'])


def test_beyondmenu_direct_full_capture_stops_before_backend_or_navigation(monkeypatch):
    c=Mock();c.proxy=None
    monkeypatch.setattr(beyondmenu,'CamoufoxRestClient',lambda *a:c)
    with pytest.raises(RuntimeError,match='home/direct'):
        beyondmenu.scrape(argparse.Namespace(server='http://service',user='test'))
    c.health.assert_not_called();c.open_tab.assert_not_called();c.evaluate.assert_not_called()


def test_spoton_direct_capture_stops_before_backend_or_navigation(tmp_path,monkeypatch):
    c=Mock();c.proxy=None
    monkeypatch.setattr(spoton,'CamoufoxRestClient',lambda *a,**kw:c)
    args=spoton.parser().parse_args(['https://order.spoton.com/BL-CFED-9C78-6BFB/pickup',str(tmp_path/'menu.json')])
    with pytest.raises(spoton.SpotOnBrowserError,match='proxy_configuration_required'):
        spoton.scrape(args)
    c.health.assert_not_called();c.open_tab.assert_not_called();c.evaluate.assert_not_called()


LEGACY=[ROOT/'external-data/scripts/legacy/scrape_appfront_menu_camofox.py',
        ROOT/'external-data/scripts/legacy/scrape_cashapp_menu.py',
        ROOT/'external-data/scripts/scrape_rezku_menu.py']
LEGACY.append(ROOT/'external-data/scripts/legacy/scrape_square_menu.py')
LEGACY.append(ROOT/'.agents/skills/doordash-menu-scraper/scripts/scrape_doordash_menu.py')
@pytest.mark.parametrize('path',LEGACY,ids=lambda p:p.stem)
def test_unverified_legacy_full_captures_stop_before_argument_access_or_browser(path):
    spec=importlib.util.spec_from_file_location('legacy_policy_'+path.stem,path);module=importlib.util.module_from_spec(spec);spec.loader.exec_module(module)
    with pytest.raises(RuntimeError,match='no verified proxy-capable adapter'):
        module.scrape(argparse.Namespace())


def test_new_full_menu_entrypoints_cannot_omit_the_common_policy():
    paths=list((ROOT/'external-data/scripts').glob('scrape_*_menu.py'))+LEGACY[-1:]
    for path in paths:
        # Cash App's public CLI delegates to the real capture worker. Check
        # that guarded implementation, plus its live callable binding below.
        implementation=path.with_name('cashapp_worker.py') if path.name=='scrape_cashapp_menu.py' else path
        tree=ast.parse(implementation.read_text())
        imports=[n for n in tree.body if isinstance(n,ast.ImportFrom) and n.module=='scrape_network_policy']
        assert imports,'Full menu scraper has no shared network-policy guard: '+str(implementation)


def test_cashapp_public_cli_delegates_to_guarded_worker_and_rejects_direct_before_navigation(tmp_path):
    import scrape_cashapp_menu as public
    import cashapp_worker as worker
    assert public.main is worker.main
    client=Mock();client.proxy=None
    args=worker.parser().parse_args([
        'https://cash.app/$banginburgermore',str(tmp_path/'menu.json'),
        '--user','policy-test','--proxy-kind','static'])
    with pytest.raises(RuntimeError,match='home/direct'):
        worker.capture(args,client_class=lambda *a,**kw:client)
    client.health.assert_not_called();client.open_tab.assert_not_called();client.evaluate.assert_not_called()


@pytest.mark.parametrize('argv',[[],['--limit','5'],['--new-candidates','1']])
def test_bulk_discovery_cannot_use_quota_or_missing_route_as_home_permission(monkeypatch,argv):
    import sys
    spec=importlib.util.spec_from_file_location('discovery_policy_probe',ROOT/'google_provider_discovery.py')
    module=importlib.util.module_from_spec(spec);sys.modules[spec.name]=module;spec.loader.exec_module(module)
    health=Mock(side_effect=AssertionError('No browser/network inspection allowed'))
    monkeypatch.setattr(module,'health',health)
    monkeypatch.setattr(sys,'argv',['google_provider_discovery.py',*argv])
    with pytest.raises(RuntimeError,match='no verified proxy-capable adapter'):
        module.main()
    health.assert_not_called()
