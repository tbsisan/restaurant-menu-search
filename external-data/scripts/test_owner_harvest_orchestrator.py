import json

import orchestrate_menu_harvests as fleet
from orchestrate_owner_harvests import DEFAULT_TARGETS, Target, batch_path, discover, provider_adapter


def test_owner_saved_targets_keep_same_domain_locations_separate():
    targets = discover(DEFAULT_TARGETS)
    by_name = {target.name: target for target in targets}
    mi_pueblo = by_name['Taqueria Mi Pueblo Mexican Restaurant']
    jordan = by_name["Jordan's Family Restaurant"]
    pizza = by_name['Pizza Connection']
    assert mi_pueblo.key.startswith('mipueblorestaurant.com/')
    assert jordan.key.startswith('mipueblorestaurant.com/')
    assert mi_pueblo.key != jordan.key
    assert pizza.street == '1077 Southfield Rd'
    assert pizza.location_id == 'PxBeIFcN6Z66'


def test_owner_is_pickup_only_and_opt_in(tmp_path):
    assert 'owner' not in fleet.parser().parse_args([]).providers
    targets = tmp_path / 'targets.json'
    targets.write_text(json.dumps({'provider': 'owner', 'targets': [
        dict(name='Example', city='Detroit', street='10 Main St', ordering_url='https://example.com/menu'),
    ]}))
    args = fleet.parser().parse_args(['--providers', 'owner', '--owner-targets', str(targets)])
    provider = provider_adapter(args)
    assert provider.name == 'owner' and provider.modes == ('pickup',)
    assert provider.load_targets() == [Target('Example', 'Detroit', '10 Main St', 'https://example.com/menu')]


def test_owner_output_separates_pickup_requests_and_normalizes_www(tmp_path):
    one = Target('Example', 'Detroit', '10 Main St', 'https://example.com/menu')
    two = Target('Example', 'Detroit', '10 Main Street', 'https://www.example.com/menu/')
    assert batch_path(tmp_path, one) == batch_path(tmp_path, two)
    assert batch_path(tmp_path, one, 'asap') != batch_path(tmp_path, two)
    assert batch_path(tmp_path, one).name.startswith('example-')


def test_owner_publishes_whole_menus_and_runs_continuously(tmp_path):
    from argparse import Namespace
    args = fleet.parser().parse_args(['--providers', 'owner', '--run', '--continuous'])
    assert args.owner_limit_items == 0 and not args.once
    assert provider_adapter(Namespace(**{**vars(args), 'output_dir': tmp_path})).name == 'owner'
