#!/usr/bin/env python3
"""Create source-preserving GeoJSONL/CSV food-place views from the local extract."""
import collections
import csv
import datetime as dt
import hashlib
import json
from pathlib import Path

import pyarrow.parquet as pq
import shapely
from shapely.geometry import mapping

ROOT = Path(__file__).resolve().parents[2]
AUDIT = ROOT / 'artifacts/overture-downriver-20261113'


def profiles(properties):
    hierarchy = set((properties.get('taxonomy') or {}).get('hierarchy') or [])
    restaurants = bool(hierarchy & {'restaurant', 'fast_food_restaurant'})
    food_places = 'food_and_drink' in hierarchy or (
        {'food_and_beverage_store', 'seafood_market'} <= hierarchy)
    return restaurants, food_places


def inside(geometry, bounds):
    west, south, east, north = bounds
    return (geometry.geom_type == 'Point' and not geometry.is_empty
            and west <= geometry.x <= east and south <= geometry.y <= north)


def feature(row):
    geometry = shapely.from_wkb(row['geometry'])
    return {'type': 'Feature', 'id': row['id'], 'geometry': mapping(geometry),
            'properties': {k: v for k, v in row.items() if k != 'geometry'}}


def json_default(value):
    if hasattr(value, 'isoformat'):
        return value.isoformat()
    raise TypeError(type(value).__name__)


def main():
    download = json.loads((AUDIT / 'download.json').read_text())
    assert download['status'] == 'complete'
    raw = ROOT / download['output']
    assert hashlib.sha256(raw.read_bytes()).hexdigest() == download['output_sha256']
    rows = pq.read_table(raw).to_pylist()
    ids = [r['id'] for r in rows]
    assert len(ids) == len(set(ids)) == download['raw_places']
    assert all(inside(shapely.from_wkb(r['geometry']), download['bbox_west_south_east_north']) for r in rows)
    output = ROOT / 'external-data/derived'
    output.mkdir(parents=True, exist_ok=True)
    sets = {'restaurants': [r for r in rows if profiles(r)[0]],
            'food-places': [r for r in rows if profiles(r)[1]]}
    assert {r['id'] for r in sets['restaurants']} <= {r['id'] for r in sets['food-places']}
    exports = {}
    for label, subset in sets.items():
        stem = output / ('downriver-overture-' + label)
        features = [feature(r) for r in sorted(subset, key=lambda r: r['id'])]
        path = stem.with_suffix('.jsonl')
        path.write_text(''.join(json.dumps(f, ensure_ascii=False, default=json_default) + '\n' for f in features))
        assert path.stat().st_size < 10 * 1024 * 1024, 'Move larger derived output to derived-untracked'
        csv_path = stem.with_suffix('.csv')
        fields = ['id', 'name', 'longitude', 'latitude', 'category', 'category_hierarchy',
                  'address', 'city', 'region', 'postcode', 'country', 'operating_status',
                  'confidence', 'phones', 'websites', 'source_providers', 'release']
        with csv_path.open('w', newline='') as stream:
            writer = csv.DictWriter(stream, fieldnames=fields)
            writer.writeheader()
            for f in features:
                p = f['properties']; address = (p.get('addresses') or [{}])[0]
                writer.writerow({'id': f['id'], 'name': (p.get('names') or {}).get('primary', ''),
                    'longitude': f['geometry']['coordinates'][0], 'latitude': f['geometry']['coordinates'][1],
                    'category': (p.get('taxonomy') or {}).get('primary', ''),
                    'category_hierarchy': ' > '.join((p.get('taxonomy') or {}).get('hierarchy') or []),
                    'address': address.get('freeform', ''), 'city': address.get('locality', ''),
                    'region': address.get('region', ''), 'postcode': address.get('postcode', ''),
                    'country': address.get('country', ''), 'operating_status': p.get('operating_status'),
                    'confidence': p.get('confidence'), 'phones': '; '.join(p.get('phones') or []),
                    'websites': '; '.join(p.get('websites') or []),
                    'source_providers': '; '.join(sorted({s.get('dataset', '') for s in p.get('sources') or []})),
                    'release': download['release']})
        exports[label] = {'count': len(subset),
            'operating_status_counts': dict(collections.Counter(r.get('operating_status') or 'unspecified' for r in subset)),
            'primary_category_counts': dict(collections.Counter((r.get('taxonomy') or {}).get('primary') for r in subset)),
            'outputs': [{'path': str(p.relative_to(ROOT)), 'sha256': hashlib.sha256(p.read_bytes()).hexdigest(),
                         'bytes': p.stat().st_size} for p in (path, csv_path)]}
    metadata = {'status': 'complete', 'generated_at': dt.datetime.now(dt.timezone.utc).isoformat(),
        'release': download['release'], 'bbox_west_south_east_north': download['bbox_west_south_east_north'],
        'boundary_source': download['boundary_source'], 'raw_extract': download['output'],
        'raw_extract_sha256': download['output_sha256'], 'raw_places': len(rows),
        'jsonl_format': 'One GeoJSON Feature per line; all native properties retained',
        'profiles': {'restaurants': 'Primary hierarchy contains restaurant or fast_food_restaurant',
                     'food-places': 'Primary hierarchy contains food_and_drink, plus seafood_market food stores'},
        'filtering': 'No brand, operating-status, name, or confidence exclusions. Primary taxonomy hierarchy used; alternate categories retained without expanding selection.',
        'food_and_drink_records': sum('food_and_drink' in ((r.get('taxonomy') or {}).get('hierarchy') or []) for r in sets['food-places']),
        'extra_seafood_markets': sum('food_and_drink' not in ((r.get('taxonomy') or {}).get('hierarchy') or []) for r in sets['food-places']),
        'osm_directory_modified': False, 'exports': exports,
        'source_documentation': ['https://docs.overturemaps.org/guides/places/',
            'https://docs.overturemaps.org/getting-data/overturemaps-py/', 'https://docs.overturemaps.org/attribution/']}
    (output / 'downriver-overture-extraction.json').write_text(json.dumps(metadata, indent=2) + '\n')
    (AUDIT / 'validation.json').write_text(json.dumps({'status': 'passed', 'all_points_within_exact_osm_bounds': True,
        'unique_raw_place_ids': len(ids), 'restaurant_subset_of_food_places': True,
        'raw_hash_verified': True, 'metadata': str((output / 'downriver-overture-extraction.json').relative_to(ROOT))}, indent=2) + '\n')
    print(json.dumps({'release': download['release'], 'counts': {k: v['count'] for k, v in exports.items()},
                      'statuses': {k: v['operating_status_counts'] for k, v in exports.items()}}))


if __name__ == '__main__':
    main()
