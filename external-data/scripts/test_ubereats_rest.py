"""Uber Eats native interactions, using offline browser fakes."""
import json
from pathlib import Path
import subprocess
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
import requests

import menu_challenge_watch as access
import scrape_ubereats_menu as uber
import ubereats_capture as capture
from menu_browser_interactions import InteractionError


def page_state(js, scroll=None):
    if js==uber.MODAL_STATE_JS:return None
    if js==uber.COOKIE_NOTICE_STATE_JS:return {'present':False}
    if js==uber.EXTRACT_RATINGS_JS:return [{'item_id':'1','name':'Item','section_name':'Main'}]
    return scroll


@pytest.fixture(autouse=True)
def no_waits(monkeypatch):
    monkeypatch.setattr(uber.time, 'sleep', lambda _: None)


def test_scroll_does_not_stop_on_unchanged_counts_mid_menu(monkeypatch):
    states = [dict(y=y, height=100, total=400, count=12) for y in (0, 70, 140, 210, 280, 300, 300, 300)]
    c = Mock()
    c.evaluate.side_effect = lambda tab, js: states.pop(0) if js==uber.SCROLL_STATE_JS else page_state(js)
    result = uber.scroll_until_stable(c, 'tab')
    assert result['stop_reason'] == 'stable_bottom'
    assert c.scroll.call_count == 7
    assert all(call.args == ('tab', 70) for call in c.scroll.call_args_list)


def test_wheel_consumed_by_overlay_or_carousel_is_not_success(monkeypatch):
    c = Mock()
    c.evaluate.side_effect = lambda tab, js: page_state(js,dict(y=0,height=100,total=400,count=12))
    with pytest.raises(RuntimeError, match='consuming input'):
        uber.scroll_until_stable(c, 'tab')


def test_absent_optional_close_button_does_not_attempt_click():
    c = Mock(); c.evaluate.side_effect = lambda tab,js: page_state(js)
    uber.close_known_modals(c, 'tab')
    c.click.assert_not_called()


def test_close_button_is_clicked_natively_and_rechecked():
    modal={'kind':'Uber Eats Close dialog','selector':'#close'}
    c = Mock(); states = iter([modal, modal, None])
    c.evaluate.side_effect = lambda tab, js: next(states) if js == uber.MODAL_STATE_JS else {'present': False}
    uber.close_known_modals(c, 'tab')
    c.click.assert_called_once_with('tab', '#close')


def test_cookie_notice_is_clicked_once_and_disappearance_verified():
    c = Mock()
    c.evaluate.side_effect = [{'present': True, 'actionable': True}, {'present': True,'actionable':True}, {'present': False}]
    assert uber.dismiss_cookie_notice(c, 'tab')
    c.click.assert_called_once_with('tab', uber.COOKIE_ACK_SELECTOR)


def test_absent_cookie_notice_is_not_clicked():
    c = Mock(); c.evaluate.return_value = {'present':False}
    assert not uber.dismiss_cookie_notice(c, 'tab')
    c.click.assert_not_called()


def test_occluded_cookie_notice_stops_without_clicking_behind_it():
    c = Mock();c.evaluate.return_value={'present':True,'actionable':False}
    with pytest.raises(InteractionError,match='obscured'):
        uber.dismiss_cookie_notice(c,'tab')
    c.click.assert_not_called()


def test_cookie_notice_that_stays_open_fails_without_repeated_clicking():
    c = Mock(); c.evaluate.return_value = {'present': True, 'actionable': True}
    with pytest.raises(RuntimeError, match='cookie acknowledgement did not close'):
        uber.dismiss_cookie_notice(c, 'tab')
    c.click.assert_called_once_with('tab', uber.COOKIE_ACK_SELECTOR)


