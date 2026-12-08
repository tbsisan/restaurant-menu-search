"""Reusable multi-platform marketplace browse-discovery package.

Supports official Camoufox browser automation with browser-level network
interception, datacenter-proxy fail-closed egress verification, realistic
multi-regime human pacing, and atomic checkpoint/resume storage.
"""
from .adapter import MarketplaceAdapter
from .doordash import DoorDashBrowseAdapter
from .grubhub import GrubhubBrowseAdapter
from .models import DiscoveredStore, PageInterruption, SurfaceTarget, merge_store_records
from .pacing import BrowsePacer, PauseEvent
from .storage import DiscoveryStorage
from .toast import ToastBrowseAdapter
from .ubereats import UberEatsBrowseAdapter

__all__ = [
    "BrowsePacer",
    "DiscoveredStore",
    "DiscoveryStorage",
    "DoorDashBrowseAdapter",
    "GrubhubBrowseAdapter",
    "MarketplaceAdapter",
    "PageInterruption",
    "PauseEvent",
    "SurfaceTarget",
    "ToastBrowseAdapter",
    "UberEatsBrowseAdapter",
    "merge_store_records",
]
