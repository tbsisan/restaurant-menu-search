"""Platform adapter contract for multi-marketplace browse discovery.

New platforms (Grubhub, Uber Eats, etc.) implement MarketplaceAdapter and plug
directly into MarketplaceBrowseEngine without rewriting proxy checks, browser
network interception, human pacing, or atomic checkpoint/export storage.
"""
from __future__ import annotations

from abc import ABC, abstractmethod
from typing import TYPE_CHECKING, Any

from .models import DiscoveredStore, PageInterruption, SurfaceTarget

if TYPE_CHECKING:
    from .engine import MarketplaceBrowseEngine


class MarketplaceAdapter(ABC):
    """Interface implemented by each marketplace (DoorDash, Grubhub, Uber Eats)."""

    platform_name: str = ""
    home_url: str = ""
    supports_tab_recycle: bool = False

    @abstractmethod
    def should_capture_response(self, url: str, resource_type: str, content_type: str) -> bool:
        """Return True if this browser response may carry store/feed data."""

    @abstractmethod
    def parse_response(
        self,
        url: str,
        content_type: str,
        body_bytes: bytes,
        *,
        surface_label: str,
    ) -> list[DiscoveredStore]:
        """Parse captured HTML or JSON bytes into normalized DiscoveredStore objects."""

    @abstractmethod
    def detect_interruption(
        self,
        url: str,
        title: str,
        body_text: str,
        last_status: int | None,
    ) -> PageInterruption | None:
        """Detect anti-bot challenges, HTTP blocks/429s, or login redirects."""

    @abstractmethod
    async def dismiss_known_blockers(
        self, page: Any, engine: "MarketplaceBrowseEngine"
    ) -> list[str]:
        """Dismiss recognized non-challenge popups (e.g. app-install sheets)."""

    @abstractmethod
    async def set_location(
        self, page: Any, address: str, engine: "MarketplaceBrowseEngine"
    ) -> dict[str, Any]:
        """Set the delivery/browse address on the platform and land on the feed."""

    @abstractmethod
    async def discover_surfaces(
        self, page: Any, engine: "MarketplaceBrowseEngine"
    ) -> list[SurfaceTarget]:
        """Discover browsable surfaces from the home page (categories, top bar, etc.)."""

    @abstractmethod
    async def open_surface(
        self, page: Any, target: SurfaceTarget, engine: "MarketplaceBrowseEngine"
    ) -> bool:
        """Navigate to a discovered surface, preferring real humanized clicks."""

    @abstractmethod
    async def return_home(self, page: Any, engine: "MarketplaceBrowseEngine") -> None:
        """Return to the home feed cleanly before clicking the next surface."""

    async def get_scroll_metrics(self, page: Any) -> dict[str, Any] | None:
        """Optional hook for feeds scrolling inside a nested container instead of window.

        Return a dict with integer keys `y` (scrollTop), `h` (clientHeight), `sh` (scrollHeight),
        plus optional `rect` (`left`, `right`, `top`, `bottom`, `width`, `height`), `vp_w`, `vp_h`,
        and `is_container` bool. Return None to use default window scrolling.
        """
        return None

    async def advance_pagination(
        self, page: Any, engine: "MarketplaceBrowseEngine"
    ) -> bool:
        """Optional hook for button-paginated feeds (e.g. Grubhub 'See more', Uber Eats 'Show more').

        Called when scrolling reaches the bottom without auto-loading more items.
        Return True if pagination was triggered so the engine keeps browsing.
        """
        return False

    def should_scroll_surface(self, target: SurfaceTarget) -> bool:
        """Optional hook to skip scrolling when open_surface already loaded a complete single-page feed."""
        return True

    def reconcile_stores(self, stores: dict[str, dict[str, Any]]) -> int:
        """Optional hook to reconcile cross-store metadata/classification before exporting."""
        return 0
