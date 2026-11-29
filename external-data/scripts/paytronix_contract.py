"""Paytronix Order Experience identity and pickup contract."""
from datetime import datetime
import re
from urllib.parse import urlsplit
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

SCHEMA = "paytronix_order_experience_tier_v1"
API_ORIGIN = "https://oxb.pxsweb.com"
ITEM_FIELDS = (
    "id", "name", "description", "category", "restaurant", "active", "is_sold_out",
    "tags", "tz", "can_order", "dates", "display_price", "one_click", "has_options",
    "sold_out_alternates", "available_combos", "images", "prices",
)
GROUP_FIELDS = ("id", "name", "pos_name", "complex", "quantities", "free_opts",
                "opt_credit", "min", "max", "multiselect", "o")
CHOICE_FIELDS = ("id", "name", "price", "is_default", "is_disabled", "cal", "o", "tags")


class PaytronixError(ValueError):
    """An explicit source, context, or contract failure."""


def identifier(value):
    if not isinstance(value, str) or not re.fullmatch(r"[0-9a-f]{24}", value):
        raise PaytronixError("unsupported_identifier")
    return value


def storefront(value):
    """Return canonical URL, brand slug and location ID from the observed family."""
    try:
        parts = urlsplit(value)
        host = re.fullmatch(r"([a-z0-9](?:[a-z0-9-]*[a-z0-9])?)\.orderexperience\.net",
                            parts.hostname or "")
        route = re.fullmatch(r"/([0-9a-f]{24})/menu(?:/[0-9a-f]{24})?/?", parts.path)
        if (parts.scheme != "https" or not host or not route or parts.port is not None
                or parts.username is not None or parts.password is not None):
            raise ValueError()
    except (AttributeError, TypeError, ValueError):
        raise PaytronixError("unsupported_storefront") from None
    return f"https://{parts.hostname}/{route[1]}/menu", host[1], route[1]


def timestamp(value):
    try:
        parsed = datetime.fromisoformat(value)
        if parsed.utcoffset() is None:
            raise ValueError()
        return parsed
    except (TypeError, ValueError):
        raise PaytronixError("invalid_observation_time") from None


def validate_context(context):
    if not isinstance(context, dict):
        raise PaytronixError("invalid_context")
    if context.get("schema") != SCHEMA:
        raise PaytronixError("unsupported_schema")
    if context.get("mode") != "pickup" or context.get("schedule") != "asap":
        raise PaytronixError("unsupported_fulfillment")
    url, brand, location = storefront(context.get("source_url"))
    if (context["source_url"], context.get("brand"), context.get("location_id")) != (url, brand, location):
        raise PaytronixError("context_identity_mismatch")
    if context.get("app_id") is not None:
        identifier(context["app_id"])
    if context.get("currency") != "USD":
        raise PaytronixError("unsupported_currency")
    try:
        ZoneInfo(context.get("timezone"))
    except (TypeError, ZoneInfoNotFoundError, ValueError):
        raise PaytronixError("unsupported_timezone") from None
    return context


def detail_key(context, item_id):
    """Keep identical names and distinct source item IDs independent."""
    validate_context(context)
    return f'{context["brand"]}/{context["location_id"]}/{identifier(item_id)}'


def endpoint(path, kind, identifier_value):
    identifier(identifier_value)
    suffix = {"catalog": f"/restaurants/{identifier_value}/menu/tier",
              "detail": f"/menuitems/{identifier_value}"}[kind]
    if path != API_ORIGIN + "/api/v1" + suffix:
        raise PaytronixError("response_identity_mismatch")
