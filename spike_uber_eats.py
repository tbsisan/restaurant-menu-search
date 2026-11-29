#!/usr/bin/env python3
"""Inspect Uber Eats using the shared official Camoufox REST service.

Start camoufox-rest --headful for a visible browser. Use --hold to leave
this script's tab open until Ctrl+C; otherwise capture evidence and close it.
"""
from __future__ import annotations

import argparse
import json
import sys
import threading
from pathlib import Path

import requests

sys.path.insert(0, str(Path(__file__).resolve().parent / 'external-data/scripts'))
from camoufox_rest_client import CamoufoxRestClient
from scrape_ubereats_menu import close_known_modals, save_evidence


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--headful', action='store_true', help='Require an already-headed REST service')
    parser.add_argument('--lat', type=float, default=42.3314)
    parser.add_argument('--lon', type=float, default=-83.0458)
    parser.add_argument('--url', default='https://www.ubereats.com')
    parser.add_argument('--server', default='http://localhost:9377')
    parser.add_argument('--user', default='ubereats-inspection-rest')
    parser.add_argument('--output-dir', type=Path, default=Path('artifacts/uber_eats_spike'))
    parser.add_argument('--hold', action='store_true', help='Keep the inspection tab open until Ctrl+C')
    args = parser.parse_args()
    client = CamoufoxRestClient(args.server, args.user)
    if not client.health():
        raise SystemExit('Start the official Camoufox REST service first (camoufox-rest --headful)')
    if args.headful:
        response = requests.get(args.server.rstrip('/') + '/health', timeout=5)
        response.raise_for_status()
        if response.json().get('headless') is not False:
            raise SystemExit('--headful requires camoufox-rest --headful')
    tab = client.open_tab(args.url, args.lat, args.lon, 'America/Detroit')
    notes = {'backend': 'official-camoufox', 'requested_url': args.url, 'status': 'failed'}
    try:
        client.wait(tab, timeout_ms=3000)
        close_known_modals(client, tab)
        args.output_dir.mkdir(parents=True, exist_ok=True)
        content = client.evaluate(tab, 'document.documentElement.outerHTML')
        (args.output_dir / 'page.html').write_text(content, encoding='utf-8')
        notes.update(status='captured', proxy_egress_verified=client.route_verified)
        save_evidence(client, tab, args.output_dir, notes)
        print(f'Evidence saved: {args.output_dir}')
        print(json.dumps(notes.get('page', {})))
        if args.hold:
            print('Inspection tab open. Press Ctrl+C to close.')
            threading.Event().wait()
    except KeyboardInterrupt:
        pass
    finally:
        client.close_tab(tab)


if __name__ == '__main__':
    main()
