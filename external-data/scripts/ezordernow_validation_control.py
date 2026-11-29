"""Opt-in labelled lifecycle faults; originals and acquisition times stay intact."""
from pathlib import Path
import copy
import json
import time
import requests
from menu_capture_storage import atomic_json, load_checkpoint, capture_lock
from ezordernow_contract import EzOrderNowError, now


class ValidationControl:
    def __init__(self, path=None):
        self.path = Path(path) if path else None
        if self.path:
            value = load_checkpoint(self.path, schema_version=1)
            if value.get('scope') != 'ezordernow_bounded_lifecycle' or value.get('fail_before_get', 0) not in (0, 1) or not 0 <= value.get('barrier_seconds', 0) <= 30:
                raise EzOrderNowError('invalid_validation_control')

    def before(self):
        if not self.path:
            return
        with capture_lock(str(self.path) + '.lock'):
            value = load_checkpoint(self.path)
            if not value.get('fail_before_get'):
                return
            value['fail_before_get'] = 0
            value.setdefault('events', []).append({'at': now(), 'kind': 'labelled_pre_get_fault'})
            atomic_json(self.path, value)
        e = requests.ConnectionError('Labelled EzOrderNow fault before source GET')
        e.injected = True
        raise e

    def response(self, packet, reference, save):
        if not self.path:
            return packet
        with capture_lock(str(self.path) + '.lock'):
            value = load_checkpoint(self.path)
            if not value.get('html_once'):
                return packet
            value['html_once'] = False
            value.setdefault('events', []).append({'at': now(), 'kind': 'labelled_http200_html_clone', 'original': reference})
            atomic_json(self.path, value)
        clone = copy.deepcopy(packet)
        clone.update(content_type='text/html', body='<html>Labelled negotiation-failure test clone</html>',
            validation_injected=True, source_original=reference)
        save('labelled-injected-html', clone)
        return clone

    def after(self, reference):
        if not self.path:
            return
        value = load_checkpoint(self.path)
        if not value.get('barrier_after_receipt'):
            return
        value['barrier_after_receipt'] = False
        value.setdefault('events', []).append({'at': now(), 'kind': 'external_interrupt_barrier', 'receipt': reference})
        atomic_json(self.path, value)
        atomic_json(str(self.path) + '.ready.json', {'receipt': reference, 'at': now()})
        deadline = time.monotonic() + value.get('barrier_seconds', 30)
        while time.monotonic() < deadline and not Path(str(self.path) + '.release').exists():
            time.sleep(.2)
