"""Read food and drink mini-pins from Maps' browser renderer and store hover details."""
from __future__ import annotations

from base64 import b64decode
from binascii import Error as Base64Error
from dataclasses import dataclass
import math
from pathlib import Path
import re
import struct
import time
from urllib.parse import unquote, urlsplit

from google_maps_sweep_metadata import LISTING_KEY, place_from_preview
from menu_capture_storage import CaptureLockedError, CheckpointError, atomic_json, capture_lock, load_checkpoint
from menu_harvest_orchestrator_core import iso

MAX_FRAME_BYTES = 2 * 1024 * 1024
PIN_MIN_SETTLE_SECONDS = 4.3
PIN_MAX_SETTLE_SECONDS = 10.0
PIN_QUIET_SECONDS = 1.0
PIN_POLL_SECONDS = .5
PREVIEW_TIMEOUT_MS = 3500
RECENT_PREVIEWS_LIMIT = 64
OBSERVER_ADDON = Path(__file__).with_name('maps_pin_observer')
# Observed tint of the circular background layer, in the renderer's BGR format.
ORANGE_TINT = bytes.fromhex('2681ff00')
PINLET = re.compile(r'/modern_pinlet/([a-z_]+)_pinlet(?:_v\d+)?-\d+-[a-z]+\.png(?:&|$)')

READ_FRAME = """() => {
  document.dispatchEvent(new Event('maps-sweep-pin-frame'));
  const root = document.documentElement;
  const frame = root.getAttribute('data-maps-sweep-pin-frame');
  root.removeAttribute('data-maps-sweep-pin-frame');
  return frame;
}"""
READ_SCALED_FRAME = '() => ({encoded: ('+READ_FRAME+')(), ratio: devicePixelRatio})'
CAN_HOVER = """([x,y]) => !!document.elementFromPoint(x,y)
  ?.closest('[role="application"][aria-label^="Map"] canvas')"""
PICK_HOVER_POINT = """([x,y]) => {
  for (const [dx,dy] of [[0,0],[0,5],[0,9],[5,0],[-5,0],[8,0],[-8,0],[0,-7],
                         [5,5],[-5,5],[5,-5],[-5,-5]]) {
    const point=[x+dx,y+dy];
    if (document.elementFromPoint(...point)?.closest('[role="application"][aria-label^="Map"] canvas')) {
      return point;
    }
  }
  return null;
}"""

@dataclass(frozen=True)
class FoodPin:
    key: str
    name: str
    icon: str
    point: tuple[float, float]
    cursor: tuple[float, float]

    def card(self):
        cid = int(self.key.split(':')[1],16)
        return {'key':self.key,'name':self.name,'point':list(self.point),'text':[],
                'url':f'https://www.google.com/maps?cid={cid}',
                'pin_icon':self.icon,'discovery_sources':['map_pin']}


def varint(data, offset):
    number = 0
    for shift in range(0,70,7):
        byte = data[offset]
        offset += 1
        number |= (byte & 127) << shift
        if byte < 128:
            return number, offset
    raise ValueError('invalid renderer varint')


def fields(data):
    """Read protobuf wire values without interpreting unrelated renderer fields."""
    result, offset = {}, 0
    while offset < len(data):
        tag, offset = varint(data,offset)
        number, wire = tag >> 3, tag & 7
        if not number:
            raise ValueError('invalid renderer field')
        if wire == 0:
            value, offset = varint(data,offset)
        else:
            if wire == 2:
                size, offset = varint(data,offset)
            elif wire in (1,5):
                size = 8 if wire == 1 else 4
            else:
                raise ValueError('unsupported renderer wire type')
            value = data[offset:offset+size]
            offset += size
            if offset > len(data):
                raise ValueError('truncated renderer field')
        result.setdefault(number,[]).append(value)
    return result


def field(data, *path):
    for number in path:
        data = fields(data)[number][0]
    return data


def pair(data, wire_format):
    return tuple(struct.unpack(wire_format,field(data,i))[0] for i in (1,2))


