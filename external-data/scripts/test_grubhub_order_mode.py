import pytest
import grubhub_order_mode as modes


class Client:
    def __init__(self,clock,selected='DELIVERY',acknowledged='DELIVERY',delayed=False):
        self.clock=clock;self.selected=selected;self.acknowledged=acknowledged
        self.clicks=[];self.delayed=delayed;self.dismissals=0;self._grubhub_api_templates={'1':'old-context'}
    def dismiss_modal(self,tab):
        if self.delayed and self.clock[0]>=1 and not self.dismissals:
            self.dismissals+=1;return True
        return False
    def evaluate(self,tab,js):
        if js=='performance.now()':return self.clock[0]*1000
        assert js==modes.ORDER_MODE_STATE_JS
        return {'selected':self.selected,'offered':['DELIVERY','PICKUP'],'actionable':['DELIVERY','PICKUP'],
                'blocked':False,'last_request_mode':self.acknowledged}
    def click(self,tab,selector):
        self.clicks.append(selector)
        self.selected='PICKUP' if 'PICKUP' in selector else 'DELIVERY'
        self.acknowledged=self.selected


@pytest.fixture
def clock(monkeypatch):
    value=[0.0]
    monkeypatch.setattr(modes.time,'monotonic',lambda:value[0])
    monkeypatch.setattr(modes.time,'sleep',lambda seconds:value.__setitem__(0,value[0]+seconds))
    return value


def test_select_pickup_waits_for_delayed_scheduler_and_invalidates_context(clock):
    client=Client(clock,delayed=True)
    result=modes.select_order_mode(client,'tab','pickup')
    assert result['ui_verified']
    assert client.clicks==['[data-testid="order-method-radio-option-PICKUP"]']
    assert client.dismissals==1
    assert clock[0]>=2.5
    assert client._grubhub_order_mode=='pickup'
    assert client._grubhub_api_templates=={}


@pytest.mark.parametrize("case", ["stuck", "disabled", "missing_branch", "stale_radio", "stale_header"])
def test_address_switch_must_settle_in_pickup(clock, case):
    client=Client(clock)
    def evaluate(tab, js):
        assert js == modes.ORDER_MODE_STATE_JS
        prompt = not client.clicks or case in ("stuck", "disabled", "missing_branch")
        return dict(restaurant_id=None if case == "missing_branch" else "12",
                    delivery_address_prompt=prompt, address_pickup_actionable=case != "disabled",
                    offered=[], selected="PICKUP" if case != "stale_header" else None,
                    last_request_mode="DELIVERY" if case == "stale_radio" else "PICKUP",
                    request_matches_restaurant=True, order_settings_closed=True,
                    menu_cards=10, restaurant_requests=1)
    client.evaluate=evaluate
    with pytest.raises(modes.ControlFailure) as exc:
        modes.select_order_mode(client, "tab", "pickup", allow_closed_preorder=True, expected_restaurant_id="12")
    assert exc.value.reason == "pickup_switch_unconfirmed"
    assert client.clicks == ([] if case in ("disabled", "missing_branch") else [modes.ADDRESS_PICKUP_SELECTOR])
    assert exc.value.diagnostics["address_switch_attempted"] == bool(client.clicks)


def test_return_to_delivery_clicks_once(clock):
    client=Client(clock,selected='PICKUP',acknowledged='PICKUP')
    modes.select_order_mode(client,'tab','delivery')
    assert client.clicks==['[data-testid="order-method-radio-option-DELIVERY"]']


def test_already_selected_mode_needs_no_click(clock):
    client=Client(clock)
    modes.select_order_mode(client,'tab','delivery')
    assert client.clicks==[]


def test_remembered_pickup_replaces_initial_delivery_before_click(clock):
    class Remembered(Client):
        def evaluate(self, tab, js):
            if self.clock[0] >= .75:
                self.selected='PICKUP'
            return super().evaluate(tab, js)

    client=Remembered(clock, acknowledged='PICKUP')
    assert modes.select_order_mode(client,'tab','pickup')['ui_verified']
    assert not client.clicks


