import json

import pytest

pytest.importorskip("ijson")
pytest.importorskip("shapely")
from audit_branch_locations import audit
from branch_probability_data import Listing


def record(key, street, lon, name="Bagel Shop", city="Dearborn"):
    return Listing(key, key.split(":")[0], name, street, city, 42.30, lon, frozenset(), frozenset())


def test_historical_pin_against_address_and_named_occupants(tmp_path):
    def parcel(parcel_id, street, lon):
        ring = [[lon - .001, 42.299], [lon + .001, 42.299], [lon + .001, 42.301],
                [lon - .001, 42.301], [lon - .001, 42.299]]
        return dict(type="Feature", properties=dict(Address=street, Muni="Dearborn", pnum=parcel_id),
                    geometry=dict(type="Polygon", coordinates=[ring]))

    features = [parcel("west", "123 W Main", -83.26), parcel("west-2", "123 W Main", -83.27),
                parcel("east", "123 E Main", -83.22), parcel("other", "345 W Main", -83.25)]
    (tmp_path / "dearborn-2026-10-08.geojson").write_text(json.dumps(dict(features=features)))
    a = record("foursquare:1", "123 W Main St", -83.22)
    b = record("google:1", "123 W Main St", -83.27)
    cotenant = record("overture:2", "123 W Main St Ste B", -83.26, "Other Cafe")
    across = record("overture:3", "123 E Main St", -83.22, "Another Shop")
    street_only = record("foursquare:4", "Main", -83.22)
    elsewhere = record("osm:5", "123 W Main St", -83.22, city="Detroit")
    absent = record("osm:6", "222 W Main St", -83.22)
    rows = list(audit([a, b, cotenant, across, street_only, elsewhere, absent],
                      [(a.key, b.key), (street_only.key, b.key), (elsewhere.key, absent.key)], tmp_path))
    left, right = rows[0]["left"], rows[0]["right"]
    assert left["parcel_ids"] == ["west", "west-2"]
    assert left["own_pin_to_parcel_m"] > 3000
    assert left["other_pin_to_parcel_m"] == right["own_pin_to_parcel_m"] == 0
    assert left["other_listings_at_address"] == [
        dict(id=cotenant.key, name=cotenant.name, address=cotenant.street, unit="b", pin_to_parcel_m=0)
    ]
    assert rows[1]["left"]["parcel_status"] == "no numbered street"
    assert rows[1]["left"]["own_pin_to_parcel_m"] is None
    assert rows[1]["right"]["other_pin_to_parcel_m"] > 3000
    assert rows[2]["left"]["parcel_status"] == "municipal parcel snapshot unavailable"
    assert rows[2]["right"]["parcel_status"] == "no matching parcel address"