def test_late_cookie_notice_is_checked_again_on_a_later_pass():
    c = Mock()
    cookie_states = iter([{'present': False}, {'present': True, 'actionable': True}, {'present': False}])
    c.evaluate.side_effect = lambda tab, js: next(cookie_states) if js == uber.COOKIE_NOTICE_STATE_JS else None
    uber.close_known_modals(c, 'tab')
    c.click.assert_not_called()
    uber.close_known_modals(c, 'tab')
    c.click.assert_called_once_with('tab', uber.COOKIE_ACK_SELECTOR)


def test_recognized_modal_is_closed_before_the_cookie_notice_under_it():
    client=Mock();clicked=[]
    client.click.side_effect=lambda tab,selector:clicked.append(selector)
    def evaluate(tab,js):
        if js==uber.MODAL_STATE_JS:
            return {'kind':'Uber Eats Close dialog','selector':'#close'} if not clicked else None
        return {'present':False} if len(clicked)==2 else {'present':True,'actionable':bool(clicked)}
    client.evaluate.side_effect=evaluate
    uber.close_known_modals(client,'tab')
    assert clicked==['#close',uber.COOKIE_ACK_SELECTOR]


def test_fixed_cookie_panel_is_dismissed_with_or_without_a_covered_control():
    # Dynasty and VARA had no visible switch. Basha had a clear Pickup switch
    # to the left of the panel. Model both layouts, then move the switch under it.
    script = """
        const innerWidth=1536,innerHeight=730;
        const getComputedStyle=()=>({position:'fixed'});
        const panel={
          querySelector:s=>s.includes('cookie-preferences-sloo-opt-out'),
          closest:()=>null, contains:e=>e===button
        };
        const button={
          getClientRects:()=>[{}], getBoundingClientRect:()=>({x:1443,y:662,width:61,height:36}),
          closest:s=>s==='#privacy-cookie-banners-root'?panel:null
        };
        const control={
          getAttribute:()=>null, closest:()=>null,
          getBoundingClientRect:()=>({left:425,top:365,width:50,height:20})
        };
        let controls=[],top=control;
        const document={
          querySelector:()=>button,querySelectorAll:()=>controls,
          elementFromPoint:x=>x>1440?button:top
        };
        const probe=()=>""" + uber.COOKIE_NOTICE_STATE_JS + """;
        const missing=probe();
        controls=[control];
        const clear=probe();
        top=button;
        const blocked=probe();
        top=null;
        console.log(JSON.stringify([missing,clear,blocked,probe()]));
    """
    missing, clear, blocked, unknown = json.loads(subprocess.check_output(['node', '-e', script], text=True))
    assert missing['passive'] and clear['passive'] and not blocked.get('passive')
    for state in [missing,clear,blocked]:
        client=Mock()
        assert state['present'] and state['actionable']
        client.evaluate.side_effect=[None,state,None,{'present':False}]
        uber.close_known_modals(client,'tab')
        client.click.assert_called_once_with('tab',uber.COOKIE_OPT_OUT_SELECTOR)
    client=Mock()
    client.evaluate.side_effect=[None,unknown]
    with pytest.raises(InteractionError,match='obscured'):
        uber.close_known_modals(client,'tab')
    client.click.assert_not_called()


def test_supervised_cookie_notice_logs_changes_without_replacing_access_signal(tmp_path):
    target = SimpleNamespace(name="Brickhouse", key="ubereats:example",
                             provider=SimpleNamespace(name="ubereats"))
    ctx = access.visit_context(tmp_path/"state.json", target, "pickup", "a", "one", headed=True)
    client = Mock(watch=access.Watch(ctx))
    access.signal(ctx, "headed_page_clear")
    absent = {"present": False}
    passive = {"present": True, "actionable": True, "passive": True, "opt_out": True, "text": "private"}
    blocking = {"present": True, "actionable": True, "opt_out": True}
    client.evaluate.side_effect = [None, absent, None, passive, None, passive,
                                   None, blocking, None, absent]
    uber.close_known_modals(client, "tab")
    client.click.assert_not_called()
    uber.close_known_modals(client, "tab")
    client.click.assert_called_once_with("tab", uber.COOKIE_OPT_OUT_SELECTOR)
    log = (Path(ctx["directory"])/"challenges.jsonl").read_text()
    events = [json.loads(line) for line in log.splitlines()]
    assert [e["state"] for e in events if e["event"] == "cookie_notice"] == [
        "passive", "blocking", "absent"]
    assert "private" not in log
    assert access.latest(ctx)["event"] == "headed_page_clear"


