#!/usr/bin/env python3
"""Download Overture place points inside the exact saved OSM export bounds.

Run with .venv-overture/bin/python. All HTTP/S3 access requires the configured
proxy and a matching browser/client egress receipt. STAC failure never causes
a global metadata scan. The OSM restaurant directory is not modified.
"""
import contextlib
import datetime as dt
import hashlib
import io
import json
import os
from pathlib import Path
import sys
import urllib.parse
import urllib.request
import warnings
import xml.etree.ElementTree as ET

import overturemaps.core as core
import pyarrow.compute as pc
import pyarrow.dataset as ds
import pyarrow.fs as fs
import pyarrow.parquet as pq

from resolve_proxy_env import (DEFAULT_POOL, DEFAULT_PROFILE_MAP, DEFAULT_SECRETS,
                               load_export_file, resolve_profile)

ROOT = Path(__file__).resolve().parents[2]
AUDIT = ROOT / 'artifacts/overture-downriver-20261113'
PROFILE = 'restaurant-mi-detroit-687973-20260910'


def osm_bounds(path):
    for _, element in ET.iterparse(path, events=('start',)):
        if element.tag == 'bounds':
            b = element.attrib
            return tuple(float(b[k]) for k in ('minlon', 'minlat', 'maxlon', 'maxlat'))
        if element.tag in {'node', 'way', 'relation'}:
            break
    raise ValueError('OSM export has no explicit bounds; refusing to infer an area')


def regional_schema(schema):
    """A subset must not inherit the remote file's much larger GeoParquet bbox."""
    metadata = dict(schema.metadata or {})
    if b'geo' in metadata:
        geo = json.loads(metadata[b'geo'])
        for column in geo.get('columns', {}).values():
            column.pop('bbox', None)  # Optional metadata; row geometries/stats remain exact.
        metadata[b'geo'] = json.dumps(geo).encode()
    return schema.with_metadata(metadata)


def main():
    AUDIT.mkdir(parents=True, exist_ok=True)
    receipt = json.loads((AUDIT / 'egress.json').read_text())
    assert receipt['verified'] and receipt['browser_and_data_client_egress_match']
    assert receipt['route_id'] == PROFILE
    settings = resolve_profile(json.loads(DEFAULT_POOL.read_text()),
        json.loads(DEFAULT_PROFILE_MAP.read_text()), PROFILE, load_export_file(DEFAULT_SECRETS))
    assert settings['CAMOFOX_PROXY_SESSION_CODE'] == receipt['proxy_session']
    proxy = {k: settings['CAMOFOX_PROXY_' + k.upper()] for k in ('host', 'port', 'username', 'password')}
    proxy_uri = 'http://' + urllib.parse.quote(proxy['username'], safe='') + ':' + urllib.parse.quote(
        proxy['password'], safe='') + '@' + proxy['host'] + ':' + proxy['port']
    os.environ['NO_PROXY'] = os.environ['no_proxy'] = ''
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({'http': proxy_uri, 'https': proxy_uri}))

    @contextlib.contextmanager
    def open_metadata(url, *, accept=None, retries=None, **kwargs):
        if not url.startswith('https://stac.overturemaps.org/'):
            raise ValueError('Unexpected metadata host')
        request = urllib.request.Request(url, headers={'Accept': accept or '*/*'})
        with opener.open(request, timeout=45) as response:
            data = response.read(64 * 1024 * 1024 + 1)
        if len(data) > 64 * 1024 * 1024:
            raise ValueError('STAC metadata exceeds the bounded 64 MiB read')
        name = Path(urllib.parse.urlsplit(url).path).name
        (AUDIT / name).write_bytes(data)
        yield io.BytesIO(data)

    core.open_url = open_metadata
    warnings.simplefilter('error', core.StacIndexWarning)
    bbox = osm_bounds(ROOT / 'external-data/raw-untracked/downriver.xml')
    release = core.get_latest_release()
    files = core._get_files_from_stac('places', 'place', core._coerce_bbox(bbox), release)
    if files is None or not files or len(files) > 32:
        raise ValueError('STAC must identify between 1 and 32 intersecting files; no global scan')
    info = {'status': 'downloading', 'started_at': dt.datetime.now(dt.timezone.utc).isoformat(),
            'release': release, 'bbox_west_south_east_north': bbox,
            'boundary_source': 'external-data/raw-untracked/downriver.xml <bounds>',
            'route_id': PROFILE, 'proxy_session': receipt['proxy_session'],
            'egress_receipt': str((AUDIT / 'egress.json').relative_to(ROOT)),
            'stac_files': files, 'stac_file_count': len(files),
            'no_global_scan_fallback': True, 'connect_timeout_s': 15, 'request_timeout_s': 45}
    (AUDIT / 'download.json').write_text(json.dumps(info, indent=2) + '\n')
    print(json.dumps({'release': release, 'bbox': bbox, 'intersecting_files': len(files)}), flush=True)
    filesystem = fs.S3FileSystem(anonymous=True, region='us-west-2',
        connect_timeout=15, request_timeout=45,
        proxy_options={'scheme': 'http', 'host': proxy['host'], 'port': int(proxy['port']),
                       'username': proxy['username'], 'password': proxy['password']})
    dataset = ds.dataset(files, filesystem=filesystem, format='parquet')
    west, south, east, north = bbox
    mask = ((pc.field('bbox', 'xmin') >= west) & (pc.field('bbox', 'xmax') <= east)
            & (pc.field('bbox', 'ymin') >= south) & (pc.field('bbox', 'ymax') <= north))
    destination = ROOT / f'external-data/raw-untracked/overture/{release}/downriver-places.parquet'
    destination.parent.mkdir(parents=True, exist_ok=True)
    partial = destination.with_suffix('.parquet.partial')
    count = 0
    schema = regional_schema(dataset.schema)
    with pq.ParquetWriter(partial, schema, compression='zstd') as writer:
        for batch in dataset.to_batches(filter=mask, batch_size=1024, use_threads=False,
                                         batch_readahead=1, fragment_readahead=1):
            if batch.num_rows:
                writer.write_batch(batch.replace_schema_metadata(schema.metadata))
                count += batch.num_rows
                print(json.dumps({'downloaded_place_rows': count}), flush=True)
    assert count > 0, 'Empty result requires investigation'
    partial.replace(destination)
    info.update(status='complete', completed_at=dt.datetime.now(dt.timezone.utc).isoformat(),
                raw_places=count, output=str(destination.relative_to(ROOT)),
                output_sha256=hashlib.sha256(destination.read_bytes()).hexdigest(),
                output_bytes=destination.stat().st_size)
    (AUDIT / 'download.json').write_text(json.dumps(info, indent=2) + '\n')
    print(json.dumps({k: v for k, v in info.items() if k != 'stac_files'}), flush=True)


if __name__ == '__main__':
    try:
        main()
    except Exception as error:
        # Raw transport exceptions can contain proxy authentication strings.
        print(json.dumps({'status': 'stopped', 'error_type': type(error).__name__}), flush=True)
        sys.exit(1)
