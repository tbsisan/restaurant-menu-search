"""Plan two complete, offset passes over a region in zoom-16 map pixels."""
from __future__ import annotations

from dataclasses import asdict, dataclass, replace
import hashlib
import json
import math
import random

ZOOM = 16
SUPPORTED_ZOOMS = (15, 16, 17, 18)
WORLD = 256 * 2**ZOOM
WINDOW = (1197, 711)
# The visible Google Maps surface begins at x ~= 490 with its results open.
VISIBLE = (707, 711)
CENTER_TOLERANCE = 17
JITTER = 6
EDGE_MARGIN = CENTER_TOLERANCE + JITTER + 2
BATCH_SIZE_RANGE = (5, 15)


def view_scale(zoom):
    """Zoom-16 reference pixels per viewport pixel at the given zoom."""
    return 2**(ZOOM - zoom)


def project(lat, lon):
    return ((lon + 180) * WORLD / 360,
            (1 - math.asinh(math.tan(math.radians(lat))) / math.pi) * WORLD / 2)


def coordinates(x, y):
    return (math.degrees(math.atan(math.sinh(math.pi * (1 - 2 * y / WORLD)))),
            x * 360 / WORLD - 180)


def geographic_box(rect):
    left, top, right, bottom = rect
    north, west = coordinates(left, top)
    south, east = coordinates(right, bottom)
    return [west, south, east, north]


def contains(rect, inner, tolerance=0):
    left, top, right, bottom = rect
    a, b, c, d = inner
    return left - tolerance <= a and top - tolerance <= b and right + tolerance >= c and bottom + tolerance >= d


@dataclass(frozen=True)
class Cell:
    key: str
    center: tuple[float, float]
    core: tuple[float, float, float, float]


@dataclass(frozen=True)
class Shard:
    key: str
    cells: tuple[Cell, ...]
    city: str = 'Downriver'

    @property
    def name(self):
        return self.key


def batch_sizes(total, fixed, rng):
    if fixed is not None:
        for start in range(0,total,fixed):
            yield min(fixed,total-start)
        return
    minimum, maximum = BATCH_SIZE_RANGE
    while total > maximum:
        # Keep enough areas for a final batch inside the requested range.
        size = rng.randint(minimum,min(maximum,total-minimum))
        yield size
        total -= size
    if total:
        yield total


def plan(bounds, *, seed, cells_per_job=None, zoom=ZOOM, passes=2):
    west, south, east, north = bounds
    if not (-180 <= west < east <= 180 and -85 <= south < north <= 85):
        raise ValueError('Expected non-crossing WGS84 bounds in west, south, east, north order')
    left, top = project(north, west)
    right, bottom = project(south, east)
    scale = view_scale(zoom)
    width, height = (size * scale for size in VISIBLE)
    margin, jitter = EDGE_MARGIN * scale, JITTER * scale
    step_x, step_y = width - 2 * margin, height - 2 * margin
    rng = random.Random(seed)
    batch_rng = random.Random(f'{seed}:batch-sizes')
    shards = []
    for pass_no, (offset_x, offset_y) in enumerate(((0, 0), (.48 * width, .13 * height))[:passes], 1):
        start_x, start_y = left - offset_x, top - offset_y
        cols = math.ceil((right - start_x) / step_x)
        rows = math.ceil((bottom - start_y) / step_y)
        ordered = []
        for row in range(rows):
            columns = range(cols) if row % 2 == 0 else range(cols - 1, -1, -1)
            for col in columns:
                x, y = start_x + col * step_x, start_y + row * step_y
                core = max(x, left), max(y, top), min(x + step_x, right), min(y + step_y, bottom)
                if core[0] >= core[2] or core[1] >= core[3]:
                    continue
                center = (x + step_x / 2 + rng.uniform(-jitter, jitter),
                          y + step_y / 2 + rng.uniform(-jitter, jitter))
                ordered.append(Cell(f'p{pass_no}-r{row:03}-c{col:03}', center, core))
        start = 0
        for index, size in enumerate(batch_sizes(len(ordered),cells_per_job,batch_rng)):
            shards.append(Shard(f'p{pass_no}-j{index:03}',tuple(ordered[start:start+size])))
            start += size
    return shards


def pilot(shards, point):
    """Choose two nearby strips with two adjacent areas each."""
    x, y = project(*point)
    selected = []
    for prefix in ('p1-', 'p2-'):
        choices = [(shard, i) for shard in shards if shard.key.startswith(prefix)
                   for i in range(len(shard.cells) - 1)]
        shard, index = min(choices, key=lambda choice:
                           math.dist(choice[0].cells[choice[1]].center, (x, y)))
        selected.append(Shard(shard.key, shard.cells[index:index + 2]))
    return selected


def manifest(bounds, shards, seed, *, zoom=ZOOM):
    return {'schema_version': 1, 'zoom': zoom, 'bounds': list(bounds),
            'window_css_px': list(WINDOW), 'visible_css_px': list(VISIBLE), 'seed': seed,
            'shards': [asdict(shard) for shard in shards]}


def identifier(document):
    return hashlib.sha256(json.dumps(document, sort_keys=True).encode()).hexdigest()[:16]


def read_shards(document):
    if document.get('schema_version') != 1 or document.get('zoom') not in SUPPORTED_ZOOMS:
        raise ValueError('Unsupported Google Maps sweep manifest')
    return [Shard(row['key'], tuple(Cell(c['key'], tuple(c['center']), tuple(c['core']))
                                    for c in row['cells'])) for row in document['shards']]


def split_shards(shards, limit):
    """Split worker assignments while keeping the saved area identities."""
    if limit is None:
        return shards
    result = []
    for shard in shards:
        if len(shard.cells) <= limit:
            result.append(shard)
            continue
        for start in range(0, len(shard.cells), limit):
            result.append(replace(shard, key=f'{shard.key}-split{limit}-{start}',
                                  cells=shard.cells[start:start + limit]))
    return result
