"""Local listings and the candidate population for the branch-linkage experiment."""

from collections import Counter, defaultdict
import csv
from dataclasses import dataclass
import json
import math
from pathlib import Path
import re
from urllib.parse import urlsplit

from compare_overture_osm import ROOT, normalized, valid_phones
from restaurant_address_matching import parse_street
from restaurant_discovery_eligibility import canadian_address

DATA = ROOT / "external-data"
SOURCE_FILES = {
    "google": DATA / "derived-untracked/downriver-google-maps-food-businesses.jsonl",
    "foursquare": Path.home()
    / "Projects/land-ownership-viewer/external-data/raw-untracked/foursquare-os-places/2026-11-17/downriver-food-places.csv",
    "overture": DATA / "derived/downriver-overture-food-places.jsonl",
    "osm": ROOT / "artifacts/overture-discovery-screen-current/osm-comparison-pois.jsonl",
}
CHAINS = Path.home() / "Projects/outputs/michigan-restaurant-chains-20261201"
OUTPUT = ROOT / "artifacts/restaurant-branch-probabilities"
RADIUS_M = 500


def jsonlines(path):
    with path.open() as f:
        for line in f:
            yield json.loads(line)


def page_key(url):
    try:
        u = urlsplit(url or "")
        if u.scheme in ("https", "http") and u.hostname:
            host = u.hostname.lower().removeprefix("www.")
            path = u.path.rstrip("/")
            if not path and host in {"facebook.com", "instagram.com", "google.com", "linktr.ee"}:
                return ""
            return host + path + ("?" + u.query if u.query else "") + ("#" + u.fragment if u.fragment else "")
    except ValueError:
        pass
    return ""


@dataclass
class Listing:
    key: str
    source: str
    name: str
    street: str
    city: str
    lat: float
    lon: float
    phones: frozenset
    pages: frozenset
    brand: str = ""
    upstream_fsq: bool = False
    chain: str = ""
    food: bool = True

    def __post_init__(self):
        self.name_key = normalized(self.name)
        self.addr = parse_street(self.street, self.city)


def listings(source, path):
    def make(key, name, street, city, lat, lon, phones, urls, **kwargs):
        return Listing(
            source + ":" + str(key),
            source,
            name or "",
            street or "",
            city or "",
            float(lat),
            float(lon),
            frozenset(valid_phones(phones)),
            frozenset(filter(None, map(page_key, urls))),
            **kwargs,
        )

    if source == "foursquare":
        with path.open() as f:
            for r in csv.DictReader(f):
                if r["country"] == "US" and r["region"] in ("MI", "") and r["latitude"] and r["longitude"]:
                    yield make(
                        r["fsq_place_id"],
                        r["name"],
                        r["address"],
                        r["locality"],
                        r["latitude"],
                        r["longitude"],
                        [r["tel"]],
                        [r["website"]],
                    )
        return
    for r in jsonlines(path):
        if source == "osm":
            if canadian_address(city=r["city"]):
                continue
            yield make(
                r["type"] + "/" + r["id"],
                r["name"],
                r["street"],
                r["city"],
                r["lat"],
                r["lon"],
                r["phones"],
                r["websites"],
                food=r["food"],
            )
        elif source == "google":
            parts = (r.get("address") or "").split(",")
            city = next(
                (
                    parts[i - 1].strip()
                    for i, part in enumerate(parts)
                    if i >= 2 and re.match(r"^\s*(MI|Michigan)\b", part)
                ),
                "",
            )
            if r.get("point") and "canada" not in (r.get("address") or "").casefold():
                yield make(
                    r["listing_id"],
                    r["name"],
                    r.get("address") or r.get("sidebar_address"),
                    city,
                    *r["point"],
                    [r.get("phone")],
                    [r.get("website")],
                )
        else:
            p = r["properties"]
            a = (p.get("addresses") or [{}])[0]
            if a.get("country") not in (None, "US") or a.get("region") not in (None, "MI"):
                continue
            lon, lat = r["geometry"]["coordinates"]
            upstream = any(str(s["dataset"]).lower() == "foursquare" for s in p.get("sources", []))
            brand = ((p.get("brand") or {}).get("names") or {}).get("primary") or ""
            yield make(
                r["id"],
                p["names"]["primary"],
                a.get("freeform"),
                a.get("locality"),
                lat,
                lon,
                p.get("phones") or [],
                p.get("websites") or [],
                brand=brand,
                upstream_fsq=upstream,
            )