def test_moved_cookie_notice_still_requires_disappearance_after_click():
    client=Mock()
    def evaluate(tab,js):
        if js==uber.MODAL_STATE_JS:return None
        return {'present':True,'actionable':True,'passive':client.click.called}
    client.evaluate.side_effect=evaluate
    with pytest.raises(InteractionError,match='cookie acknowledgement did not close'):
        uber.close_known_modals(client,'tab')
    client.click.assert_called_once_with('tab',uber.COOKIE_ACK_SELECTOR)


def test_modal_interrupting_cookie_verification_cannot_cause_a_second_acknowledgement():
    client=Mock()
    cookie={'present':True,'actionable':True}
    modal={'kind':'Uber Eats Close dialog','selector':'#close'}
    client.evaluate.side_effect=[None,cookie,modal,None,cookie]
    with pytest.raises(InteractionError,match='reappeared'):
        uber.close_known_modals(client,'tab')
    assert [c.args[1] for c in client.click.call_args_list]==[uber.COOKIE_ACK_SELECTOR,'#close']


@pytest.mark.parametrize('status', [409,502])
def test_cookie_click_transport_failure_propagates_without_replay(status):
    client=Mock()
    client.evaluate.side_effect=[None,{'present':True,'actionable':True}]
    response=requests.Response()
    response.status_code=status
    client.click.side_effect=requests.HTTPError(response=response)
    with pytest.raises(requests.HTTPError) as exc:
        uber.close_known_modals(client,'tab')
    assert exc.value.response.status_code==status
    client.click.assert_called_once_with('tab',uber.COOKIE_ACK_SELECTOR)


def test_stuck_recognized_modal_is_clicked_once_then_fails():
    client=Mock();client.evaluate.return_value={'kind':'Uber Eats Close dialog','selector':'#close'}
    with pytest.raises(InteractionError,match='did not close'):
        uber.close_known_modals(client,'tab')
    client.click.assert_called_once_with('tab','#close')


def test_preexisting_item_dialog_is_never_closed():
    client=Mock();client.evaluate.return_value={'item_dialog':True}
    with pytest.raises(InteractionError,match='unowned dialog'):
        uber.close_known_modals(client,'tab')
    client.click.assert_not_called();client.press.assert_not_called()


@pytest.mark.parametrize('state',[None,{},'null',{'present':True}])
def test_unknown_cookie_state_does_not_look_like_dismissal(state):
    client=Mock();client.evaluate.return_value=state
    with pytest.raises(InteractionError,match='Cannot inspect'):
        uber.dismiss_cookie_notice(client,'tab')
    client.click.assert_not_called()


def test_mode_control_scrolls_natively_then_clicks_once_and_verifies():
    client=Mock();selected=['DELIVERY']
    def evaluate(tab,js):
        if js==capture.MODE_STATE_JS:return {'selected':selected,'offered':['DELIVERY','PICKUP']}
        assert 'getBoundingClientRect' in js and 'modality-option-PICKUP' in js
        return {'found':True,'visible':client.scroll.call_count>=2,'direction':'down','amount':400}
    client.evaluate.side_effect=evaluate
    client.click.side_effect=lambda *args:selected.__setitem__(0,'PICKUP')
    result=capture.select_mode(client,'tab','pickup',Mock())
    assert result['selected']==['PICKUP']
    assert client.scroll.call_count==2
    assert all(call.args==('tab',400) and call.kwargs=={'direction':'down'} for call in client.scroll.call_args_list)
    client.click.assert_called_once_with('tab','[data-testid="modality-option-PICKUP"]')


