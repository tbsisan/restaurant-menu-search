"""Offline Clover pre-cart scheduling examples. No network, menus or customer data."""
import json
import shutil
import subprocess
from datetime import date, timedelta
from unittest.mock import Mock, call

import pytest

import clover_pickup_lookahead as clover


MID = "A1234567890B1"
SLUG = "sample-grill"
STORE = "https://sample-grill.cloveronline.com/menu/all"
LEGACY = f"https://www.clover.com/online-ordering/{MID}"
DAY = date(2026, 12, 25)
ZONE = "America/Detroit"
LATE = {"label": "9:30 PM", "at": "2026-12-26T02:30:00.000Z", "enabled": True}


def sample(**changes):
    # Date objects retain the local time of page load. At 8pm they fall on
    # the next UTC date. A late pickup time can do the same.
    tomorrow = {"label": "Tomorrow, Dec 24", "at": "2026-12-25T01:35:43.676Z"}
    target = {"label": "Dec 25", "at": "2026-12-26T01:35:43.676Z"}
    return {
        "url": STORE, "observed_at": "2026-12-24T01:35:43.676Z", "day": DAY.isoformat(),
        "merchant": {"id": MID, "uuid": MID, "slug": SLUG, "domain": SLUG + ".cloveronline.com",
                     "timezone": ZONE, "pickup": True, "online": True, "checkout": True,
                     "advance": True, "max_days": 3},
        "mode": "PICKUP", "timezone": ZONE, "timezone_times": ZONE,
        "calendar": {"from_ms": 1798002000000, "to_ms": 1798261199999, "disabled": ["2026-12-23"]},
        "dates": [tomorrow, target], "selected": target, "displayed": "Dec 25",
        "ready": True, "times": [LATE], **changes,
    }


@pytest.mark.parametrize("url, expected", [
    (LEGACY + "?slug=false", MID), (STORE, SLUG), ("https://sample-grill.cloveronline.com/", SLUG),
    ("https://clover.com/online-ordering/sample-grill/", SLUG),
])
def test_store_urls(url, expected):
    assert clover.store_id_from_url(url) == expected


@pytest.mark.parametrize("url", [
    "https://sample-grill.cloveronline.com.example.org/", "https://cloveronline.com/",
    "https://clover.com/online-ordering/not-found", "https://clover.com/online-ordering/",
    "https://other@sample-grill.cloveronline.com/", "http://sample-grill.cloveronline.com/",
    STORE + "/cart", LEGACY + "/checkout",
])
def test_reject_non_store_urls(url):
    with pytest.raises(ValueError):
        clover.store_id_from_url(url)


@pytest.mark.parametrize("store", [MID, SLUG])
def test_local_date_and_only_rendered_enabled_times(store):
    early = {"label": "10:15 AM", "at": "2026-12-25T15:15:00Z", "enabled": True}
    evidence = sample(times=[LATE, early, LATE, {
        "label": "12:00 PM", "at": "2026-12-25T17:00:00Z", "enabled": False}])
    assert clover.interpret(evidence, store, DAY) == {
        "signal": "offered", "starts": ["10:15", "21:30"], "reason": "pickup_time_options"}


@pytest.mark.parametrize("change", [
    {"mode": "DELIVERY"}, {"mode": "CURBSIDE"}, {"url": LEGACY},
    {"url": STORE.replace(SLUG, "other")}, {"timezone": "UTC"}, {"timezone_times": "UTC"},
    {"observed_at": "2026-12-26T19:00:00Z"}, {"day": "2027-12-25"}, {"displayed": "Dec 26"},
    {"selected": {"label": "Dec 25", "at": "2026-12-25T01:35:43Z"}},
    {"dates": []}, {"ready": False}, {"calendar": {}}, {"capture_error": "TimeoutError"},
    {"times": []}, {"times": [{**LATE, "enabled": False}]}, {"times": [{**LATE, "label": "9:15 PM"}]},
    {"times": [{**LATE, "at": "2026-12-25T02:30:00Z"}]}, {"times": [{**LATE, "at": "bad"}]},
    {"times": [{**LATE, "at": "2026-12-25T21:30:00"}]},
])
def test_stale_or_incomplete_picker_is_unknown(change):
    result = clover.interpret(sample(**change), MID, DAY)
    assert result["signal"] == "unknown" and result["starts"] == []


