from pathlib import Path
import json

from menu_capture_storage import atomic_json
from kwickpos_data import KwickError
from orchestrate_kwickpos_harvests import KwickTarget, discover_targets, metrics, output_path
from scrape_kwickpos_menu import capture
from test_kwickpos_capture import arguments, Browser


def test_saved_target_normalizes_verified_host_alias(tmp_path):
    records = tmp_path / 'records.jsonl'
    records.write_text(json.dumps({'name': 'Gus & Us Grill', 'city': 'Allen Park',
        'pos_url': 'https://gusus.kwickmenu.com/index.php'}) + '\n' +
        json.dumps({'name': 'Unrelated', 'city': 'Allen Park',
                    'pos_url': 'https://kwickmenu.com.fake.example/'}) + '\n')
    [result] = discover_targets([records])
    assert result.key == 'https://gusus.kwickmenu.com/'
    assert output_path(tmp_path, result).parent.name == 'pickup'


def test_current_report_controls_acceptance_and_failure_domain(tmp_path):
    output = tmp_path / 'output.json'
    args = arguments(output)
    capture(args, Browser())
    target = KwickTarget(args.merchant, 'Allen Park', args.url, args.address)
    state = metrics(output, target, 24, 'test')
    assert state['accepted'] and state['batch_complete'] and not state['menu_complete']
    assert state['successful'] > 0
    assert not metrics(output, target, 24, 'different-run')['accepted']
    attempt = Path(str(output) + '.attempts.json')
    report = json.loads(attempt.read_text())
    report.update(status='failed', run_id='retry', diagnostic={'kind':'fulfillment_unverified'})
    atomic_json(attempt, report)
    state = metrics(output, target, 24, 'retry')
    assert not state['accepted'] and state['failure_effect'] == 'neutral'
    assert state['successful'] > 0


def test_expiration_between_receipt_reads_is_neutral(tmp_path, monkeypatch):
    output = tmp_path / 'output.json'
    args = arguments(output)
    capture(args, Browser())
    target = KwickTarget(args.merchant, 'Allen Park', args.url, args.address)

    def expired(*_args, **_kwargs):
        raise KwickError('expired_acquisition')

    monkeypatch.setattr('orchestrate_kwickpos_harvests.compatible_receipt', expired)
    state = metrics(output, target, 24)
    assert state['state'] == 'stale' and not state['accepted']
    assert state['failure_effect'] == 'neutral' and state['target_failure'] is None
