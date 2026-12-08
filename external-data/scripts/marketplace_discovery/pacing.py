"""Multi-regime human-like pacing for slow marketplace browse discovery.

Models realistic human attention states requested by the user:
- dedicated browsing (quick scanning / clicking through lists)
- reading a card / comparing options
- distracted by TV / phone
- short break (using bathroom / stretching)
- longer break (getting food / stepping away)

All timing bands are user-requested unmeasured behavioral presets, recorded in
external-data/menu-scraping/scraper-policy-review.md for later human review.
"""
from __future__ import annotations

import asyncio
import random
from collections import Counter
from dataclasses import dataclass
from typing import Any


@dataclass(frozen=True)
class PauseRegime:
    name: str
    weight: float
    min_s: float
    max_s: float
    mode_s: float | None = None

    def sample(self, rng: random.Random) -> float:
        if self.mode_s is not None:
            return rng.triangular(self.min_s, self.max_s, self.mode_s)
        return rng.uniform(self.min_s, self.max_s)


@dataclass
class PauseEvent:
    context: str
    regime: str
    seconds: float


# In-page scroll pauses (between wheel scroll gestures while browsing a feed).
DEFAULT_SCROLL_REGIMES: tuple[PauseRegime, ...] = (
    PauseRegime("dedicated_scroll", weight=0.72, min_s=1.4, max_s=4.5, mode_s=2.4),
    PauseRegime("reading_card", weight=0.18, min_s=5.0, max_s=15.0, mode_s=8.0),
    PauseRegime("tv_distraction_short", weight=0.07, min_s=16.0, max_s=45.0, mode_s=26.0),
    PauseRegime("tv_distraction_long", weight=0.024, min_s=45.0, max_s=120.0, mode_s=70.0),
    PauseRegime("bathroom_or_snack_midpage", weight=0.006, min_s=120.0, max_s=270.0, mode_s=175.0),
)

# Between-surface transitions (after finishing a category/cuisine before clicking the next).
DEFAULT_TRANSITION_REGIMES: tuple[PauseRegime, ...] = (
    PauseRegime("dedicated_browsing", weight=0.56, min_s=5.0, max_s=16.0, mode_s=9.0),
    PauseRegime("distracted_by_tv", weight=0.28, min_s=22.0, max_s=80.0, mode_s=42.0),
    PauseRegime("using_bathroom", weight=0.10, min_s=95.0, max_s=240.0, mode_s=150.0),
    PauseRegime("getting_food", weight=0.06, min_s=240.0, max_s=480.0, mode_s=330.0),
)


class BrowsePacer:
    """Stochastic multi-regime pacer with full telemetry and testability."""

    def __init__(
        self,
        *,
        seed: int | None = None,
        scale: float = 1.0,
        scroll_regimes: tuple[PauseRegime, ...] = DEFAULT_SCROLL_REGIMES,
        transition_regimes: tuple[PauseRegime, ...] = DEFAULT_TRANSITION_REGIMES,
        scroll_up_probability: float = 0.085,
    ) -> None:
        if scale < 0:
            raise ValueError("scale must be >= 0")
        self.rng = random.Random(seed)
        self.scale = float(scale)
        self.scroll_regimes = scroll_regimes
        self.transition_regimes = transition_regimes
        self.scroll_up_probability = float(scroll_up_probability)
        self.regime_counts: Counter[str] = Counter()
        self.total_sleep_s: float = 0.0
        self.recent_events: list[dict[str, Any]] = []

    def _choose(self, regimes: tuple[PauseRegime, ...]) -> PauseRegime:
        weights = [r.weight for r in regimes]
        return self.rng.choices(regimes, weights=weights, k=1)[0]

    def sample_scroll_pause(self) -> PauseEvent:
        regime = self._choose(self.scroll_regimes)
        seconds = round(regime.sample(self.rng) * self.scale, 3)
        return PauseEvent(context="scroll", regime=regime.name, seconds=seconds)

    def sample_transition_pause(self) -> PauseEvent:
        regime = self._choose(self.transition_regimes)
        seconds = round(regime.sample(self.rng) * self.scale, 3)
        return PauseEvent(context="transition", regime=regime.name, seconds=seconds)

    def sample_click_reaction(self) -> float:
        return round(self.rng.uniform(0.35, 0.85) * self.scale, 3)

    def sample_mouse_hold(self) -> float:
        return round(self.rng.uniform(0.05, 0.14) * self.scale, 3)

    def sample_keystroke_gap(self) -> float:
        return round(self.rng.uniform(0.045, 0.135) * self.scale, 3)

    def sample_nav_settle(self) -> float:
        return round(self.rng.uniform(2.5, 5.0) * self.scale, 3)

    def sample_wheel_chunk_gap(self) -> float:
        return round(self.rng.uniform(0.08, 0.22) * self.scale, 3)

    def sample_scroll_distance(self, viewport_height: int) -> tuple[int, int]:
        """Return (total_dy, wheel_ticks) covering ~80-140% of viewport height."""
        base = max(560, int(viewport_height * self.rng.uniform(0.80, 1.40)))
        ticks = self.rng.randint(4, 6)
        return base, ticks

    def should_glance_up(self) -> bool:
        return self.rng.random() < self.scroll_up_probability

    def sample_glance_up_distance(self) -> int:
        return self.rng.randint(140, 320)

    def _record(self, event: PauseEvent) -> None:
        self.regime_counts[event.regime] += 1
        self.total_sleep_s = round(self.total_sleep_s + event.seconds, 3)
        self.recent_events.append(
            {"context": event.context, "regime": event.regime, "seconds": event.seconds}
        )
        if len(self.recent_events) > 200:
            self.recent_events = self.recent_events[-200:]

    async def sleep_scroll(self) -> PauseEvent:
        ev = self.sample_scroll_pause()
        self._record(ev)
        if ev.seconds > 0:
            await asyncio.sleep(ev.seconds)
        return ev

    async def sleep_transition(self) -> PauseEvent:
        ev = self.sample_transition_pause()
        self._record(ev)
        if ev.seconds > 0:
            await asyncio.sleep(ev.seconds)
        return ev

    async def sleep_seconds(self, seconds: float, *, context: str = "micro") -> None:
        s = round(max(0.0, seconds), 3)
        if s > 0:
            self.total_sleep_s = round(self.total_sleep_s + s, 3)
            self.regime_counts[context] += 1
            await asyncio.sleep(s)

    def summary(self) -> dict[str, Any]:
        return {
            "scale": self.scale,
            "total_sleep_s": round(self.total_sleep_s, 2),
            "regime_counts": dict(self.regime_counts),
        }