@pytest.mark.parametrize("observed, label, expected", [
    ("2026-12-25T12:15:00Z", "Today", "offered"),
    ("2026-12-25T01:30:00Z", "Tomorrow, Dec 25", "offered"),
    ("2026-12-24T12:15:00Z", "Tomorrow, Dec 26", "unknown"),
])
def test_picker_label_agrees_with_local_observation_date(observed, label, expected):
    evidence = sample(observed_at=observed, displayed=label)
    evidence["selected"]["label"] = label
    assert clover.interpret(evidence, MID, DAY)["signal"] == expected


@pytest.mark.parametrize("change", [
    {"domain": "other.cloveronline.com"}, {"id": "B1234567890B1"}, {"uuid": "B1234567890B1"},
    {"timezone": "America/Los_Angeles"}, {"pickup": False}, {"advance": False},
    {"checkout": False}, {"online": False}, {"max_days": 1}, {"max_days": 0},
])
def test_wrong_branch_or_unsupported_schedule(change):
    evidence = sample()
    evidence["merchant"].update(change)
    assert clover.interpret(evidence, SLUG, DAY)["signal"] == "unknown"


def test_disable_dates_is_date_specific_and_bounded():
    evidence = sample()
    evidence["calendar"]["disabled"].append(DAY.isoformat())
    assert clover.interpret(evidence, MID, DAY)["signal"] == "unknown"  # Conflicting calendar
    evidence["dates"].pop()
    evidence["selected"] = evidence["dates"][0]
    assert clover.interpret(evidence, MID, DAY) == {
        "signal": "disabled", "starts": [], "reason": "pickup_date_disabled"}
    evidence["calendar"]["to_ms"] = 1798174799999
    assert clover.interpret(evidence, MID, DAY)["reason"] == "outside_horizon"


def test_capture_only_clicks_date_and_time_controls():
    pytest.importorskip("playwright.sync_api")
    page = Mock()
    before = sample(times=[])
    before["selected"] = before["dates"][0]
    before["displayed"] = before["selected"]["label"]
    page.evaluate.side_effect = [before, sample(times=[]), sample()]
    controls = page.locator.return_value.get_by_role
    evidence = clover.capture(page, LEGACY + "?ref=ad", MID, DAY)
    assert clover.interpret(evidence, MID, DAY)["starts"] == ["21:30"]
    page.goto.assert_called_once_with(LEGACY + "?slug=false", wait_until="domcontentloaded",
                                      timeout=180000)
    assert controls.call_args_list == [
        call("button", name="Date", exact=True), call("option", name="Dec 25", exact=True),
        call("button", name="Time", exact=True), call("option")]
    assert controls.return_value.click.call_count == 3


def test_capture_stops_on_challenge_or_delivery_mode():
    pytest.importorskip("playwright.sync_api")
    page = Mock()
    page.goto.return_value = Mock(ok=False, status=403)
    assert clover.capture(page, STORE, SLUG, DAY)["http_status"] == 403
    page.evaluate.assert_not_called()
    page.goto.return_value = Mock(ok=True)
    page.evaluate.return_value = sample(mode="DELIVERY")
    evidence = clover.capture(page, STORE, SLUG, DAY)
    assert clover.interpret(evidence, SLUG, DAY)["signal"] == "unknown"
    page.locator.return_value.get_by_role.assert_not_called()


def merchant_only(**changes):
    evidence = sample()
    evidence["merchant"].update(changes)
    return {k: evidence[k] for k in ("url", "observed_at", "merchant")}


@pytest.mark.parametrize("changes, reason", [
    ({"pickup": False}, "scheduled_pickup_unverified"),
    ({"advance": False, "max_days": None}, "scheduled_pickup_unverified"),
    ({"max_days": 1}, "outside_horizon"),
])
def test_no_header_needed_to_record_merchant_limitations(changes, reason):
    pytest.importorskip("playwright.sync_api")
    page = Mock()
    page.evaluate.return_value = merchant_only(**changes)
    evidence = clover.capture(page, STORE, SLUG, DAY)
    assert clover.interpret(evidence, SLUG, DAY) == {"signal": "unknown", "reason": reason, "starts": []}
    page.evaluate.assert_called_once_with(clover._STATE)
    page.locator.return_value.get_by_role.assert_not_called()