def test_slow_restaurant_load_has_its_own_budget(clock):
    class Slow(Client):
        def evaluate(self,tab,js):
            if clock[0] < 82:
                return {'offered': [], 'selected': None}
            return super().evaluate(tab,js)
    client=Slow(clock,delayed=True)
    assert modes.select_order_mode(client,'tab','pickup')['ui_verified']
    assert clock[0]>=84.5
    assert len(client.clicks)==1


def test_empty_shell_times_out_without_clicking(clock):
    client=Client(clock)
    client.evaluate=lambda *_: {'offered': [], 'selected': None}
    with pytest.raises(RuntimeError,match='readiness timeout'):
        modes.select_order_mode(client,'tab','pickup')
    assert clock[0]==modes.CONTROL_READY_TIMEOUT_S
    assert not client.clicks


class PickupOnlyClient(Client):
    """Grubhub shows the pickup-only header while it still uses delivery."""
    def __init__(self, clock, **overrides):
        super().__init__(clock)
        self.overrides = overrides
        self.already_switched = False

    def evaluate(self, tab, js):
        if js == 'performance.now()':
            return self.clock[0] * 1000
        assert js == modes.ORDER_MODE_STATE_JS
        switched = self.already_switched or bool(self.clicks)
        return dict({'offered': [], 'selected': None, 'pickup_prompt': not switched,
                     'dialog_visible': not switched, 'pickup_switch': not switched, 'pickup_header': True,
                     'request_matches_restaurant': True, 'restaurant_requests': 2 if switched else 1,
                     'last_request_mode': 'PICKUP' if switched else 'DELIVERY'}, **self.overrides)

    def click(self, tab, selector):
        assert selector == modes.PICKUP_ONLY_SWITCH
        self.clicks.append(selector)


def test_pickup_only_prompt_switches_once_and_records_header_evidence(clock):
    client = PickupOnlyClient(clock)
    result = modes.select_order_mode(client, 'tab', 'pickup')
    assert client.clicks == [modes.PICKUP_ONLY_SWITCH]
    assert result['mode_evidence'] == 'pickup_only_header_and_request'
    assert result['last_restaurant_request_mode'] == 'PICKUP'
    assert client._grubhub_order_mode == 'pickup' and not client._grubhub_api_templates


def test_pickup_only_session_already_acknowledged(clock):
    client = PickupOnlyClient(clock)
    client.already_switched = True
    assert modes.select_order_mode(client, 'tab', 'pickup')['ui_verified']
    assert not client.clicks


@pytest.mark.parametrize('override', [
    {'request_matches_restaurant': False}, {'last_request_mode': 'DELIVERY'},
    {'restaurant_requests': 1}, {'pickup_header': False}, {'pickup_prompt': True},
])
def test_pickup_only_header_cannot_verify_a_stale_or_missing_transition(clock, override):
    client = PickupOnlyClient(clock, **override)
    with pytest.raises(RuntimeError, match='did not settle'):
        modes.select_order_mode(client, 'tab', 'pickup')
    assert client.clicks == [modes.PICKUP_ONLY_SWITCH]
    assert client._grubhub_api_templates == {'1':'old-context'}


def test_pickup_only_prompt_does_not_switch_requested_delivery(clock):
    client = PickupOnlyClient(clock)
    with pytest.raises(RuntimeError, match='pickup-only'):
        modes.select_order_mode(client, 'tab', 'delivery')
    assert not client.clicks


class ClosedPickupClient(PickupOnlyClient):
    """Unagi and Koja replace "Pickup only" with "Closed / Next pickup at ...".

    The scheduler can outlive the browser's resource timing entries.
    """
    def __init__(self, clock, *, ack=None, after=None):
        super().__init__(clock)
        self.ack = ack or {}
        self.after = after or {}
        self.scheduled = False

    def evaluate(self, tab, js):
        state = super().evaluate(tab, js)
        if js == 'performance.now()':
            return state
        state.update(restaurant_id='12661072', document_origin_ms=123, menu_cards=8)
        if self.clicks:
            state.update(pickup_header=False, next_pickup_header=True, order_settings_closed=True,
                         dialog_visible=not self.scheduled, blocked=not self.scheduled,
                         schedule_apply_visible=not self.scheduled, schedule_apply_text='pickup')
            state.update(self.ack)
            if self.scheduled:
                state.update(self.after)
        return state

    def dismiss_modal(self, tab):
        if self.clicks and not self.scheduled:
            self.scheduled = True
            return True
        return False


