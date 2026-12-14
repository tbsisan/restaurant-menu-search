"""15-source Downriver Master Restaurant Registry (4 spatial catalogs + 11 ordering platforms)."""
from __future__ import annotations

from .closures import (
    classify_foursquare_closure,
    classify_google_closure,
    classify_osm_closure,
    classify_overture_closure,
)
from .models import (
    DIRECT_POS_CHANNELS,
    DOWNRIVER_BBOX,
    HARVEST_CHANNEL_PRIORITY,
    MARKETPLACE_SOURCES,
    SPATIAL_SOURCES,
    AmbiguousLink,
    SourceRecord,
    in_downriver_bbox,
)

__all__ = [
    "AmbiguousLink",
    "DIRECT_POS_CHANNELS",
    "DOWNRIVER_BBOX",
    "HARVEST_CHANNEL_PRIORITY",
    "MARKETPLACE_SOURCES",
    "SPATIAL_SOURCES",
    "SourceRecord",
    "classify_foursquare_closure",
    "classify_google_closure",
    "classify_osm_closure",
    "classify_overture_closure",
    "in_downriver_bbox",
]
