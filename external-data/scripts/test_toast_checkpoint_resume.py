"""Check the option groups a resumed worker sees after checkpoint expansion."""
import json

import scrape_toast_menu as toast


def test_resume_preserves_legacy_groups_and_expands_successful_retry(tmp_path):
    path = tmp_path / 'toast.json'
    url = 'https://order.toasttab.com/online/sample'
    legacy_groups = [{'group': 'Legacy size', 'options': []}]
    legacy = {'item_id': 'old', 'section': 'Main', 'name': 'Plate',
              'modal_capture_status': 'captured', 'option_groups': legacy_groups}
    retry = {'item_id': 'new', 'section': 'Main', 'name': 'Soup',
             **toast.failed_modal_outcome('dialog timeout')}
    toast.write_checkpoint(path, url, url, [legacy, retry], complete=False)

    saved, error = toast.load_previous_options(path, url)
    assert error is None and set(saved) == {'old'}
    assert saved['old']['option_groups'] == legacy_groups

    document = toast.read_toast_checkpoint(path, source_url=url)
    groups = [{'group': 'Size'}]
    toast.apply_modal_outcome({'new': [document['result'][1]]}, 'new',
                              toast.successful_modal_outcome({'option_groups': groups}))
    toast.write_checkpoint(path, url, url, document['result'], complete=True)

    raw = json.loads(path.read_text())
    for item in raw['result']:
        assert item['option_groups'][0] in raw['option_groups_table']
    resumed, error = toast.load_previous_options(path, url)
    assert error is None
    assert resumed['old']['option_groups'] == legacy_groups
    assert resumed['new']['option_groups'] == groups
    assert 'modal_error' not in resumed['new']
