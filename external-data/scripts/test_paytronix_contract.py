import json
from pathlib import Path

import pytest

from paytronix_contract import PaytronixError, SCHEMA, detail_key, storefront, validate_context

FIXTURE = Path(__file__).with_name("fixtures") / "paytronix"
NATIVE = json.loads((FIXTURE / "native.json").read_text())
URL, BRAND, LOCATION = storefront(NATIVE["storefront"])
CONTEXT = {
    "schema": SCHEMA, "source_url": URL, "brand": BRAND, "location_id": LOCATION,
    "app_id": NATIVE["app_id"], "currency": "USD", "timezone": "America/Detroit",
    "mode": "pickup", "schedule": "asap",
}


def test_location_scoped_detail_keys_preserve_surf_and_turf_distinction():
    assert validate_context(CONTEXT) == CONTEXT
    one, other = [detail_key(CONTEXT, item) for item in NATIVE["surf_item_ids"]]
    assert one != other
    assert one.startswith(f"captainjays/{LOCATION}/")


@pytest.mark.parametrize(("field", "value"), [
    ("mode", "delivery"), ("schedule", "scheduled"), ("schema", "unknown"),
    ("location_id", "0" * 24),
])
def test_unsupported_contexts_fail_explicitly(field, value):
    with pytest.raises(PaytronixError):
        validate_context({**CONTEXT, field: value})