def test_banner_blocks_even_a_populated_picker():
    pytest.importorskip("playwright.sync_api")
    page = Mock()
    page.evaluate.return_value = sample(ordering_banner="Not accepting orders")
    evidence = clover.capture(page, STORE, SLUG, DAY)
    assert evidence["ordering_banner"] == "Not accepting orders"
    assert clover.interpret(evidence, SLUG, DAY) == {
        "signal": "unknown", "reason": "ordering_unavailable", "starts": []}
    page.locator.return_value.get_by_role.assert_not_called()


def test_mounted_clock_does_not_end_wait_before_delayed_calendar(monkeypatch):
    pytest.importorskip("playwright.sync_api")
    page = Mock()
    now = [0]
    monkeypatch.setattr(clover.time, "monotonic", lambda: now[0])
    monkeypatch.setattr(clover.time, "sleep", lambda delay: now.__setitem__(0, now[0] + delay))
    page.evaluate.side_effect = lambda _: merchant_only() if now[0] < 125 else sample()
    evidence = clover.capture(page, STORE, SLUG, DAY)
    assert clover.interpret(evidence, SLUG, DAY)["signal"] == "offered"
    assert evidence["load_s"] == 125
    assert page.goto.call_count == 1


@pytest.mark.parametrize("known", [True, False])
def test_navigation_and_readiness_share_deadline_with_last_snapshot(monkeypatch, known):
    pytest.importorskip("playwright.sync_api")
    page = Mock()
    now = [0]
    monkeypatch.setattr(clover.time, "monotonic", lambda: now[0])
    monkeypatch.setattr(clover.time, "sleep", lambda delay: now.__setitem__(0, now[0] + delay))

    def slow_navigation(*args, **kwargs):
        now[0] += 157
        return Mock(ok=True, status=200)

    page.goto.side_effect = slow_navigation
    page.evaluate.return_value = dict(merchant_only() if known else {}, controls={"dialog": False})
    evidence = clover.capture(page, STORE, SLUG, DAY)
    assert now[0] == 180 and evidence["navigation_s"] == 157 and evidence["load_s"] == 180
    assert evidence["stage"] == "availability" and evidence["picker_timeout"]
    assert evidence["controls"] == {"dialog": False}
    if known:
        assert evidence["merchant"]["id"] == MID and "capture_error" not in evidence
        assert clover.interpret(evidence, MID, DAY)["reason"] == "no_advance_picker"
    else:
        assert evidence["capture_error"] == "TimeoutError"
        assert clover.interpret(evidence, MID, DAY)["signal"] == "unknown"


def test_action_timeout_retains_snapshot_and_stage():
    api = pytest.importorskip("playwright.sync_api")
    page = Mock()
    page.evaluate.return_value = sample(times=[])
    page.locator.return_value.get_by_role.return_value.hover.side_effect = api.TimeoutError("slow")
    evidence = clover.capture(page, STORE, SLUG, DAY)
    assert evidence["stage"] == "time_options" and evidence["merchant"]["id"] == MID
    assert clover.interpret(evidence, MID, DAY)["reason"] == "capture_failed"
    page.locator.return_value.get_by_role.return_value.click.assert_not_called()


def test_provider_eastern_zone_requires_consistent_names_and_same_offsets():
    ny = "America/New_York"
    evidence = sample(timezone=ny, timezone_times=ny)
    evidence["merchant"]["timezone"] = ny
    assert clover.interpret(evidence, SLUG, DAY)["starts"] == ["21:30"]
    for key in ("timezone", "timezone_times"):
        mixed = {**evidence, key: ZONE}
        assert clover.interpret(mixed, SLUG, DAY)["reason"] == "timezone_mismatch"
    evidence["merchant"]["pickup"] = False
    assert clover.interpret(evidence, SLUG, DAY)["reason"] == "scheduled_pickup_unverified"
    # The cities agreed at both winter endpoints, but not during summer 1970.
    assert not clover._same_offsets(date(1970, 1, 1), date(1970, 12, 31))
    assert clover._same_offsets(date(2026, 3, 7), date(2026, 3, 9))


def _open_page():
    return {**merchant_only(), "observed_at": "2026-12-24T13:37:40Z",
            "business_hours": "Open today 7:00 AM - 8:30 PM EST",
            "controls": {"document": "complete", "hours": True, "dialog": False}}