@pytest.mark.parametrize('cleared', [False, True])
def test_next_pickup_header_after_switch_and_scheduler(clock, cleared):
    after = dict(restaurant_requests=0, last_request_mode=None, request_matches_restaurant=False) if cleared else {}
    client = ClosedPickupClient(clock, after=after)
    result = modes.select_order_mode(client, 'tab', 'pickup', allow_closed_preorder=True,
                                     expected_restaurant_id='12661072')
    assert client.clicks == [modes.PICKUP_ONLY_SWITCH] and client.scheduled
    assert result['mode_evidence'] == 'next_pickup_header_and_request'
    assert result['pickup_closed_at_observation']
    assert result['last_restaurant_request_mode'] == 'PICKUP'
    assert result['ui_verified'] and not result.get('closed_store_preorder')


@pytest.mark.parametrize('ack,after', [
    ({'restaurant_id':'999'}, {}),
    ({'request_matches_restaurant':False}, {}),
    ({'restaurant_requests':1}, {}),
    ({'last_request_mode':'DELIVERY'}, {}),
    ({}, {'last_request_mode':'DELIVERY', 'restaurant_requests':3}),
    ({}, {'document_origin_ms':124, 'restaurant_requests':0, 'last_request_mode':None}),
    ({}, {'restaurant_requests':0, 'last_request_mode':None, 'next_pickup_header':False}),
    ({}, {'dialog_visible':True}),
    ({}, {'offered':['DELIVERY']}),
])
def test_next_pickup_header_cannot_mask_conflicting_or_missing_proof(clock, ack, after):
    client = ClosedPickupClient(clock, ack=ack, after=after)
    with pytest.raises(RuntimeError, match='did not settle'):
        modes.select_order_mode(client, 'tab', 'pickup', allow_closed_preorder=True,
                                expected_restaurant_id='12661072')
    assert client.clicks == [modes.PICKUP_ONLY_SWITCH]
    assert client._grubhub_api_templates == {'1':'old-context'}


def test_delivery_only_overrides_remembered_pickup_request(clock):
    client=Client(clock)
    client.evaluate=lambda *_: {'offered': [], 'delivery_only': True, 'last_request_mode':'PICKUP'}
    with pytest.raises(modes.PickupUnavailable):
        modes.select_order_mode(client,'tab','pickup')
    assert clock[0]==0 and not client.clicks
    assert client._grubhub_api_templates=={'1':'old-context'}


def test_delivery_only_header_raises_pickup_unavailable_when_restaurant_acknowledged(clock):
    client=Client(clock)
    client.evaluate=lambda *_: {
        'offered': [], 'selected': None, 'actionable': [], 'blocked': False,
        'delivery_only': False, 'delivery_header': True, 'pickup_header': False,
        'pickup_prompt': False, 'request_matches_restaurant': True,
        'last_request_mode': 'DELIVERY', 'restaurant_requests': 1,
    }
    with pytest.raises(modes.PickupUnavailable):
        modes.select_order_mode(client,'tab','pickup')
    assert clock[0]==0 and not client.clicks


def test_delivery_only_header_requires_restaurant_acknowledgement(clock):
    client=Client(clock)
    client.evaluate=lambda *_: {
        'offered': [], 'selected': None, 'actionable': [], 'blocked': True,
        'delivery_only': False, 'delivery_header': True, 'pickup_header': False,
        'pickup_prompt': False, 'request_matches_restaurant': False,
        'last_request_mode': 'DELIVERY', 'restaurant_requests': 1,
    }
    with pytest.raises(RuntimeError, match='delivery_header=True'):
        modes.select_order_mode(client,'tab','pickup')