# Short brand forms actually used by local sources.
CHAIN_ALIASES = {
    "a and w": "A&W Restaurants",
    "dq": "Dairy Queen",
    "kkc": "Krispy Krunchy Chicken",
    "arbys": "Arby’s",
    "checkers": "Checkers and Rally’s",
    "rallys": "Checkers and Rally’s",
    "pf changs": "P.F. Chang’s",
    "bww": "Buffalo Wild Wings",
    "biggby": "BIGGBY Coffee",
    "bellacinos": "Bellacino's Pizza & Grinders",
    "dunkin": "Dunkin",
    "churchs chicken": "Church’s Texas Chicken",
    "aw restaurants": "A&W Restaurants",
    "tubbys": "Tubby's Sub Shops",
    "honeybaked ham": "The Honey Baked Ham Company",
}
# The source catalogs include national concessions and host stores outside the restaurant roster.
OTHER_CHAINS = (
    "7-Eleven",
    "Dollar Tree",
    "Kroger",
    "Sam's Club",
    "Holiday Inn",
    "Delta Sky Club",
    "Air Margaritaville",
    "Mrs. Field's",
    "Mrs. Fields",
    "Pretzelmaker",
    "Lids",
    "Speedway",
    "Speedy Cafe",
    "Mobil",
    "Sunoco",
    "Sheetz",
    "Walmart",
    "PappaRoti",
    "Gordon Biersch",
    "Plum Market",
    "Olga Kitchen",
    "Coffee Bean and Tea Leaf",
    "Max & Erma's",
    "Edible Arrangements",
    "Au Bon Pain",
    "Vino Volo",
    "Papa's Pizza",
    "Sam's Club Cafe",
)


def chain_aliases(directory):
    aliases = {}
    for file in sorted(directory.glob("*.csv")):
        with file.open(encoding="utf-8-sig") as f:
            for r in csv.DictReader(f):
                for part in r["Chain"].split("/"):
                    key = normalized(part)
                    if key:
                        aliases[key] = r["Chain"]
                        short = re.sub(
                            r" (restaurants?|pizza|coffee|grill and bar|mexican grill|subs|drive in)$",
                            "",
                            key,
                        )
                        if len(short) >= 3 and short not in {"the", "big", "black", "national"}:
                            aliases[short] = r["Chain"]
    if not aliases:
        raise ValueError(f"No chain names found under {directory}")
    return {**aliases, **CHAIN_ALIASES, **{normalized(name): name for name in OTHER_CHAINS}}


def mark_chains(records, directory):
    aliases = chain_aliases(directory)
    for r in records:
        tokens = r.name_key.split()
        # The local Denny's Gin Mill also appears as "Denny's Gin Mill Bar".
        # It can still qualify through its own repeated addresses below.
        if tokens[:3] == ["dennys", "gin", "mill"] and (not r.brand or normalized(r.brand) == "dennys"):
            r.chain = ""
            continue
        if r.brand:
            r.chain = "source brand: " + r.brand
            continue
        for width in range(min(len(tokens), 10), 0, -1):
            found = next(
                (
                    aliases[k]
                    for i in range(len(tokens) - width + 1)
                    if (k := " ".join(tokens[i : i + width])) in aliases
                ),
                None,
            )
            if found:
                r.chain = found
                break
    # Repeated branches missing from the restaurant roster include gas stations and stores.
    # Require three independently located, numbered sites in a single catalog.
    by_name = defaultdict(list)
    for r in records:
        if r.addr.number and r.addr.name:
            by_name[r.source, r.name_key].append(r)
    likely = set()
    for (_, name), rows in by_name.items():
        sites = []
        for r in rows:
            if all(
                (r.addr.number, r.addr.name) != (s.addr.number, s.addr.name) and metres(r, s) > 750
                for s in sites
            ):
                sites.append(r)
            if len(sites) >= 3:
                likely.add(name)
                break
    for r in records:
        if not r.chain and r.name_key in likely:
            r.chain = "repeated at distinct addresses: " + r.name_key


def load_catalogs(paths=SOURCE_FILES, chains=CHAINS):
    records = sorted(
        (
            r
            for source, path in paths.items()
            for r in listings(source, path)
            if r.name_key and math.isfinite(r.lat) and math.isfinite(r.lon)
        ),
        key=lambda r: r.key,
    )
    if len({r.key for r in records}) != len(records):
        raise ValueError("Duplicate IDs within an input catalog")
    mark_chains(records, chains)
    return records


def metres(a, b):
    return 111195 * math.hypot(a.lat - b.lat, (a.lon - b.lon) * math.cos(math.radians((a.lat + b.lat) / 2)))


def contact_counts(records, attr):
    return Counter((r.source, key) for r in records for key in getattr(r, attr))


def candidate_pairs(records):
    """Food neighbors within 500 m, or any shared exact name, phone, unique page or numbered street."""
    cells, keys = defaultdict(list), defaultdict(list)
    pages = contact_counts(records, "pages")
    for i, r in enumerate(records):
        cell = math.floor(r.lat * 100), math.floor(r.lon * 100)
        lookup = [
            ("name", r.name_key),
            *(("phone", n) for n in r.phones),
            *(("page", u) for u in r.pages if pages[r.source, u] == 1),
        ]
        if r.addr.number and r.addr.name:
            lookup.append(("address", r.addr.number, r.addr.name))
        other = {j for key in lookup for j in keys[key]}
        for x in range(cell[0] - 1, cell[0] + 2):
            for y in range(cell[1] - 1, cell[1] + 2):
                other.update(
                    j
                    for j in cells[(x, y)]
                    if r.food and records[j].food and metres(r, records[j]) <= RADIUS_M
                )
        for j in sorted(other):
            if records[j].source != r.source:
                yield j, i
        cells[cell].append(i)
        for key in lookup:
            keys[key].append(i)
