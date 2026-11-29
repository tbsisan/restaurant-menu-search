# Retired SpotOn reference scripts

The old `scrape_spoton_menu.py` was preserved as
`scrape_spoton_menu_camofox.py` before its replacement in step 3. Its companion
card/name-based parser is preserved as `parse_spoton_card_capture.py`.
Their old browser APIs, DOM collection and unsupported routing are historical
reference material. They are not supported current capture entry points.

Use `../scrape_spoton_menu.py` with shared official Camoufox REST and a configured
verified datacenter route. `../parse_spoton_menu.py` validates and exports the
current normalized worker format, including recursive options and source flags.
Current implementation notes: `../../menu-scraping/spoton-worker-step3-20261116.md`.