@pytest.mark.parametrize("opening, delay", [
    ("Open today 7:00 AM - 8:30 PM EST", 3),    # picker appears during grace
    ("Open today 11:00 AM - 8:30 PM EST", 80),  # before opening, keep waiting
    ("Open today 7:00 AM - 8:30 PM EDT", 80),   # stale or mismatched zone
    ("Open today 7:00 AM - 8:30 PM EST", None),
])
def test_open_storefront_distinguishes_idle_clock_from_late_picker(monkeypatch, opening, delay):
    pytest.importorskip("playwright.sync_api")
    page = Mock()
    now = [0]
    monkeypatch.setattr(clover.time, "monotonic", lambda: now[0])
    monkeypatch.setattr(clover.time, "sleep", lambda s: now.__setitem__(0, now[0] + s))
    clock = {**_open_page(), "business_hours": opening}
    page.evaluate.side_effect = lambda _: sample() if delay and now[0] >= delay else clock
    evidence = clover.capture(page, STORE, SLUG, DAY)
    if delay:
        assert evidence["load_s"] == delay
        assert clover.interpret(evidence, SLUG, DAY)["signal"] == "offered"
    else:
        assert evidence["load_s"] == clover.OPEN_GRACE_S
        assert "picker_timeout" not in evidence and evidence["business_hours"] == opening
        assert clover.interpret(evidence, SLUG, DAY) == {
            "signal": "unknown", "starts": [], "reason": "open_no_pre_cart_picker"}
    page.locator.assert_not_called()


TODAY = {"label": "Today", "enabled": True}
TOMORROW = {"label": "Tomorrow, Dec 25", "enabled": True}
NOON = {"label": "12:00 PM", "enabled": True}


def older(displayed="Today", choices=(), **changes):
    merchant = {**merchant_only()["merchant"], "street": "123 Main St"}
    del merchant["domain"]
    return {
        "url": LEGACY.replace(MID, SLUG), "merchant": merchant, "day": DAY.isoformat(),
        "observed_at": "2026-12-24T13:38:00Z", "displayed": displayed, "ready": True,
        "controls": {"document": "complete", "date": True, "time": True, "dialog": True},
        "legacy": {"dialog": True, "delivery": False, "dine_in": False, "other_service": False,
                   "date_enabled": True, "time_enabled": True, "street_matches": True,
                   "choices": list(choices), **changes},
    }


@pytest.mark.parametrize("changes", [
    {"dine_in": True}, {"delivery": True}, {"delivery": None}, {"other_service": True},
    {"delivery_chosen": True}, {"accepting_orders": False}, {"accepting_orders": None},
    {"street_matches": False}, {"dialog": False}, {"date_enabled": False}, {"time_enabled": False},
    {"date_options": []}, {"date_options": [TOMORROW, TOMORROW]},
    {"date_options": [{**TOMORROW, "enabled": False}]}, {"choices": [{**NOON, "enabled": False}]},
    {"choices": [{"label": "24:00 PM", "enabled": True}]},
])
def test_unverified_legacy_modal_never_counts_as_closed_or_offered(changes):
    options = {"choices": [NOON], "date_options": [TODAY, TOMORROW], **changes}
    evidence = older(TOMORROW["label"], **options)
    assert clover.interpret(evidence, SLUG, DAY)["signal"] == "unknown"


@pytest.mark.parametrize("label,expected", [
    ("Tomorrow, Dec 25", "offered"), ("Friday, December 25, 2026", "offered"),
    ("Dec 25", "offered"), ("Today", "unknown"), ("Tomorrow, Dec 26", "unknown"),
    ("Thursday, Dec 25", "unknown"), ("Dec 25, 2027", "unknown"),
])
def test_legacy_options_require_unambiguous_date_in_detroit(label, expected):
    evidence = older(label, [NOON], date_options=[{"label": label, "enabled": True}])
    assert clover.interpret(evidence, MID, DAY)["signal"] == expected
    assert clover.interpret({**evidence, "ready": False}, SLUG, DAY)["signal"] == "unknown"
    assert clover.interpret({**evidence, "url": STORE}, SLUG, DAY)["signal"] == "unknown"


