"""Identity and capture scope for the observed Priority Commerce e|tab storefront."""
from dataclasses import dataclass
from datetime import datetime
import re
from urllib.parse import urlsplit


SCHEMA = "priority_commerce_etab_v1"
API = "https://api.e-tab.com/api/v1/wo/venue"
OBJECT_ID = r"[a-f0-9]{24}"
SLUG = r"[a-z0-9][a-z0-9-]*"


class PriorityCommerceError(ValueError):
    def __init__(self, code, *, status=None):
        self.code = code
        self.status = status
        super().__init__(code)


def identifier(value):
    if not isinstance(value, str) or not re.fullmatch(OBJECT_ID, value):
        raise PriorityCommerceError("unsupported_identifier")
    return value


@dataclass(frozen=True)
class Storefront:
    organization: str
    venue_id: str

    @property
    def url(self):
        return f"https://{self.organization}.e-tab.com/{self.organization}/venue/{self.venue_id}/menu"

    def detail_url(self, category, item):
        return f"{API}/{self.venue_id}/category/{identifier(category)}/item/{identifier(item)}"


def storefront(url):
    try:
        parsed = urlsplit(url)
        match = re.fullmatch(fr"/({SLUG})/venue/({OBJECT_ID})/menu/?", parsed.path)
        if match and parsed.scheme == "https" and parsed.netloc == f"{match[1]}.e-tab.com":
            return Storefront(*match.groups())
    except (ValueError, TypeError):
        pass
    raise PriorityCommerceError("unsupported_storefront_url")


def require_supported(mode="pickup", pickup_at=None, schema=SCHEMA):
    if mode != "pickup":
        raise PriorityCommerceError("unsupported_order_mode")
    if pickup_at not in (None, "asap"):
        raise PriorityCommerceError("unsupported_scheduled_pickup")
    if schema != SCHEMA:
        raise PriorityCommerceError("unsupported_source_schema")


def local_slot(date, time):
    if not isinstance(date, str) or not re.fullmatch(r"\d{2}/\d{2}/\d{2}", date):
        raise PriorityCommerceError("invalid_pickup_date")
    if not isinstance(time, str) or not re.fullmatch(r"\d{2}:\d{2}", time):
        raise PriorityCommerceError("invalid_pickup_time")
    try:
        return datetime.strptime(f"{date} {time}", "%m/%d/%y %H:%M")
    except ValueError:
        raise PriorityCommerceError("invalid_pickup_slot") from None
