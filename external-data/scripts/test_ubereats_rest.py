"""Uber Eats native interactions, using offline browser fakes."""
from unittest.mock import Mock

import pytest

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
