"""A visible merchant notice is a time-specific observation of online ordering."""
from datetime import datetime
import json
from pathlib import Path
import sys
from unittest.mock import Mock

import pytest

from clover_catalog import CatalogError
from clover_fulfillment import OrderingUnavailable, STATE_JS, listed_service_hours, verify
from clover_observation_history import history_path
import orchestrate_clover_harvests as fleet
import scrape_clover_menu as scraper
from test_clover_camoufox_client import PROXY, tiny_snapshot
from test_clover_catalog import SOURCE
from test_clover_harvest_orchestrator import target, worker_args
from test_menu_browser_interactions_rest import browser, page

BANNER = "Fixture isn't accepting online orders right now."


def test_banner_selector_only_reads_a_visible_order_notice(page):
    client, tab = page
    client.evaluate(tab, """(() => {
      document.body.innerHTML = `<p>Unrelated isn't accepting online orders right now.</p>
        <div role="alert">Pickup unavailable</div>
        <div role="alert" data-testid="not-accepting-order-banner" hidden>
          <p>Fixture isn't accepting online orders right now.</p>
        </div>`;
    })()""")
    assert client.evaluate(tab, STATE_JS)['ordering_banner'] is None
    client.evaluate(tab, 'document.querySelector("[hidden]").hidden=false')
    assert client.evaluate(tab, scraper.SNAPSHOT_JS)['fulfillment_state']['ordering_banner'] == BANNER


@pytest.mark.parametrize('with_hours', [False, True])
def test_notice_reaches_history_cli_and_worker_without_cart_or_retry(worker_args, monkeypatch, capsys, with_hours):
    def disabled(merchant):
        for service in merchant['services']:
            service.update(enabled=False)
            if with_hours and service['type'] == 'PICKUP':
                service['hours'] = {day:[{'start':'0000', 'end':'2400'}] for day in
                                    'monday tuesday wednesday thursday friday saturday sunday'.split()}
    snapshot = tiny_snapshot(merchant_change=disabled)
    snapshot['fulfillment_state'].update(ordering_banner=BANNER, cart_open=False)
    snapshot['cards'] = []  # a notice may render before the item list
    client = Mock(proxy=PROXY, route_verified=True)
    client.open_tab.return_value = 'owned'
    client.evaluate.return_value = snapshot
    monkeypatch.setattr(scraper, 'CamoufoxRestClient', lambda *a: client)

    def execute(command, **kwargs):
        monkeypatch.setattr(sys, 'argv', command[1:])
        with pytest.raises(SystemExit) as result:
            scraper.main()
        return Mock(returncode=result.value.code)

    monkeypatch.setattr(fleet.subprocess, 'run', execute)
    assert fleet.worker(worker_args) == 2
    assert BANNER in capsys.readouterr().err
    client.open_tab.assert_called_once()
    client.click.assert_not_called()
    client.close_tab.assert_called_once_with('owned')
    assert not Path(worker_args.output).exists()
    report = fleet.attempt_report(worker_args.output, target().ordering_url, mode='pickup')
    assert report['status'] == 'ordering_unavailable'
    attempt, = report['attempts']
    assert not attempt['retry_planned'] and attempt['kind'] == 'ordering_unavailable'
    assert datetime.fromisoformat(attempt['observed_at']).tzinfo
    row, = json.loads(history_path(worker_args.output).read_text())['snapshots']
    assert row['stop_reason'] == 'ordering_unavailable' and not row['complete']
    done = json.loads(Path(worker_args.done_file).read_text())
    assert not done['unproductive'] and done['target_failure'] is None
    metrics = done['metrics']
    assert not metrics['artifact_complete'] and not metrics['failure_kind']
    notice = metrics['ordering_availability']
    assert notice['status'] == 'ordering_unavailable' and notice['banner'] == BANNER
    assert notice['observed_at'] == attempt['observed_at']
    assert notice.get('operating_status') == ('temporarily_closed' if with_hours else None)
    worker_args.output_dir = Path(worker_args.output).parent
    monkeypatch.setattr(fleet, 'batch_path', lambda *a: Path(worker_args.output))
    assert not fleet.provider_adapter(worker_args).blocked([target()])


def test_banner_does_not_override_merchant_identity(tmp_path):
    snapshot = tiny_snapshot()
    snapshot['fulfillment_state']['ordering_banner'] = BANNER
    client = Mock()
    client.evaluate.return_value = snapshot
    with pytest.raises(CatalogError, match='differs from requested'):
        scraper.wait_for_catalog(client, 't', 'https://other.cloveronline.com/menu/all',
                                 output=tmp_path/'other.json')


def test_banner_overrides_stale_verified_cart_and_retains_last_frame(tmp_path):
    snapshot = tiny_snapshot()
    snapshot['fulfillment_state']['ordering_banner'] = BANNER
    assert not verify(snapshot, 'merchant1')['verified']
    client = Mock()
    client.evaluate.side_effect = [tiny_snapshot(), snapshot]
    output = tmp_path/'menu.json'
    with pytest.raises(OrderingUnavailable, match='accepting online orders'):
        scraper.wait_for_catalog(client, 't', SOURCE, output=output, mode='pickup')
    progress = json.loads(Path(str(output)+'.discovery.json').read_text())
    assert progress['observations'][-1]['reason'] == BANNER


def test_listed_service_hours_handles_three_digit_morning_clock():
    def morning_hours(merchant):
        for service in merchant['services']:
            if service['type'] == 'PICKUP':
                service['hours'] = {'monday': [{'start': '700', 'end': '2100'}],
                                    'sunday': [{'start': '1100', 'end': '1700'}]}
    snapshot = tiny_snapshot(merchant_change=morning_hours)
    assert listed_service_hours(snapshot, 'pickup') == [
        {'dayOfWeek': 'Monday', 'opens': '07:00', 'closes': '21:00'},
        {'dayOfWeek': 'Sunday', 'opens': '11:00', 'closes': '17:00'},
    ]
