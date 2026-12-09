"""Reusable multi-platform marketplace browse-discovery package.

Supports official Camoufox browser automation with browser-level network
interception, datacenter-proxy fail-closed egress verification, realistic
multi-regime human pacing, and atomic checkpoint/resume storage.
"""
from .adapter import MarketplaceAdapter
from .beyondmenu import BeyondMenuBrowseAdapter
from .chownow import ChowNowBrowseAdapter
from .doordash import DoorDashBrowseAdapter
from .eatstreet import EatStreetBrowseAdapter
from .fivestar import ActiveMenusBrowseAdapter, TakeoutStarBrowseAdapter
from .gohalalfood import GoHalalFoodBrowseAdapter
from .grubhub import GrubhubBrowseAdapter
from .menufy import MenufyBrowseAdapter
from .models import DiscoveredStore, PageInterruption, SurfaceTarget, merge_store_records
from .pacing import BrowsePacer, PauseEvent
from .slice import SliceBrowseAdapter
from .storage import DiscoveryStorage
from .toast import ToastBrowseAdapter
from .ubereats import UberEatsBrowseAdapter

__all__ = [
    "ActiveMenusBrowseAdapter",
    "BeyondMenuBrowseAdapter",
    "BrowsePacer",
    "ChowNowBrowseAdapter",
    "DiscoveredStore",
    "DiscoveryStorage",
    "DoorDashBrowseAdapter",
    "EatStreetBrowseAdapter",
    "GoHalalFoodBrowseAdapter",
    "GrubhubBrowseAdapter",
    "MarketplaceAdapter",
    "MenufyBrowseAdapter",
    "PageInterruption",
    "PauseEvent",
    "SliceBrowseAdapter",
    "SurfaceTarget",
    "TakeoutStarBrowseAdapter",
    "ToastBrowseAdapter",
    "UberEatsBrowseAdapter",
    "merge_store_records",
]