def test_delivery_only_header_verifies_delivery_capture(clock):
    client=Client(clock)
    def read(tab, js):
        if js=='performance.now()': return clock[0]*1000
        return {
            'offered': [], 'selected': None, 'actionable': [], 'blocked': False,
            'dialog_visible': False, 'delivery_only': False, 'delivery_header': True,
            'pickup_header': False, 'pickup_prompt': False, 'request_matches_restaurant': True,
            'last_request_mode': 'DELIVERY', 'restaurant_requests': 1,
        }
    client.evaluate=read
    result=modes.select_order_mode(client,'tab','delivery')
    assert result['ui_verified']
    assert result['mode_evidence']=='delivery_only_header_and_request'
    assert not client.clicks


class OutOfRangeClient(Client):
    def __init__(self,clock,stuck=False):
        super().__init__(clock)
        self.out_of_range=True;self.stuck=stuck

    def evaluate(self,tab,js):
        state=super().evaluate(tab,js)
        if isinstance(state,dict):
            state.update(out_of_range=self.out_of_range,blocked=self.out_of_range)
        return state

    def click(self,tab,selector):
        assert selector=='[data-testid="out-of-delivery-switch-pickup"]'
        self.clicks.append(selector)
        if not self.stuck:
            self.out_of_range=False;self.selected='PICKUP';self.acknowledged='PICKUP'


def test_out_of_range_pickup_uses_modal_control_once_then_verifies(clock):
    client=OutOfRangeClient(clock)
    result=modes.select_order_mode(client,'tab','pickup')
    assert result['selected_mode']=='pickup'
    assert client.clicks==['[data-testid="out-of-delivery-switch-pickup"]']
    assert client._grubhub_order_mode=='pickup'
    assert client._grubhub_api_templates=={}


def test_out_of_range_delivery_cannot_silently_become_pickup(clock):
    client=OutOfRangeClient(clock)
    with pytest.raises(RuntimeError,match='refusing to capture pickup as delivery'):
        modes.select_order_mode(client,'tab','delivery')
    assert client.clicks==[]
    assert client._grubhub_api_templates=={'1':'old-context'}


def test_stuck_out_of_range_modal_is_bounded_and_not_repeatedly_clicked(clock):
    client=OutOfRangeClient(clock,stuck=True)
    with pytest.raises(RuntimeError,match='popup did not close'):
        modes.select_order_mode(client,'tab','pickup')
    assert len(client.clicks)==1
    assert clock[0]<=16


def test_cached_mode_page_does_not_require_a_new_restaurant_get(clock):
    client=Client(clock,selected='PICKUP',acknowledged='DELIVERY')
    result=modes.select_order_mode(client,'tab','pickup')
    assert result['selected_mode']=='pickup'
    assert result['last_restaurant_request_mode']=='DELIVERY'
    assert client._grubhub_request_since>0
    assert client.clicks==[]


def test_mode_output_directories_are_separate_and_legacy_delivery_is_unchanged(tmp_path):
    assert modes.output_directory(tmp_path,'delivery')==tmp_path
    assert modes.output_directory(tmp_path,'pickup')==tmp_path/'pickup'


def test_escape_can_close_a_late_overlay_before_the_owned_item(monkeypatch):
    monkeypatch.setattr(modes.time,'sleep',lambda _:None)
    class Overlays:
        presses=0
        def evaluate(self,*args):return self.presses<2
        def dismiss_modal(self,*args):return False
        def press(self,tab,key):
            assert key=='Escape';self.presses+=1
    client=Overlays();modes.close_owned_item(client,'tab')
    assert client.presses==2


def test_radio_click_409_conflict_retries_cleanly(clock):
    import requests
    class FlakyRadioClient(Client):
        def __init__(self, clock):
            super().__init__(clock)
            self.conflict_once = True
        def click(self, tab, selector):
            self.clicks.append(selector)
            if self.conflict_once:
                self.conflict_once = False
                resp = requests.Response()
                resp.status_code = 409
                raise requests.HTTPError('409 Conflict', response=resp)
            self.selected = 'PICKUP'
            self.acknowledged = 'PICKUP'
    client = FlakyRadioClient(clock)
    result = modes.select_order_mode(client, 'tab', 'pickup')
    assert result['ui_verified']
    assert len(client.clicks) == 2