def test_legacy_banner_and_verified_unsupported_service_need_no_picker():
    pytest.importorskip("playwright.sync_api")
    page = Mock()
    current = older(dialog=False)
    current["controls"] = {"document": "complete", "dialog": False}
    current["merchant"]["pickup"] = False
    for banner, reason in [(None, "scheduled_pickup_unverified"),
                           ("Not accepting online orders right now", "ordering_unavailable")]:
        page.evaluate.return_value = {**current, "ordering_banner": banner}
        evidence = clover.capture(page, current["url"], SLUG, DAY)
        assert clover.interpret(evidence, SLUG, DAY)["reason"] == reason
    assert page.evaluate.call_count == 2
    page.locator.assert_not_called()
    assert not clover._settled({**current, "merchant": None}, SLUG, DAY)
    assert not clover._settled({**current, "controls": {"document": "loading"}}, SLUG, DAY)


@pytest.mark.parametrize("archived", [True, False])
@pytest.mark.parametrize("accepting", [False, True])
def test_legacy_same_day_only_without_picker_separates_current_acceptance(archived, accepting):
    pytest.importorskip("playwright.sync_api")
    # The same one-day limit appeared with either value of isAcceptingOrders.
    # The older reader stored it under merchant.checkout on this storefront.
    page = Mock()
    state = older(displayed=None, dialog=False, date_enabled=False, time_enabled=False)
    state["controls"] = {"document": "complete", "dialog": False, "date": False, "time": False}
    state["merchant"]["max_days"] = 1
    if archived:
        state["merchant"]["checkout"] = accepting
    else:
        del state["merchant"]["checkout"]
        state["legacy"]["accepting_orders"] = accepting
    page.evaluate.return_value = state
    evidence = clover.capture(page, LEGACY, MID, DAY)
    assert clover.interpret(evidence, MID, DAY) == {
        "signal": "unknown", "starts": [], "reason": "outside_horizon"}
    assert "picker_timeout" not in evidence
    page.evaluate.assert_called_once_with(clover._STATE)
    page.locator.assert_not_called()
    today = DAY - timedelta(days=1)
    same_day = {**evidence, "day": today.isoformat()}
    assert clover.interpret(same_day, MID, today)["reason"] == (
        "no_advance_picker" if accepting else "ordering_unavailable")
    assert not clover._settled({**state, "controls": {"document": "loading", "dialog": False}}, MID, DAY)
    assert not clover._settled({**state, "merchant": {**state["merchant"], "max_days": None}}, MID, DAY)
    for change, reason in [({"mode": "DELIVERY"}, "pickup_mode_unverified"),
                           ({"url": STORE}, "merchant_mismatch"),
                           ({"day": today.isoformat()}, "date_mismatch")]:
        assert clover.interpret({**state, **change}, MID, DAY)["reason"] == reason


def test_legacy_one_day_horizon_preserves_today_and_can_read_its_times():
    pytest.importorskip("playwright.sync_api")
    page = Mock()
    states = [older(), older(), older(choices=[TODAY]), older(),   # Christmas
              older(), older(choices=[TODAY]), older(), older(choices=[NOON])]  # Today
    for state in states:
        state["merchant"]["max_days"] = 1
    page.evaluate.side_effect = states
    target = clover.capture(page, states[0]["url"], SLUG, DAY)
    assert clover.interpret(target, SLUG, DAY)["reason"] == "outside_horizon"
    assert target["legacy"]["date_options"] == [TODAY]
    today = DAY - timedelta(days=1)
    other = clover.capture_legacy_day(page, target, SLUG, today)
    assert clover.interpret(other, SLUG, today)["starts"] == ["12:00"]
    assert not target["legacy"]["choices"]
    page.goto.assert_called_once()


def test_legacy_capture_closes_previous_time_list_and_only_clicks_picker_buttons():
    pytest.importorskip("playwright.sync_api")
    page = Mock()
    name = TOMORROW["label"]
    page.evaluate.side_effect = [older(), older(), older(choices=[TODAY, TOMORROW]),
                                 older(name), older(name, [NOON]),
                                 older(name, [NOON]), older(name), older(name, [TODAY, TOMORROW]),
                                 older(), older(choices=[{"label": "12:30 AM", "enabled": True}])]
    target = clover.capture(page, older()["url"], SLUG, DAY)
    assert clover.interpret(target, SLUG, DAY)["starts"] == ["12:00"]
    today = DAY - timedelta(days=1)
    other = clover.capture_legacy_day(page, target, SLUG, today)
    assert clover.interpret(other, SLUG, today)["starts"] == ["00:30"]
    date_button = call("button[type=button][data-testid=date]")
    time_button = call("button[type=button][data-testid=time]")
    assert page.locator.return_value.locator.call_args_list == [
        date_button, call('button[type=button][value="Tomorrow, Dec 25"]'), time_button,
        time_button, date_button, call('button[type=button][value="Today"]'), time_button]
    assert page.locator.call_args_list == [call(clover._OLD_DIALOG)] * 2


