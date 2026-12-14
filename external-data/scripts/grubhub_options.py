"""Extract Grubhub item configuration groups, excluding recommendation carousels."""
import hashlib
import json
import time
from pathlib import Path

from grubhub_options_api import ApiCaptureError, capture_api_options
from grubhub_order_mode import close_owned_item, ITEM_DIALOG_OPEN_JS
from menu_capture_storage import atomic_json, load_checkpoint, artifact_matches, validate_object, CheckpointError
from menu_options_storage import compact_grubhub_checkpoint, expand_grubhub_checkpoint
from menu_browser_interactions import poll_until, owned_dialog


OPTIONS_JS = Path(__file__).with_name('grubhub_options_dom.js').read_text().strip()


def capture_key(url, item):
    evidence=[3,url,item.get('id'),item.get('name'),item.get('price')]
    return hashlib.sha256(json.dumps(evidence,ensure_ascii=False).encode()).hexdigest()


def write_checkpoint(path, url, entries):
    atomic_json(path, compact_grubhub_checkpoint({'schema_version':1,'source_url':url,'entries':entries}))


def read_checkpoint(path,url):
    data = load_checkpoint(path, schema_version=1, fields={'source_url':str, 'entries':dict})
    if data is None:
        return {}
    data = expand_grubhub_checkpoint(data)
    if data['source_url'] != url:
        raise CheckpointError(path, 'checkpoint_source_mismatch')
    entries = {}
    for key, entry in data['entries'].items():
        try:
            validate_object(entry, fields={'status':str})
            if entry['status'] in ('captured', 'confirmed_optionless'):
                validate_object(entry, fields={'option_groups':list})
            context = entry.get('request_context')
            if context is not None:
                validate_object(context)
                if 'locationMode' in context:
                    validate_object(context, fields={'locationMode':str})
        except ValueError:
            entries[key] = {'status':'failed', 'error':'Invalid checkpoint entry'}
            continue
        if entry.get('raw_artifact') is not None and not artifact_matches(entry['raw_artifact']):
            entry = {'status':'failed', 'error':'Saved raw artifact is missing, unreadable or damaged'}
        entries[key] = entry
    return entries


def close_item(client,tab):
    return close_owned_item(client,tab)


def capture_options_dom(client,tab,item):
    """Read every initial configuration group; never click an add-to-order CTA."""
    selector='button.restaurant-menu-item__button[impressionid='+json.dumps(str(item['id']))+'] >> nth=0'
    def open_item():
        client.dismiss_modal(tab)
        client.click(tab,selector)
    with owned_dialog(is_open=lambda: client.evaluate(tab,ITEM_DIALOG_OPEN_JS),
                      open_dialog=open_item, cleanup=lambda: close_item(client,tab)):
        result = poll_until(lambda: client.evaluate(tab,OPTIONS_JS),
                            ready=lambda state: state and state['ready'],
                            timeout_s=10, poll_s=.25, max_attempts=40,
                            before_poll=lambda: client.dismiss_modal(tab))
        if not result.ready:raise RuntimeError('Item dialog did not finish loading')
        state=result.value
        if state['item_id'] and state['item_id']!=str(item['id']):
            raise RuntimeError('Wrong item dialog opened')
        if not state['item_id'] and state['name'].casefold()!=item['name'].casefold():
            raise RuntimeError('Cannot verify item dialog identity')
        # Only one accordion may remain expanded. Capture each group's rows
        # before opening the next, rather than trying to keep all groups open.
        collected = {}
        for _ in range(60):
            state=client.evaluate(tab,OPTIONS_JS)
            if not state or not state['ready']:
                raise RuntimeError('Item dialog disappeared while reading options')
            pending=next((g for g in state['groups'] if g['platform_group_id'] not in collected),None)
            if pending is None:
                break
            group_id=pending['platform_group_id']
            if not pending['expanded']:
                group_selector='[data-testid='+json.dumps(group_id)+'] [data-testid="expansion-panel-title"] >> nth=0'
                client.click(tab,group_selector)
            def read_group():
                check=client.evaluate(tab,OPTIONS_JS)
                if not check or not check['ready']:
                    raise RuntimeError('Item dialog disappeared while reading options')
                group=next((g for g in check['groups'] if g['platform_group_id']==group_id),None)
                return group if group and group['expanded'] and group['options'] else None
            result = poll_until(read_group, timeout_s=6, poll_s=.2, max_attempts=30,
                                before_poll=lambda: client.dismiss_modal(tab))
            if not result.ready:
                raise RuntimeError('Option group did not expose choices')
            collected[group_id]=result.value
        else:
            raise RuntimeError('Too many distinct option groups')
        if not collected:
            # Confirm an optionless hydrated dialog after a second settled read.
            time.sleep(2)
            state=client.evaluate(tab,OPTIONS_JS)
            if not state or not state['ready']:
                raise RuntimeError('Item dialog disappeared before optionless confirmation')
            if state['groups']:
                raise RuntimeError('Option groups appeared late; retry this item')
        groups=list(collected.values())
        if any(any(not o['name'] or not o['control'] or o['price_cents'] is None for o in g['options']) for g in groups):
            raise RuntimeError('Options are not fully represented by supported controls')
        return {'status':'captured' if groups else 'confirmed_optionless',
                'option_groups':groups,'base_price_text':state['base_price_text'],
                'scope':'initial_configuration','method':'dom_fallback',
                'option_tree_complete':False,'conditional_options_captured':False,
                'conditional_choices_explored':False,
                'captured_at':time.time()}


def capture_options(client, tab, item, raw_dir=None, expected_mode=None):
    """Prefer a structured browser read; retain explicitly limited DOM fallback."""
    try:
        outcome=capture_api_options(client, tab, item, raw_dir)
        if expected_mode and (outcome.get('request_context') or {}).get('locationMode','').casefold()!=expected_mode.casefold():
            raise RuntimeError('Grubhub request mode does not match '+expected_mode+'; refusing mislabeled prices')
        return outcome
    except ApiCaptureError as exc:
        # The capture controller can retry transient API/browser failures.
        # Opening a DOM dialog behind an unhealthy browser is not recovery.
        if exc.retryable:
            raise
        outcome = capture_options_dom(client, tab, item)
        outcome['fallback_reason'] = str(exc)
        outcome['capture_limitations'] = [
            'Only the initial configuration was captured; alternative branches and free-choice rules may be missing.'
        ]
        if exc.artifact:
            outcome['raw_artifact'] = exc.artifact
        return outcome


def complete_capture(entry):
    if not isinstance(entry,dict) or entry.get('status') not in ('captured', 'confirmed_optionless') or entry.get('option_tree_complete') is not True or entry.get('scope') != 'all_returned_configurations':
        return False
    artifact = entry.get('raw_artifact')
    if artifact is not None:
        return artifact_matches(artifact)
    return True
