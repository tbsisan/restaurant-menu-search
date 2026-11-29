"""Capture identity and scope for the observed Five Star ActiveMenus storefront."""
from dataclasses import dataclass
from datetime import datetime
import re
from urllib.parse import urlsplit

SCHEMA = "activemenus_fvstar_v1"
VENDOR = "fvstar"
ORIGIN = "https://www.fivestar.express"
API_PATH = "/rest_api/lightning/v1/"


class SourceError(ValueError):
    def __init__(self, code, *, status=None):
        self.code = code
        self.status = status
        super().__init__(code)


def identifier(value):
    if type(value) not in (str, int) or not re.fullmatch(r"[1-9][0-9]*", str(value)):
        raise SourceError("unsupported_identifier")
    return str(value)


@dataclass(frozen=True)
class Storefront:
    restaurant_id: str

    @property
    def url(self):
        return f"{ORIGIN}/glue/express/{self.restaurant_id}?pickup=true"


def storefront(url):
    try:
        parsed = urlsplit(url)
        match = re.fullmatch(r"/glue/express/([1-9][0-9]*)/?", parsed.path)
        if parsed.scheme == "https" and parsed.netloc in ("fivestar.express", "www.fivestar.express") and match:
            return Storefront(match[1])
    except (ValueError, TypeError, AttributeError):
        pass
    raise SourceError("unsupported_storefront_url")


def require_supported(mode="pickup", pickup_at=None, schema=SCHEMA):
    if mode != "pickup":
        raise SourceError("unsupported_order_mode")
    if schema != SCHEMA:
        raise SourceError("unsupported_source_schema")
    if pickup_at not in (None, "asap"):
        scheduled = pickup_slot(pickup_at)
        if scheduled.utcoffset() is None:
            raise SourceError("pickup_timestamp_requires_offset")


def pickup_slot(value):
    try:
        parsed = datetime.fromisoformat(value)
        if parsed.second or parsed.microsecond:
            raise ValueError()
        return parsed
    except (ValueError, TypeError) as error:
        raise SourceError("invalid_pickup_timestamp") from error


def task_key(restaurant, menu, item):
    return "/".join(map(identifier, (restaurant, menu, item)))


def merchant_name_key(name, city, state):
    normalized = name.casefold().strip()
    locality = re.escape(city.casefold())
    region = re.escape(state.casefold())
    normalized = re.sub(rf"\s+of\s+{locality}$|\s*\({locality}(?:,\s*{region})?\)$", "", normalized)
    return re.sub(r"[^a-z0-9]", "", normalized)


def match_merchant(restaurant, name=None, city=None, street=None):
    """Compare the saved target against the independently returned business."""
    def words(value):
        return re.findall(r"[a-z0-9]+", value.casefold().replace("'", ""))

    def normalized_street(value):
        expansions = {"st":"street", "rd":"road", "ave":"avenue", "blvd":"boulevard", "dr":"drive",
                      "ct":"court", "ln":"lane", "hwy":"highway", "pkwy":"parkway"}
        return [expansions.get(word, word) for word in words(value)]

    address = restaurant["address"]
    matched_name = merchant_name_key(restaurant["name"], address["city"], address["state"])
    if (name and merchant_name_key(name, address["city"], address["state"]) != matched_name
            or city and words(city) != words(address["city"])
            or street and normalized_street(street) != normalized_street(address["address"])):
        raise SourceError("saved_merchant_identity_mismatch")
