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
