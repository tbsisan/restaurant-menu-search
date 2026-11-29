"""New providers remain opt-in and use the real shared provider boundary."""
from pathlib import Path

import pytest

import orchestrate_menu_harvests as fleet


OPTIONS = {
    'cashapp': [],
    'appfront': ['--appfront-item-id', '6a1dc06b32164f5080ee8214'],
    'eatstreet': ['--eatstreet-item-ids', '36056938'],
    'hungerrush': ['--hungerrush-category', 'Beverages', '--hungerrush-item-id', 'i36'],
}


def test_new_builds_do_not_change_default_provider_cohort():
    assert fleet.parser().parse_args([]).providers == [
        'doordash', 'toast', 'grubhub', 'ubereats', 'clover', 'beyondmenu']


@pytest.mark.parametrize('name', OPTIONS)
def test_opt_in_cli_reaches_actual_adapter_with_isolated_output(name, tmp_path, monkeypatch):
    module = getattr(fleet, name)
    original = module.provider_adapter
    assigned = []

    def adapter(args):
        assigned.append(args.output_dir)
        return original(args)

    monkeypatch.setattr(module, 'provider_adapter', adapter)
    received = []
    monkeypatch.setattr(fleet, 'run_dispatch',
                        lambda args, providers, **kw: received.append((providers, kw)) or 0)
    args = fleet.parser().parse_args([
        '--providers', name, '--output-dir', str(tmp_path), *OPTIONS[name]])
    assert fleet.scheduler(args) == 0
    assert assigned == [tmp_path / name]
    providers, flags = received[0]
    assert flags['namespaced'] is True
    assert len(providers) == 1
    assert providers[0].name == name
    assert providers[0].modes == ('pickup',)
    assert all(callable(getattr(providers[0], field)) for field in
               ('load_targets', 'completed', 'recent', 'output_path', 'launch'))


def test_four_explicit_providers_share_one_dispatch_call(tmp_path, monkeypatch):
    received = []
    monkeypatch.setattr(fleet, 'run_dispatch',
                        lambda args, providers, **kw: received.append((args, providers, kw)) or 0)
    options = [part for values in OPTIONS.values() for part in values]
    args = fleet.parser().parse_args([
        '--providers', *OPTIONS, '--output-dir', str(tmp_path), *options])
    assert fleet.scheduler(args) == 0
    assert len(received) == 1
    _, providers, flags = received[0]
    assert [p.name for p in providers] == list(OPTIONS)
    assert flags['namespaced'] is True
