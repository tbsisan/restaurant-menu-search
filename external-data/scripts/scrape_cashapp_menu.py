#!/usr/bin/env python3
"""Cash App Local bulk capture through official Camoufox REST.

The previous blocked DOM transport is preserved in legacy/scrape_cashapp_menu.py.
Run --help for the explicit pickup, route and source-evidence options.
"""
from cashapp_worker import main

if __name__ == '__main__':
    raise SystemExit(main())