def food_pin(record, *, device_pixel_ratio=None):
    marker = field(record,1)
    key = field(marker,25000019,20,1,1).decode().lower()
    if not LISTING_KEY.fullmatch(key):
        return None
    name = field(marker,25000004,1,2).decode().strip()
    if not name or name.isdecimal():
        return None
    render = field(record,10000,1)
    components = [fields(value) for value in fields(render).get(4,())]
    for component in components:
        if 4 not in component:
            continue
        layers = [fields(layer) for layer in fields(component[4][0]).get(1,())]
        assets = [(field(layer[1][0],1).decode(),layer.get(3,[None])[0]) for layer in layers]
        if not any('forage_window' in asset and tint == ORANGE_TINT for asset,tint in assets):
            continue
        icon = next((match[1] for asset,_ in assets if (match := PINLET.search(asset))),'unknown')
        geometry = fields(field(marker,25000048))
        point = pair(geometry[13][0],'<d')
        if not -90 <= point[0] <= 90 or not -180 <= point[1] <= 180:
            return None
        # The renderer gives the label group's screen rectangle and each
        # component's rectangle relative to its anchor. Recover the icon center.
        screen = pair(field(render,10,1),'<f')
        if device_pixel_ratio and device_pixel_ratio > 0 and math.isfinite(device_pixel_ratio) and geometry.get(6):
            try:
                position = pair(field(geometry[6][0],1),'<f')
                if all(math.isfinite(value) for value in position):
                    # This map rectangle is in device pixels. The render
                    # group's separate CSS rectangle can lag a camera change.
                    screen = tuple(value/device_pixel_ratio for value in position)
            except (IndexError,KeyError,TypeError,ValueError,struct.error):
                pass
        origins = [pair(field(part[2][0],1),'<f') for part in components if 2 in part]
        origin = pair(field(component[2][0],1),'<f')
        size = pair(field(component[2][0],2),'<f')
        cursor = tuple(screen[i] - min(p[i] for p in origins) + origin[i] + size[i]/2
                       for i in range(2))
        if all(math.isfinite(value) for value in cursor):
            return FoodPin(key,name,icon,point,cursor)
    return None


def food_pins(frame, *, device_pixel_ratio=None):
    if len(frame) > MAX_FRAME_BYTES:
        return None
    try:
        records = fields(field(frame,42))
    except (IndexError,KeyError,TypeError,ValueError):
        return None
    pins = {}
    for record in records.get(2,()):
        try:
            pin = food_pin(record,device_pixel_ratio=device_pixel_ratio)
        except (IndexError,KeyError,TypeError,ValueError,struct.error):
            continue
        if pin:
            pins[pin.key] = pin
    return list(pins.values())


def preview_key(url):
    parsed = urlsplit(url)
    if parsed.hostname == 'www.google.com' and parsed.path == '/maps/preview/place':
        match = LISTING_KEY.search(unquote(parsed.query))
        if match:
            return match[0].lower()
    return None


def hover_receipt_path(store, key):
    return Path(store)/f'{key.replace(":","-")}.json'


def read_hover(path, key):
    receipt = load_checkpoint(path,schema_version=1,fields={'captured_at':str,'place':dict})
    if receipt is None:
        return None
    place = receipt['place']
    if place.get('key') != key or not place.get('name') or not isinstance(place.get('point'),list):
        raise ValueError(f'Invalid pin hover identity at {path}')
    return receipt


