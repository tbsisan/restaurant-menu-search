"""Regression coverage for Grubhub's mutually exclusive option accordions."""
import copy
import pytest

import grubhub_options as options
import grubhub_options_api as api


class AccordionClient:
    def __init__(self, groups=('protein', 'cheese'), stuck=False, disappear=False):
        self.open = False
        self.expanded = groups[0] if groups else None
        self.groups = groups
        self.stuck = stuck
        self.disappear = disappear
        self.clicks = []
        self.presses = []
        self.reads = 0

    def dismiss_modal(self, tab):
        pass

    def click(self, tab, selector):
        self.clicks.append(selector)
        if selector.startswith('button.restaurant-menu-item__button'):
            self.open = True
            return
        # Opening a group closes the preceding group, as on the live site.
        group_id = selector.split('"')[1]
        assert group_id in self.groups
        if not self.stuck:
            self.expanded = group_id

    def press(self, tab, key):
        assert tab == 'tab' and key == 'Escape'
        self.presses.append(key)
        self.open = False

    def evaluate(self, tab, js):
        if js != options.OPTIONS_JS:
            return self.open
        self.reads += 1
        assert self.reads < 100, 'Repeated accordion reads must be bounded'
        if self.disappear and self.reads > 2:
            self.open = False
        if not self.open:
            return None
        return copy.deepcopy({
            'ready': True, 'item_id': '123', 'name': 'Torta',
            'base_price_text': '$10.00',
            'groups': [{
                'platform_group_id': group_id, 'group': group_id,
                'expanded': self.expanded == group_id,
                'options': [{'name': group_id + ' choice', 'control': 'radio',
                             'price_cents': 125 if group_id == 'cheese' else 0}]
                           if self.expanded == group_id else [],
            } for group_id in self.groups],
        })


@pytest.fixture(autouse=True)
def no_delays(monkeypatch):
    monkeypatch.setattr(options.time, 'sleep', lambda _: None)


@pytest.mark.parametrize('mounts', [True, False])
def test_api_seed_waits_for_late_dialog_and_closes_only_its_own(monkeypatch, mounts):
    monkeypatch.setattr(api, '_mount_seed_item', lambda *args: None)
    monkeypatch.setattr(api, '_ensure_seed_visible', lambda *args: None)

    class Client:
        clicked = False
        reads = 0
        presses = 0
        fetched = 0

        def evaluate(self, tab, js):
            if js == api.ITEM_DIALOG_OPEN_JS:
                if self.clicked:
                    self.reads += 1
                return mounts and self.reads >= 8 and not self.presses
            if not self.clicked:
                return {'needs_template': True}
            self.fetched += 1
            return {'status': 200}

        def dismiss_modal(self, tab):
            return False

        def click(self, tab, selector):
            assert not self.clicked
            self.clicked = True

        def press(self, tab, key):
            assert key == 'Escape' and self.reads >= 8
            self.presses += 1

    client = Client()
    if mounts:
        assert api._read_response(client, 'tab', {'id': '1'}) == {'status': 200}
        assert client.presses == client.fetched == 1
    else:
        with pytest.raises(api.ApiCaptureError) as failure:
            api._read_response(client, 'tab', {'id': '1'})
        assert failure.value.recovery_required
        assert failure.value.kind == 'menu_item_dialog_timeout'
        assert client.presses == 0 and client.fetched == 1


def test_auto_collapsing_groups_are_saved_once_and_modal_closes():
    client = AccordionClient()
    result = options.capture_options_dom(client, 'tab', {'id': '123', 'name': 'Torta'})
    assert result['status'] == 'captured'
    assert [g['group'] for g in result['option_groups']] == ['protein', 'cheese']
    assert [g['options'][0]['price_cents'] for g in result['option_groups']] == [0, 125]
    # Protein was already open: only one expansion click is needed.
    assert client.clicks[1:] == ['[data-testid="cheese"] [data-testid="expansion-panel-title"] >> nth=0']
    assert client.presses == ['Escape']
    assert not client.open
    assert client.reads < 10


def test_stuck_group_fails_without_toggling_it_repeatedly():
    client = AccordionClient(stuck=True)
    with pytest.raises(RuntimeError, match='did not expose choices'):
        options.capture_options_dom(client, 'tab', {'id': '123', 'name': 'Torta'})
    assert len(client.clicks) == 2  # Item plus one attempt to expand cheese.
    assert client.presses == ['Escape']
    assert not client.open


def test_disappearing_dialog_is_a_failure_not_optionless():
    client = AccordionClient(disappear=True)
    with pytest.raises(RuntimeError, match='dialog disappeared'):
        options.capture_options_dom(client, 'tab', {'id': '123', 'name': 'Torta'})


def test_optionless_requires_settled_dialog_and_closes():
    client = AccordionClient(groups=())
    result = options.capture_options_dom(client, 'tab', {'id': '123', 'name': 'Torta'})
    assert result['status'] == 'confirmed_optionless'
    assert result['option_groups'] == []
    assert client.presses == ['Escape']


def test_dom_fallback_does_not_close_or_replace_a_preexisting_item():
    client = AccordionClient()
    client.open = True
    with pytest.raises(RuntimeError, match='existing item dialog'):
        options.capture_options_dom(client, 'tab', {'id': '123', 'name': 'Torta'})
    assert client.open and client.clicks == client.presses == []


def test_dom_fallback_cleans_up_when_opening_succeeds_but_click_response_fails():
    class PartialClick(AccordionClient):
        def click(self, tab, selector):
            super().click(tab, selector)
            raise RuntimeError('click response lost')
    client = PartialClick()
    with pytest.raises(RuntimeError, match='click response lost'):
        options.capture_options_dom(client, 'tab', {'id': '123', 'name': 'Torta'})
    assert not client.open and client.presses == ['Escape']


def test_dom_fallback_times_out_loading_and_closes_its_dialog():
    class Loading(AccordionClient):
        def evaluate(self, tab, js):
            if js == options.OPTIONS_JS:
                self.reads += 1
                return {'ready': False}
            return super().evaluate(tab, js)
    client = Loading()
    with pytest.raises(RuntimeError, match='did not finish loading'):
        options.capture_options_dom(client, 'tab', {'id': '123', 'name': 'Torta'})
    assert client.reads == 40
    assert not client.open and client.presses == ['Escape']


def test_checkpoint_preserves_results_and_rejects_other_source(tmp_path):
    path = tmp_path / 'checkpoint.json'
    entries = {'key': {'status': 'captured', 'option_groups': []}}
    options.write_checkpoint(path, 'https://restaurant.test/1', entries)
    assert options.read_checkpoint(path, 'https://restaurant.test/1') == entries
    assert not path.with_suffix('.tmp').exists()
    with pytest.raises(ValueError, match='mismatch'):
        options.read_checkpoint(path, 'https://restaurant.test/2')


def test_featured_copy_reuses_capture_but_price_change_does_not():
    item = {'id': '123', 'name': 'Torta', 'price': '$10', 'category_id': 'tortas'}
    key = options.capture_key('url', item)
    assert options.capture_key('url', {**item, 'category_id': 'featured'}) == key
    assert options.capture_key('url', {**item, 'price': '$12'}) != key