def test_closed_no_preorder_accepts_only_matching_request_mode(clock):
    class ClosedNoPreorderClient:
        def __init__(self, last_mode):
            self.last_mode = last_mode
            self.clicks = []
        def dismiss_modal(self, tab):
            return False
        def evaluate(self, tab, script):
            if script == 'performance.now()':
                return 42.0
            return {
                'document_state': 'complete', 'restaurant_id': '10480472',
                'restaurant_requests': 1, 'menu_cards': 19, 'category_tabs': 9,
                'dialog_visible': False, 'selected': None,
                'last_request_mode': self.last_mode, 'offered': [], 'actionable': [],
                'pickup_prompt': False, 'pickup_switch': False,
                'pickup_header': False, 'delivery_header': False,
                'request_matches_restaurant': True, 'out_of_range': False,
                'delivery_only': False, 'order_mode_closed': [],
                'menu_unavailable_banner': False, 'order_settings_closed': True,
                'schedule_apply_visible': False, 'schedule_apply_text': None,
                'schedule_apply_rect': None, 'schedule_button_visible': False,
                'settings_whenfor_visible': False, 'settings_update_visible': False,
                'settings_toggles': [], 'settings_selected': None, 'blocked': False,
            }
    ok_client = ClosedNoPreorderClient('PICKUP')
    res = modes.select_order_mode(ok_client, 'tab', 'pickup', allow_closed_preorder=True)
    assert res['selected_mode'] == 'pickup'
    assert res['mode_evidence'] == 'closed_no_preorder_verified_request'
    assert res['pickup_closed_at_observation']

    # Mismatched DELIVERY request or allow_closed_preorder=False must fail closed
    wrong_mode = ClosedNoPreorderClient('DELIVERY')
    with pytest.raises(modes.OrderControlsTimeout):
        modes.select_order_mode(wrong_mode, 'tab', 'pickup', allow_closed_preorder=True)
    with pytest.raises(modes.OrderControlsTimeout):
        modes.select_order_mode(ClosedNoPreorderClient('PICKUP'), 'tab', 'pickup', allow_closed_preorder=False)


@pytest.mark.parametrize("change", [None, "wrong_store", "wrong_mode", "no_banner", "cards", "dialog", "loading"])
def test_closed_empty_menu_precedes_generic_timeout_only_for_confirmed_store(clock, change):
    state = dict(restaurant_id='101', request_matches_restaurant=True,
                 document_state='complete', last_request_mode='PICKUP',
                 menu_cards=0, menu_unavailable_banner=True, order_settings_closed=True,
                 offered=[], blocked=False)
    state.update({None:{}, 'wrong_store':dict(restaurant_id='102'),
                  'wrong_mode':dict(last_request_mode='DELIVERY'),
                  'no_banner':dict(menu_unavailable_banner=False), 'cards':dict(menu_cards=10),
                  'dialog':dict(dialog_visible=True), 'loading':dict(document_state='loading')}[change])
    client = Client(clock)
    client.evaluate = lambda *args: state
    if change == 'wrong_store':
        with pytest.raises(modes.ControlFailure, match='restaurant identity mismatch') as error:
            modes.select_order_mode(client, 'tab', 'pickup', expected_restaurant_id='101')
        assert error.value.reason == "grubhub_branch_mismatch"
        assert not client.clicks
        return
    with pytest.raises(modes.OrderControlsTimeout if change else modes.MenuUnavailable):
        modes.select_order_mode(client, 'tab', 'pickup', expected_restaurant_id='101')


def test_unavailable_menu_after_preorder_controls_disappear(clock):
    client = Client(clock)
    state = dict(restaurant_id='101', request_matches_restaurant=True, last_request_mode='PICKUP',
                 document_state='complete', offered=[], menu_cards=0, menu_unavailable_banner=True)
    client.evaluate = lambda *args: dict(state, offered=['PICKUP'] if clock[0] == 0 else [])
    with pytest.raises(modes.MenuUnavailable):
        modes.select_order_mode(client, 'tab', 'pickup', expected_restaurant_id='101')