class PinHovers:
    def __init__(self, page, store):
        self.page, self.store = page, store
        self.previews = {}
        page.on('requestfinished',self.on_preview)

    def on_preview(self, request):
        if key := preview_key(request.url):
            self.previews.pop(key,None)
            self.previews[key] = request
            if len(self.previews) > RECENT_PREVIEWS_LIMIT:
                del self.previews[next(iter(self.previews))]

    def loaded_pins(self):
        frame = self.page.evaluate(READ_SCALED_FRAME)
        encoded = frame['encoded']
        if not encoded:
            return None
        try:
            return food_pins(b64decode(encoded,validate=True),device_pixel_ratio=frame['ratio'])
        except (Base64Error,ValueError):
            return None

    def visible_pins(self, state):
        pins = self.loaded_pins()
        surface, left = state['map'], state['visibleLeft']
        if pins is None or surface is None or left is None:
            return None
        return [pin for pin in pins
                if left < pin.cursor[0] < surface['right']
                and surface['top'] < pin.cursor[1] < surface['bottom']]

    def settled_visible_pins(self, state):
        return self._settled(lambda:self.visible_pins(state),PIN_MIN_SETTLE_SECONDS)

    def _settled(self, read_pins, minimum):
        started = time.monotonic()
        previous, quiet_since = None, started
        maximum = max(PIN_MAX_SETTLE_SECONDS,minimum+2)
        self.page.wait_for_timeout((minimum-PIN_QUIET_SECONDS)*1000)
        while True:
            pins = read_pins()
            now = time.monotonic()
            signature = None if pins is None else tuple(sorted(
                (pin.key,pin.icon,round(pin.cursor[0]),round(pin.cursor[1])) for pin in pins
            ))
            if signature != previous:
                previous, quiet_since = signature, now
            elapsed = now-started
            if signature is not None and elapsed >= minimum and now-quiet_since >= PIN_QUIET_SECONDS:
                return pins, True, elapsed
            if elapsed >= maximum:
                return pins, False, elapsed
            self.page.wait_for_timeout(min(PIN_POLL_SECONDS,maximum-elapsed)*1000)

    def observe_loaded(self, minimum, watch_seconds):
        initial, settled, elapsed = self._settled(self.loaded_pins,minimum)
        seen = {pin.key:pin for pin in initial or ()}
        latest = initial
        until = time.monotonic()+watch_seconds
        while (remaining := until-time.monotonic()) > 0:
            self.page.wait_for_timeout(min(PIN_POLL_SECONDS,remaining)*1000)
            latest = self.loaded_pins()
            seen.update((pin.key,pin) for pin in latest or ())
        return seen, latest, settled, elapsed, len(seen)-len(initial or ())

    def preview(self, pin, pane):
        from playwright.sync_api import Error as PlaywrightError, TimeoutError as PlaywrightTimeout

        request = self.previews.get(pin.key)
        if request is None:
            target = self.page.evaluate(PICK_HOVER_POINT,pin.cursor)
            if not target and pane:
                self.page.mouse.move(pane['left']+pane['width']/2,pane['top']+8)
                self.page.wait_for_timeout(350)
                target = self.page.evaluate(PICK_HOVER_POINT,pin.cursor)
            if not target:
                return None
            self.page.mouse.move(*target)
            request = self.previews.get(pin.key)
            if request is None:
                try:
                    request = self.page.wait_for_event('requestfinished',
                        predicate=lambda req:preview_key(req.url) == pin.key,
                        timeout=PREVIEW_TIMEOUT_MS)
                except PlaywrightTimeout:
                    return None
        try:
            response = request.response()
            place = place_from_preview(response.body(),pin.key) if response and response.ok else None
        except PlaywrightError:
            place = None
        if place is None:
            self.previews.pop(pin.key,None)
        return place

    def capture(self, pin, pane, *, allow_hover=True):
        path = hover_receipt_path(self.store,pin.key)
        try:
            saved = read_hover(path,pin.key)
            if saved:
                return 'reused',saved
            if not allow_hover:
                return 'loaded_only',None
            with capture_lock(path.with_suffix('.lock')):
                saved = read_hover(path,pin.key)
                if saved:
                    return 'reused',saved
                place = self.preview(pin,pane)
                if place is None:
                    return 'unverified',None
                saved = {'schema_version':1,'captured_at':iso(),
                         'source':'/maps/preview/place','place':place}
                atomic_json(path,saved)
                return 'captured',saved
        except CaptureLockedError:
            return 'in_use',None
        except (CheckpointError,ValueError):
            return 'invalid_receipt',None
