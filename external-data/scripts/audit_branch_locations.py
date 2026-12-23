# /// script
# requires-python = ">=3.10"
# dependencies = ["ijson", "shapely>=2"]
# ///
"""Compare saved catalog pins with Wayne County parcel footprints and list other names at each address."""

import argparse
from collections import defaultdict
import csv
import json
import math
from pathlib import Path
import re

import ijson
from shapely.affinity import scale
from shapely.geometry import Point, shape

from branch_probability_data import DATA, load_catalogs, metres
from restaurant_address_matching import parse_street

PARCEL_DIR = Path.home() / "Projects/land-ownership-viewer/external-data/raw-untracked/parcels"
REVIEWS = DATA / "branch-matching/exact-name-pair-review.csv"


def city_slug(city):
    return re.sub(r"[^a-z0-9]+", "-", city.casefold()).strip("-")


def site_key(record):
    return city_slug(record.city), record.addr.number, record.addr.name


def compatible_street(a, b):
    # County parcels frequently omit suffixes and direction. Explicit contradictions still matter.
    return all(not x or not y or x == y for x, y in (
        (a.street_type, b.street_type), (a.direction, b.direction)
    ))


def read_parcels(directory, wanted):
    if not directory.is_dir():
        raise ValueError(f"Parcel directory is missing: {directory}")
    cities = defaultdict(set)
    for city, number, name in wanted:
        if city and number and name:
            cities[city].add(number)
    parcels = defaultdict(list)
    files = {}
    for city, numbers in cities.items():
        # Files use ISO snapshot dates. Read the latest available for this municipality only.
        path = max(directory.glob(f"{city}-????-??-??.geojson"), default=None)
        if path is None:
            continue
        files[city] = path.name
        with path.open("rb") as stream:
            for feature in ijson.items(stream, "features.item", use_float=True):
                props = feature["properties"]
                street = (props.get("Address") or "").strip()
                if not street or street.split(maxsplit=1)[0].casefold() not in numbers:
                    continue
                address = parse_street(street)
                key = (city_slug(props.get("Muni") or ""), address.number, address.name)
                if key not in wanted or key[0] != city or not feature.get("geometry"):
                    continue
                geom = shape(feature["geometry"])
                if geom.geom_type in ("Polygon", "MultiPolygon") and not geom.is_empty and geom.is_valid:
                    parcels[key].append((str(props["pnum"]), address, geom))
    return files, parcels


def parcel_distance(pin, parcels):
    if not parcels:
        return None
    # Local equirectangular metres. Distance to the footprint is zero anywhere inside.
    point = Point(pin.lon, pin.lat)
    x = 111195 * math.cos(math.radians(pin.lat))
    return round(min(
        scale(geom, xfact=x, yfact=111195, origin=point).distance(point)
        for _, _, geom in parcels
    ), 1)


def address_evidence(record, other, files, parcels, occupants):
    key = site_key(record)
    city, number, street = key
    matched = [p for p in parcels.get(key, ()) if compatible_street(record.addr, p[1])]
    if not (number and street):
        status = "no numbered street"
    elif city not in files:
        status = "municipal parcel snapshot unavailable"
    elif not matched:
        status = "no matching parcel address"
    else:
        status = "matched parcel address"
    return dict(
        id=record.key, name=record.name, address=record.street, city=record.city,
        pin=[record.lat, record.lon], parcel_status=status, parcel_file=files.get(city),
        parcel_ids=sorted(p[0] for p in matched),
        own_pin_to_parcel_m=parcel_distance(record, matched),
        other_pin_to_parcel_m=parcel_distance(other, matched),
        other_listings_at_address=[
            dict(id=r.key, name=r.name, address=r.street, unit=r.addr.unit or None,
                 pin_to_parcel_m=parcel_distance(r, [p for p in matched if compatible_street(r.addr, p[1])]))
            for r in occupants.get(key, ()) if r.name_key not in {record.name_key, other.name_key}
            and compatible_street(record.addr, r.addr)
        ] if all(key) else [],
    )


def audit(records, pairs, directory):
    by_id = {r.key: r for r in records}
    wanted = {site_key(by_id[k]) for pair in pairs for k in pair}
    files, parcels = read_parcels(directory, wanted)
    occupants = defaultdict(list)
    for r in records:
        key = site_key(r)
        if key in wanted and all(key):
            occupants[key].append(r)
    for left, right in pairs:
        a, b = by_id[left], by_id[right]
        yield dict(pin_gap_m=round(metres(a, b), 1),
                   left=address_evidence(a, b, files, parcels, occupants),
                   right=address_evidence(b, a, files, parcels, occupants))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--pair", nargs=2, action="append", metavar=("LEFT_ID", "RIGHT_ID"),
                        help="Repeat to inspect more pairs. Defaults to the distant reviewed pairs.")
    parser.add_argument("--parcel-dir", type=Path, default=PARCEL_DIR)
    args = parser.parse_args()
    pairs = args.pair
    if not pairs:
        with REVIEWS.open() as f:
            pairs = [(r["left_id"], r["right_id"]) for r in csv.DictReader(f)
                     if r["review_group"] == "distant_review"]
    for result in audit(load_catalogs(), pairs, args.parcel_dir):
        print(json.dumps(result, ensure_ascii=False))