def _terminal_state(**changes):
    return dict(dict(document_state="complete", restaurant_id="101", request_matches_restaurant=True,
                     restaurant_requests=1, last_request_mode="DELIVERY", offered=[], actionable=[],
                     menu_cards=0, category_tabs=0, order_settings_closed=True, blocked=False,
                     dialog_visible=False, url="secret", text="private data"), **changes)


@pytest.mark.parametrize("change,reason", [
    (dict(region_unavailable=True, restaurant_requests=0), "grubhub_region_unavailable"),
    (dict(listing_unavailable=True), "grubhub_listing_unavailable"),
    (dict(listing_unavailable=True, last_request_mode="PICKUP"), "grubhub_listing_unavailable"),
    (dict(menu_unavailable_banner=True, delivery_paused=True), "delivery_menu_unavailable"),
    (dict(menu_unavailable_banner=True, last_request_mode="PICKUP"), "menu_unavailable"),
    (dict(menu_cards=28, category_tabs=13, restaurant_requests=0, last_request_mode=None), "menu_without_order_controls"),
    (dict(restaurant_requests=0, last_request_mode=None), "no_menu_or_restaurant_request"),
    (dict(last_request_mode="PICKUP"), "empty_pickup_page"),
    (dict(delivery_paused=True), "empty_delivery_page"),
    (dict(listing_unavailable=True, request_matches_restaurant=False), "empty_delivery_page"),
    (dict(listing_unavailable=True, document_state="interactive"), "empty_delivery_page"),
    (dict(listing_unavailable=True, menu_cards=1), "menu_without_order_controls"),
    (dict(selected="DELIVERY", offered=["DELIVERY", "PICKUP"], pickup_disabled=True,
          order_mode_closed=["PICKUP"], menu_cards=13), "pickup_closed_now"),
    (dict(selected="DELIVERY", offered=["DELIVERY", "PICKUP"], pickup_disabled=True,
          order_mode_closed=["DELIVERY"]), "pickup_control_disabled"),
])
def test_terminal_control_reason_does_not_guess_pickup(clock, change, reason):
    client = Client(clock)
    client.evaluate = lambda *_: _terminal_state(**change)
    with pytest.raises(modes.ControlFailure) as error:
        modes.select_order_mode(client, "tab", "pickup", allow_closed_preorder=True, expected_restaurant_id="101")
    assert error.value.reason == reason
    assert not ({"text", "url"} & error.value.diagnostics.keys())
    assert not client.clicks
    if change.get("region_unavailable"):
        assert clock[0] == 0


def test_closed_pickup_with_preorder_does_not_suppress_visible_cards(clock):
    class Preorder(Client):
        scheduled = False

        def evaluate(self, tab, js):
            if js == "performance.now()":
                return 1000 * clock[0]
            schedule = self.selected == "PICKUP" and not self.scheduled
            return _terminal_state(menu_cards=23, category_tabs=9, offered=["DELIVERY", "PICKUP"],
                                   selected=self.selected, actionable=["DELIVERY", "PICKUP"],
                                   last_request_mode=self.selected, order_mode_closed=["PICKUP"],
                                   schedule_apply_visible=schedule, schedule_apply_text="pickup",
                                   blocked=schedule, dialog_visible=schedule)

        def click(self, tab, selector, **kwargs):
            self.clicks.append(selector)
            if selector == modes.SCHEDULE_APPLY_SELECTOR:
                self.scheduled = True
            else:
                self.selected = "PICKUP"

    client = Preorder(clock)
    result = modes.select_order_mode(client, "tab", "pickup", allow_closed_preorder=True,
                                     expected_restaurant_id="101")
    assert client.scheduled and len(client.clicks) == 2
    assert result["ui_verified"] and result["closed_store_preorder"] and result["pickup_closed_at_observation"]