@pytest.mark.parametrize("failure", ["merchant_changed", "observation_day_changed"])
def test_legacy_modal_stops_on_merchant_change_or_midnight(failure):
    pytest.importorskip("playwright.sync_api")
    page = Mock()
    changed = older(choices=[TODAY, TOMORROW])
    if failure == "merchant_changed":
        changed["merchant"]["uuid"] = "B1234567890B1"
    else:
        changed["observed_at"] = "2026-12-25T05:00:01Z"
    page.evaluate.side_effect = [older(), older(), changed]
    evidence = clover.capture(page, older()["url"], SLUG, DAY)
    assert evidence["stage"] == "legacy_date_options"
    assert evidence["capture_error"] == failure
    assert clover.interpret(evidence, SLUG, DAY)["reason"] == "capture_failed"
    assert page.locator.return_value.locator.call_count == 1


@pytest.mark.skipif(not shutil.which("node"), reason="Requires Node for the offline JS projection")
def test_legacy_state_reads_only_visible_options_and_distinguishes_standalone_banner():
    js = "const snapshot = " + clover._STATE + ";\n" + r"""
    const location = new URL('https://www.clover.com/online-ordering/sample-grill');
    const merchant = {merchantUuid:'A1234567890B1', slug:'sample-grill', timezone:'America/Detroit',
      address:{address1:'123 MAIN ST'}, services:[{type:'PICKUP',enabled:true}],
      onlineServices:{ONLINE_ORDERING:{enabled:true}}, scheduledOrdering:{enabled:true,maxDays:2}};
    const fiber = {memoizedProps:{merchantUuid:merchant.merchantUuid},return:{memoizedProps:{
      value:{merchant,isAcceptingOrders:true,isDineIn:false,isDelivery:false,isDeliveryChosen:false}}}};
    const button = (id,innerText,value='',disabled=false) => ({
      __reactInternalInstance$fixture:fiber, innerText, value, getClientRects:()=>[1],
      getAttribute:k=>k==='data-testid'?id:null, closest:()=>disabled?{}:null
    });
    const header = button('heading','Sample Grill');
    header.parentElement = {innerText:'Sample Grill 123 Main St'};
    const panel = button('panel','Schedule for later. Date Today Time 12:00 PM');
    panel.closest = () => ({querySelector:()=>button('submit','Schedule an order')});
    const hidden = button('hidden','1:00 PM','1:00 PM');
    hidden.getClientRects = () => [];
    panel.querySelectorAll = () => [button('date','Date\nToday'),button('time','Time\n12:00 PM'),
      button('12:00 pm','12:00 PM','12:00 PM'), button('1:00 pm','1:00 PM','2:00 PM'),
      button('3:00 pm','3:00 PM','3:00 PM',true),hidden];
    const nodes = {'h1':[header],'[role="dialog"] [data-testid="scheduling-modal"]':[panel],
      '[data-testid="closed-business-banner"]':[button('banner','Unavailable right now')]};
    const window = {document:{readyState:'complete',querySelectorAll:s=>nodes[s]||[]},
                    getComputedStyle:()=>({visibility:'visible'})};
    const withPicker = snapshot();
    delete nodes['[role="dialog"] [data-testid="scheduling-modal"]'];
    console.log(JSON.stringify([withPicker,snapshot()]));
    """
    picker, banner = json.loads(subprocess.check_output(["node", "-e", js], text=True))
    assert picker["legacy"]["accepting_orders"] is True and "checkout" not in picker["merchant"]
    assert picker["legacy"]["delivery_chosen"] is False
    assert picker["legacy"]["choices"] == [NOON, {"label": "3:00 PM", "enabled": False}]
    assert picker["legacy"]["notice"] == banner["ordering_banner"] == "Unavailable right now"
    assert clover.interpret(banner, SLUG, DAY)["reason"] == "ordering_unavailable"
    picker.update(observed_at="2026-12-25T13:00:00Z", day=DAY.isoformat())
    picker["legacy"]["date_options"] = [TODAY]
    assert clover.interpret(picker, SLUG, DAY)["starts"] == ["12:00"]
