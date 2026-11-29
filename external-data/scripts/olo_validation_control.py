"""Opt-in, labelled validation hooks for bounded Olo lifecycle tests."""
from pathlib import Path
import time

import requests

from menu_capture_storage import atomic_json, load_checkpoint
from olo_browser import utc_now
from olo_data import OloError


class ValidationControl:
    def __init__(self, path):
        self.path = Path(path) if path else None
        self.config = load_checkpoint(path, schema_version=1) if path else {}
        if path and (not self.config or self.config.get('scope') != 'olo_bounded_lifecycle'):
            raise OloError('invalid_validation_control')
        if type(self.config.get('fail_first_inventory', False)) is not bool:
            raise OloError('invalid_validation_control')
        pause = self.config.get('interrupt_window_seconds', 0)
        if type(pause) is not int or not 0 <= pause <= 20:
            raise OloError('invalid_validation_control')

    def before_initial_inventory(self):
        if self.config.get('fail_first_inventory'):
            self.config['fail_first_inventory'] = False
            self.event('labelled_pre_read_transport_fault')
            error = requests.ConnectionError('Labelled validation fault before reading browser state')
            error.validation_injected = True
            raise error

    def event(self, kind, **details):
        self.config.setdefault('events', []).append({'at': utc_now(), 'kind': kind, **details})
        atomic_json(self.path, self.config)

    def after_receipt(self, product_id, ref):
        if self.config.get('interrupt_after_receipt') != product_id:
            return
        self.config['interrupt_after_receipt'] = None
        self.event('labelled_external_interrupt_ready', product_id=product_id, receipt=ref)
        ready = Path(str(self.path) + '.ready.json')
        atomic_json(ready, {'product_id': product_id, 'receipt': ref})
        time.sleep(self.config.get('interrupt_window_seconds', 0))
