"""Explicit bounded local fault injection for scheduler acceptance checks."""
from pathlib import Path
import time

import requests

from kwickpos_data import KwickError
from menu_capture_storage import atomic_json, load_checkpoint


class Validation:
    def __init__(self, path):
        self.path = Path(path) if path else None
        self.pause = 0
        self.fail_first_read = False
        if self.path:
            control = load_checkpoint(self.path, schema_version=1)
            if not control or control.get('scope') != 'kwickpos_bounded_validation':
                raise KwickError('invalid_validation_control')
            pause = control.get('pause_after_acquisition_seconds', 0)
            fail = control.get('fail_first_read', False)
            if type(pause) is not int or not 0 <= pause <= 20 or type(fail) is not bool:
                raise KwickError('invalid_validation_control')
            self.pause, self.fail_first_read = pause, fail

    def before_read(self):
        if self.fail_first_read:
            self.fail_first_read = False
            failure = requests.ConnectionError('Labelled local validation fault before source read')
            failure.validation_injected = True
            raise failure

    def acquired(self, reference):
        if self.pause:
            atomic_json(str(self.path) + '.ready.json', {'acquisition': reference})
            time.sleep(self.pause)