def test_missing_mode_control_fails_without_attempting_a_click():
    client=Mock()
    client.evaluate.side_effect=lambda tab,js: ({'selected':['DELIVERY'],'offered':['DELIVERY','PICKUP']}
                                               if js==capture.MODE_STATE_JS else {'found':False})
    with pytest.raises(InteractionError,match='not mounted'):
        capture.select_mode(client,'tab','pickup',Mock())
    client.click.assert_not_called()


@pytest.mark.parametrize("after", ["passive", "absent", "blocking", "different_modal", "obscured", "evaluate"])
def test_passive_cookie_504_requires_fresh_geometry_and_never_reclicks(after):
    client = Mock()
    passive = {"present": True, "actionable": True, "opt_out": True, "passive": True}
    state = passive
    clicks = []

    def click(tab, selector, *, timeout_ms):
        nonlocal state
        clicks.append((tab, selector, timeout_ms))
        state = {"absent": {"present": False}, "blocking": dict(passive, passive=False),
                 "obscured": dict(passive, actionable=False)}.get(after, passive)
        response = requests.Response()
        response.status_code = 504
        operation = "evaluate" if after == "evaluate" else "click"
        response.request = requests.Request("POST", f"http://localhost/tabs/tab/{operation}").prepare()
        raise requests.HTTPError(response=response)

    def evaluate(tab, js):
        if js == uber.MODAL_STATE_JS:
            if clicks and after == "different_modal":
                return {"kind": "Login", "selector": "#other"}
            return None
        assert js == uber.COOKIE_NOTICE_STATE_JS
        return state

    client.click = click
    client.evaluate.side_effect = evaluate
    if after in ("blocking", "different_modal", "obscured", "evaluate"):
        with pytest.raises(requests.HTTPError):
            uber.close_known_modals(client, "tab")
    else:
        uber.close_known_modals(client, "tab")
        uber.close_known_modals(client, "tab")
        if after == "passive":
            state = dict(passive, passive=False)
            with pytest.raises(InteractionError, match="became blocking"):
                uber.close_known_modals(client, "tab")
    assert clicks == [("tab", uber.COOKIE_OPT_OUT_SELECTOR, 12000)]


@pytest.mark.parametrize("cause", ["notice_persisted", "click_timeout", "bad_request", "evaluate_timeout"])
def test_cookie_opt_out_is_not_repeated_after_an_uncertain_click(cause):
    client = Mock()
    passive = {"present": True, "actionable": True, "opt_out": True, "passive": True}
    client.evaluate.side_effect = lambda tab, js: None if js == uber.MODAL_STATE_JS else passive
    if cause == "bad_request":
        client.click.side_effect = ValueError("malformed click receipt")
    elif cause != "notice_persisted":
        path = "evaluate" if cause == "evaluate_timeout" else "click"
        request = requests.Request("POST", f"http://localhost/tabs/tab/{path}").prepare()
        client.click.side_effect = requests.ReadTimeout(request=request)
    if cause in ("evaluate_timeout", "bad_request"):
        with pytest.raises((requests.ReadTimeout, ValueError)):
            uber.close_known_modals(client, "tab")
    else:
        uber.close_known_modals(client, "tab")
        uber.close_known_modals(client, "tab")
        assert client._cookie_recovery == {"reason": cause, "notice": "deferred"}
    client.click.assert_called_once_with("tab", uber.COOKIE_OPT_OUT_SELECTOR)


def test_error_from_timed_click_cannot_trigger_untimed_cookie_retry():
    client = Mock()
    clicks = []
    def click(tab, selector, *, timeout_ms=None):
        clicks.append(timeout_ms)
        raise ValueError("invalid click response")
    client.click = click
    client.evaluate.side_effect = [None, {"present": True, "actionable": True, "opt_out": True, "passive": True}]
    with pytest.raises(ValueError, match="invalid click response"):
        uber.close_known_modals(client, "tab")
    assert clicks == [12000]
