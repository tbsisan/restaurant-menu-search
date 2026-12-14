"""Platform-agnostic Camoufox browse-discovery engine with fail-closed proxy checks."""
from __future__ import annotations

import asyncio
import ipaddress
import os
import random
import sys
import urllib.request
from pathlib import Path
from typing import Any

SCRIPTS_DIR = Path(__file__).resolve().parents[1]
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

from resolve_proxy_env import (  # noqa: E402
    DEFAULT_POOL,
    DEFAULT_SECRETS,
    load_export_file,
    resolve_route,
)
from scrape_network_policy import require_capture_proxy  # noqa: E402

from .adapter import MarketplaceAdapter
from .models import PageInterruption, SurfaceTarget, utc_now_iso
from .pacing import BrowsePacer
from .storage import DiscoveryStorage

MAX_CAPTURE_BODY_BYTES = 15 * 1024 * 1024


class InterruptionError(RuntimeError):
    """Raised when an anti-bot challenge, HTTP 429, or hard block occurs."""

    def __init__(self, interruption: PageInterruption) -> None:
        self.interruption = interruption
        super().__init__(f"{interruption.kind}: {interruption.detail} ({interruption.url})")


def resolve_datacenter_proxy(
    route_id: str,
    *,
    pool_path: Path = DEFAULT_POOL,
    secrets_path: Path = DEFAULT_SECRETS,
    allow_residential: bool = False,
) -> tuple[dict[str, Any], dict[str, str]]:
    """Resolve and validate a configured proxy route (datacenter-only by default).

    Returns (playwright_proxy_dict, safe_metadata_without_credentials).
    """
    if not route_id:
        raise RuntimeError(
            "Marketplace discovery requires a configured datacenter proxy route "
            "(e.g. --route webshare-static-05); direct/home captures are disabled."
        )
    import json

    pool = json.loads(Path(pool_path).read_text(encoding="utf-8"))
    local_secrets = load_export_file(Path(secrets_path))
    env_vals = resolve_route(pool, route_id, local_secrets, session_code=None)

    proxy_kind = env_vals.get("CAMOFOX_PROXY_KIND", "static")
    if proxy_kind == "rotating_residential" and not allow_residential:
        raise RuntimeError(
            f"Route {route_id!r} is a residential proxy; datacenter proxies are required by default "
            "(do not use residential proxies without explicit user permission for this run)."
        )

    policy_proxy = {
        "host": env_vals["CAMOFOX_PROXY_HOST"],
        "port": int(env_vals["CAMOFOX_PROXY_PORT"]),
        "username": env_vals["CAMOFOX_PROXY_USERNAME"],
        "password": env_vals["CAMOFOX_PROXY_PASSWORD"],
    }
    require_capture_proxy(policy_proxy, f"Marketplace discovery ({route_id})")

    pw_proxy = {
        "server": f"http://{policy_proxy['host']}:{policy_proxy['port']}",
        "username": policy_proxy["username"],
        "password": policy_proxy["password"],
    }
    safe_meta = {
        "route_id": route_id,
        "proxy_kind": proxy_kind,
        "proxy_label": env_vals.get("CAMOFOX_PROXY_LABEL", ""),
    }
    return pw_proxy, safe_meta


def fetch_direct_ip(timeout_s: float = 8.0) -> str | None:
    """Fetch the host's direct exit IP for comparison against the proxied browser IP."""
    try:
        req = urllib.request.Request("https://icanhazip.com/", headers={"User-Agent": "curl/8.0"})
        with urllib.request.urlopen(req, timeout=timeout_s) as resp:
            text = resp.read().decode("utf-8", errors="replace").strip()
        ipaddress.ip_address(text)
        return text
    except Exception:
        return None


def _build_browser_env(*, headful: bool) -> dict[str, str]:
    env = {k: v for k, v in os.environ.items() if not k.startswith("CAMOU_CONFIG_")}
    if headful:
        env.update(
            GDK_BACKEND="x11",
            MOZ_ENABLE_WAYLAND="0",
            DISPLAY=env.get("DISPLAY", ":0"),
        )
        env.pop("WAYLAND_DISPLAY", None)
    return env


class MarketplaceBrowseEngine:
    """Drives official Camoufox with browser-level response interception and human pacing."""

    def __init__(
        self,
        *,
        adapter: MarketplaceAdapter,
        storage: DiscoveryStorage,
        pacer: BrowsePacer,
        playwright_proxy: dict[str, Any],
        proxy_meta: dict[str, str],
        profile_dir: Path,
        locale: str = "en-US",
        headful: bool = False,
        max_surfaces: int | None = None,
        homepage_max_scrolls: int = 160,
        surface_max_scrolls: int = 90,
        stable_bottom_checks: int = 3,
        max_no_growth_scrolls: int = 5,
        recycle_page_every: int = 12,
        blocker_check_interval: int = 8,
        ipc_timeout_s: float = 30.0,
    ) -> None:
        self.adapter = adapter
        self.storage = storage
        self.pacer = pacer
        self.playwright_proxy = playwright_proxy
        self.proxy_meta = proxy_meta
        self.profile_dir = Path(profile_dir).resolve()
        self.locale = locale
        self.headful = headful
        self.max_surfaces = max_surfaces
        self.homepage_max_scrolls = homepage_max_scrolls
        self.surface_max_scrolls = surface_max_scrolls
        self.stable_bottom_checks = stable_bottom_checks
        self.max_no_growth_scrolls = max_no_growth_scrolls
        self.recycle_page_every = max(0, int(recycle_page_every))
        self.blocker_check_interval = max(1, int(blocker_check_interval))
        self.ipc_timeout_s = max(0.05, float(ipc_timeout_s))

        self._current_surface_label: str = "startup"
        self._pending_tasks: set[asyncio.Task] = set()
        self._last_pointer: tuple[float, float] | None = None
        self._attached_pages: set[int] = set()
        self._last_http_status: int | None = None
        self._surface_api_hits: int = 0
        self._surface_cards_seen: int = 0
        self._surface_new_stores: int = 0
        self._last_rate_limit: PageInterruption | None = None

    def _log(self, msg: str) -> None:
        print(f"[{utc_now_iso()}] {msg}", flush=True)

    def _attach_page(self, page: Any) -> None:
        pid = id(page)
        if pid in self._attached_pages:
            return
        self._attached_pages.add(pid)

        def on_response(response: Any) -> None:
            task = asyncio.create_task(self._handle_response(response))
            self._pending_tasks.add(task)
            task.add_done_callback(self._pending_tasks.discard)

        page.on("response", on_response)

    async def drain_responses(self, timeout_s: float = 15.0) -> None:
        if not self._pending_tasks:
            return
        tasks = list(self._pending_tasks)
        await asyncio.wait(tasks, timeout=timeout_s)

    async def _handle_response(self, response: Any) -> None:
        try:
            req = response.request
            url = response.url
            status = response.status
            rtype = req.resource_type
            ct = response.headers.get("content-type", "")

            if rtype == "document":
                self._last_http_status = status

            if status == 429 and self.adapter.platform_name in url.lower():
                self._last_rate_limit = PageInterruption(
                    kind="rate_limited",
                    detail=f"HTTP 429 on {rtype} {url[:140]}",
                    url=url,
                    status_code=429,
                )
                return

            if status < 200 or status >= 300:
                return
            if not self.adapter.should_capture_response(url, rtype, ct):
                return

            body_bytes = await response.body()
            if not body_bytes or len(body_bytes) > MAX_CAPTURE_BODY_BYTES:
                return

            label = self._current_surface_label
            stores = self.adapter.parse_response(url, ct, body_bytes, surface_label=label)
            if not stores:
                return

            self.storage.save_raw_receipt(
                url=url, content_type=ct, body_bytes=body_bytes, surface_label=label
            )
            new_total, new_rest = self.storage.upsert_stores(stores)
            self._surface_api_hits += 1
            self._surface_cards_seen += len(stores)
            self._surface_new_stores += new_total

            self.storage.log_event(
                {
                    "event": "response_parsed",
                    "surface": label,
                    "url": url[:200],
                    "rtype": rtype,
                    "cards": len(stores),
                    "new_stores": new_total,
                    "new_restaurants": new_rest,
                    "totals": self.storage.counts(),
                }
            )
            if new_total > 0 or self._surface_api_hits == 1:
                counts = self.storage.counts()
                self._log(
                    f"  [{label}] +{new_total} stores (+{new_rest} restaurants) from {len(stores)} cards "
                    f"-> total={counts['total_stores']} (restaurants={counts['restaurants']}, coords={counts['restaurants_with_coords']})"
                )
        except Exception:
            pass

    async def verify_browser_egress(self, page: Any) -> dict[str, Any]:
        """Verify the proxied Camoufox browser exits through a non-home IP before target nav."""
        direct_ip = await asyncio.to_thread(fetch_direct_ip)
        resp = await page.goto("https://icanhazip.com/", wait_until="domcontentloaded", timeout=35000)
        if resp is None or resp.status != 200:
            raise RuntimeError(f"Browser egress probe failed: status={resp.status if resp else None}")
        text = (await page.inner_text("body")).strip()
        try:
            ipaddress.ip_address(text)
        except ValueError as exc:
            raise RuntimeError(f"Browser egress probe returned non-IP body: {text[:80]!r}") from exc

        if direct_ip is not None and text == direct_ip:
            raise RuntimeError(
                "Browser egress IP matches direct/home connection IP; refusing target navigation."
            )

        info = {
            "verified": True,
            "browser_ip": text,
            "direct_ip_checked": direct_ip is not None,
            "differs_from_direct": (direct_ip is None) or (text != direct_ip),
            **self.proxy_meta,
            "verified_at": utc_now_iso(),
        }
        self._log(
            f"Browser egress verified via {self.proxy_meta['route_id']} ({self.proxy_meta['proxy_kind']}): "
            f"exit IP={text} (differs_from_direct={info['differs_from_direct']})"
        )
        return info

    async def check_interruption(self, page: Any, *, allow_login_redirect: bool = False) -> PageInterruption | None:
        if self._last_rate_limit is not None:
            raise InterruptionError(self._last_rate_limit)
        url = page.url
        try:
            title = await asyncio.wait_for(page.title(), timeout=self.ipc_timeout_s)
        except Exception:
            title = ""
        try:
            # Avoid document.body.innerText on deep infinite-scroll feeds: innerText triggers a
            # synchronous full-document CSS layout reflow across hundreds of cards on every scroll.
            # TreeWalker collects the first 3,000 non-script text chars in O(1) with zero reflow.
            body_text = await asyncio.wait_for(
                page.evaluate(
                    """() => {
                        if (!document.body) return '';
                        const w = document.createTreeWalker(document.body, NodeFilter.SHOW_TEXT);
                        let out = '';
                        let n;
                        while (out.length < 3000 && (n = w.nextNode())) {
                            const p = n.parentElement && n.parentElement.tagName;
                            if (p === 'SCRIPT' || p === 'STYLE' || p === 'NOSCRIPT') continue;
                            const t = n.nodeValue && n.nodeValue.trim();
                            if (t) out += (out ? ' ' : '') + t;
                        }
                        return out.slice(0, 3000);
                    }"""
                ),
                timeout=self.ipc_timeout_s,
            )
        except Exception:
            body_text = ""
        interruption = self.adapter.detect_interruption(url, title, body_text, self._last_http_status)
        if interruption is None:
            return None
        if interruption.kind == "login_required" and allow_login_redirect:
            return interruption
        raise InterruptionError(interruption)

    async def human_click_locator(self, page: Any, locator: Any) -> None:
        await locator.wait_for(state="visible", timeout=15000)
        box = await locator.bounding_box()
        if not box or box["width"] <= 0 or box["height"] <= 0:
            raise RuntimeError("Target locator has no clickable bounding box")
        tx = box["x"] + box["width"] * random.uniform(0.28, 0.72)
        ty = box["y"] + box["height"] * random.uniform(0.28, 0.72)
        await asyncio.wait_for(page.mouse.move(tx, ty), timeout=self.ipc_timeout_s)
        self._last_pointer = (tx, ty)
        await self.pacer.sleep_seconds(self.pacer.sample_click_reaction(), context="click_reaction")
        await asyncio.wait_for(page.mouse.down(), timeout=self.ipc_timeout_s)
        await self.pacer.sleep_seconds(self.pacer.sample_mouse_hold(), context="mouse_hold")
        await asyncio.wait_for(page.mouse.up(), timeout=self.ipc_timeout_s)

    async def human_type_locator(self, page: Any, locator: Any, text: str) -> None:
        await self.human_click_locator(page, locator)
        await page.keyboard.press("Control+a")
        await self.pacer.sleep_seconds(0.08, context="key_clear")
        await page.keyboard.press("Backspace")
        for ch in text:
            await page.keyboard.type(ch)
            await self.pacer.sleep_seconds(self.pacer.sample_keystroke_gap(), context="keystroke")

    async def _read_scroll_metrics(self, page: Any) -> dict[str, Any]:
        custom = await asyncio.wait_for(self.adapter.get_scroll_metrics(page), timeout=self.ipc_timeout_s)
        if isinstance(custom, dict) and {"y", "h", "sh"}.issubset(custom):
            return custom
        return await asyncio.wait_for(
            page.evaluate(
                "() => ({is_container: false, y: Math.round(window.scrollY), h: window.innerHeight, "
                "sh: document.documentElement.scrollHeight, rect: null, vp_w: window.innerWidth, vp_h: window.innerHeight})"
            ),
            timeout=self.ipc_timeout_s,
        )

    async def ensure_pointer_in_rect(
        self, page: Any, rect: dict[str, float], *, force: bool = False
    ) -> tuple[float, float]:
        """Keep the browser pointer inside a scrollable pane so wheel events target it (not an adjacent map)."""
        left = float(rect["left"])
        right = float(rect["right"])
        top = float(rect["top"])
        bottom = float(rect["bottom"])
        width = max(1.0, right - left)
        height = max(1.0, bottom - top)

        pad_left = min(64.0, width * 0.15)
        pad_right = min(72.0, max(32.0, width * 0.15))
        pad_y = min(72.0, height * 0.15)

        safe_left = left + pad_left
        safe_right = right - pad_right
        if safe_right <= safe_left + 10.0:
            safe_left = left + width * 0.2
            safe_right = right - width * 0.2

        safe_top = top + pad_y
        safe_bottom = bottom - pad_y
        if safe_bottom <= safe_top + 10.0:
            safe_top = top + height * 0.2
            safe_bottom = bottom - height * 0.2

        if not force and self._last_pointer is not None:
            px, py = self._last_pointer
            if safe_left <= px <= safe_right and safe_top <= py <= safe_bottom:
                return self._last_pointer

        tx = random.uniform(safe_left, safe_right)
        ty = random.uniform(safe_top, safe_bottom)
        await asyncio.wait_for(page.mouse.move(tx, ty), timeout=self.ipc_timeout_s)
        self._last_pointer = (tx, ty)
        await self.pacer.sleep_seconds(self.pacer.sample_wheel_chunk_gap(), context="pointer_retarget")
        return (tx, ty)

    async def human_wheel(self, page: Any, dy: int, *, ticks: int | None = None) -> None:
        if ticks is None:
            ticks = max(2, min(6, abs(dy) // 180 + 1))
        per = dy / max(ticks, 1)
        for _ in range(max(ticks, 1)):
            step = per * random.uniform(0.82, 1.18)
            await asyncio.wait_for(page.mouse.wheel(0, step), timeout=self.ipc_timeout_s)
            await self.pacer.sleep_seconds(self.pacer.sample_wheel_chunk_gap(), context="wheel_tick")

    async def scroll_surface_to_exhaustion(
        self, page: Any, target: SurfaceTarget, *, max_scrolls: int
    ) -> None:
        """Scroll lazily-loaded feed with human wheel gestures & multi-regime pauses."""
        stable_bottom = 0
        no_growth_streak = 0
        prev_height = 0
        prev_y = -1
        prev_hits = self._surface_api_hits
        prev_is_container: bool | None = None

        for step in range(1, max_scrolls + 1):
            await self.drain_responses()
            intr = await self.check_interruption(page, allow_login_redirect=True)
            if intr is not None and intr.kind == "login_required":
                target.status = "login_required"
                target.error = intr.detail
                return

            if step == 1 or (step % self.blocker_check_interval == 0) or no_growth_streak > 0:
                await self.adapter.dismiss_known_blockers(page, self)

            metrics = await self._read_scroll_metrics(page)
            if metrics.get("rect"):
                await self.ensure_pointer_in_rect(page, metrics["rect"])
            dy, ticks = self.pacer.sample_scroll_distance(metrics["h"])
            await self.human_wheel(page, dy, ticks=ticks)
            target.scroll_steps = step

            # Occasional natural glance back up
            if step > 2 and self.pacer.should_glance_up():
                await self.pacer.sleep_seconds(0.6, context="glance_pause")
                if metrics.get("rect"):
                    await self.ensure_pointer_in_rect(page, metrics["rect"])
                await self.human_wheel(page, -self.pacer.sample_glance_up_distance(), ticks=2)

            pause_ev = self.pacer.sample_scroll_pause()
            if pause_ev.seconds >= 15.0:
                self._log(f"  [pacing] {pause_ev.regime}: pausing {pause_ev.seconds:.1f}s ...")
            self.pacer._record(pause_ev)
            if pause_ev.seconds > 0:
                await asyncio.sleep(pause_ev.seconds)

            await self.drain_responses()
            after = await self._read_scroll_metrics(page)

            cur_is_container = bool(after.get("is_container", False))
            if prev_is_container is not None and cur_is_container != prev_is_container:
                # Scroll container transitioned (e.g. Grubhub split-pane -> window scroll); reset baseline
                prev_height = after["sh"]
                prev_y = after["y"]
                stable_bottom = 0
                no_growth_streak = 0
            prev_is_container = cur_is_container

            api_grew = self._surface_api_hits > prev_hits
            height_grew = after["sh"] > prev_height + 20
            moved = after["y"] > prev_y + 15
            at_bottom = (after["y"] + after["h"]) >= (after["sh"] - 80)

            if api_grew:
                self.storage.save_checkpoint(pacing_summary=self.pacer.summary())
                if not self.adapter.should_scroll_surface(target):
                    self._log(
                        f"  [{target.surface_id}] stopped scrolling (adapter reported no more pages after {step} scrolls, "
                        f"api_batches={self._surface_api_hits}, new_stores={self._surface_new_stores})"
                    )
                    break

            if api_grew or height_grew:
                stable_bottom = 0
                no_growth_streak = 0
            else:
                if at_bottom:
                    clicked_more = await self.adapter.advance_pagination(page, self)
                    if clicked_more:
                        await self.drain_responses()
                        after = await self._read_scroll_metrics(page)
                        cur_is_container = bool(after.get("is_container", False))
                        switched_container = prev_is_container is not None and cur_is_container != prev_is_container
                        prev_is_container = cur_is_container
                        if self._surface_api_hits > prev_hits or after["sh"] > prev_height + 20 or switched_container:
                            self.storage.save_checkpoint(pacing_summary=self.pacer.summary())
                            if not self.adapter.should_scroll_surface(target):
                                self._log(
                                    f"  [{target.surface_id}] stopped scrolling after pagination (no more pages after {step} scrolls, "
                                    f"api_batches={self._surface_api_hits}, new_stores={self._surface_new_stores})"
                                )
                                break
                            stable_bottom = 0
                            no_growth_streak = 0
                            prev_height = after["sh"] if switched_container else max(prev_height, after["sh"])
                            prev_y = after["y"]
                            prev_hits = self._surface_api_hits
                            continue
                if at_bottom or not moved:
                    no_growth_streak += 1
                    stable_bottom += 1
                else:
                    no_growth_streak = 0
                    stable_bottom = 0

            prev_height = max(prev_height, after["sh"])
            prev_y = after["y"]
            prev_hits = self._surface_api_hits

            if stable_bottom >= self.stable_bottom_checks:
                self._log(
                    f"  [{target.surface_id}] reached stable bottom after {step} scrolls "
                    f"(api_batches={self._surface_api_hits}, new_stores={self._surface_new_stores})"
                )
                break
            if no_growth_streak >= self.max_no_growth_scrolls and at_bottom:
                self._log(
                    f"  [{target.surface_id}] stopped after {no_growth_streak} unchanged bottom checks "
                    f"(scrolls={step})"
                )
                break

    async def run(self, *, address: str, resume: bool = False) -> dict[str, Any]:
        """Execute a full (or resumed) proxied marketplace browse-discovery session."""
        from camoufox.async_api import AsyncCamoufox

        with self.storage.lock():
            self.storage.load_or_init(resume=resume)
            self.profile_dir.mkdir(parents=True, exist_ok=True)
            browser_env = _build_browser_env(headful=self.headful)

            launch_kwargs: dict[str, Any] = dict(
                os="windows",
                headless=not self.headful,
                humanize=True,
                enable_cache=True,
                env=browser_env,
                proxy=self.playwright_proxy,
                geoip=True,
                locale=self.locale,
                persistent_context=True,
                user_data_dir=str(self.profile_dir),
            )
            if self.headful:
                launch_kwargs["window"] = (1280, 860)

            self._log(
                f"Launching official Camoufox ({'headful' if self.headful else 'headless'}) "
                f"for platform={self.adapter.platform_name} route={self.proxy_meta['route_id']} ..."
            )

            async with AsyncCamoufox(**launch_kwargs) as context:
                context.on("page", self._attach_page)
                page = context.pages[0] if context.pages else await context.new_page()

                # 1. Fail-closed browser egress verification BEFORE attaching target capture / target nav
                egress = await self.verify_browser_egress(page)
                self.storage.state["egress_check"] = egress
                self.storage.state["status"] = "running"
                self.storage.save_checkpoint(pacing_summary=self.pacer.summary())

                # 2. Attach network listener BEFORE visiting target site
                self._attach_page(page)

                try:
                    # 3. Set target address and land on home feed
                    self._current_surface_label = "homepage"
                    loc_result = await self.adapter.set_location(page, address, self)
                    self.storage.state["location_result"] = loc_result
                    self._log(f"Location set: {loc_result}")
                    await self.drain_responses()
                    self.storage.save_checkpoint(pacing_summary=self.pacer.summary())

                    # 4. Discover browsable surfaces from /home
                    discovered = await self.adapter.discover_surfaces(page, self)
                    surfaces = self.storage.merge_discovered_surfaces(discovered)
                    self.storage.save_checkpoint(pacing_summary=self.pacer.summary())

                    pending_count = sum(1 for s in surfaces if s.status in ("pending", "failed", "interrupted"))
                    skipped_count = sum(1 for s in surfaces if s.status == "skipped")
                    self._log(
                        f"Discovered {len(surfaces)} total surfaces "
                        f"(pending={pending_count}, skipped={skipped_count})"
                    )

                    # 5. Browse surfaces one by one with human-like pacing
                    processed_this_run = 0
                    for target in surfaces:
                        if target.status in ("completed", "skipped", "login_required"):
                            continue
                        if self.max_surfaces is not None and processed_this_run >= self.max_surfaces:
                            self._log(f"Reached --max-surfaces={self.max_surfaces}; stopping cleanly.")
                            break

                        # Between-surface transition pause (except before very first surface)
                        if processed_this_run > 0:
                            t_ev = self.pacer.sample_transition_pause()
                            self._log(
                                f"[transition] {t_ev.regime}: pausing {t_ev.seconds:.1f}s before {target.label} ..."
                            )
                            self.pacer._record(t_ev)
                            if t_ev.seconds > 0:
                                await asyncio.sleep(t_ev.seconds)

                        # Keep initial homepage SSR counts when starting homepage right after set_location
                        if target.surface_id != "homepage" or processed_this_run > 0:
                            self._surface_api_hits = 0
                            self._surface_cards_seen = 0
                            self._surface_new_stores = 0
                        self._current_surface_label = target.surface_id
                        target.started_at = utc_now_iso()
                        self._log(f"Opening surface [{processed_this_run + 1}]: {target.label} ({target.surface_id})")

                        surface_timed_out = False
                        try:
                            await self.adapter.open_surface(page, target, self)
                            await self.drain_responses()
                            intr = await self.check_interruption(page, allow_login_redirect=True)
                            if intr is not None and intr.kind == "login_required":
                                target.status = "login_required"
                                target.error = intr.detail
                                target.finished_at = utc_now_iso()
                                self.storage.update_surface(target)
                                self.storage.save_checkpoint(pacing_summary=self.pacer.summary())
                                self._log(f"  [{target.surface_id}] skipped (requires login: {intr.url[:90]})")
                                await self.adapter.return_home(page, self)
                                processed_this_run += 1
                                continue

                            if self.adapter.should_scroll_surface(target):
                                if target.kind == "homepage":
                                    max_sc = self.homepage_max_scrolls
                                elif target.kind == "search_all":
                                    max_sc = max(self.homepage_max_scrolls, self.surface_max_scrolls)
                                elif target.kind == "exclusion":
                                    max_sc = min(30, self.surface_max_scrolls)
                                else:
                                    max_sc = self.surface_max_scrolls
                                await self.scroll_surface_to_exhaustion(page, target, max_scrolls=max_sc)

                            if target.status != "login_required":
                                target.status = "completed"
                        except InterruptionError:
                            raise
                        except Exception as exc:
                            surface_timed_out = isinstance(exc, (TimeoutError, asyncio.TimeoutError))
                            target.status = "failed"
                            target.error = f"{type(exc).__name__}: {exc}"
                            self._log(f"  [{target.surface_id}] surface error: {target.error}")
                        finally:
                            await self.drain_responses()
                            target.api_responses = self._surface_api_hits
                            target.total_cards_seen = self._surface_cards_seen
                            target.new_stores_added = self._surface_new_stores
                            target.finished_at = utc_now_iso()
                            self.adapter.reconcile_stores(self.storage.state["stores"])
                            self.storage.update_surface(target)
                            self.storage.save_checkpoint(pacing_summary=self.pacer.summary())
                            self.storage.export_derived()

                        processed_this_run += 1

                        should_recycle_periodic = (
                            self.recycle_page_every > 0 and processed_this_run % self.recycle_page_every == 0
                        )
                        if (should_recycle_periodic or surface_timed_out) and getattr(
                            self.adapter, "supports_tab_recycle", False
                        ):
                            try:
                                new_page = await asyncio.wait_for(context.new_page(), timeout=self.ipc_timeout_s)
                                self._attach_page(new_page)
                                old_page = page
                                page = new_page
                                self._last_pointer = None
                                try:
                                    await asyncio.wait_for(old_page.close(), timeout=10.0)
                                except Exception:
                                    pass
                                reason = (
                                    "after surface timeout (frozen renderer)"
                                    if surface_timed_out
                                    else f"after {processed_this_run} surfaces to reclaim SPA heap"
                                )
                                self._log(f"[memory] Recycled browser tab {reason}.")
                            except Exception as exc:
                                self._log(f"[memory] Tab recycle skipped ({type(exc).__name__}: {exc})")

                    # Mark run complete if no pending surfaces remain (or bounded stop)
                    remaining = [
                        s for s in self.storage.state["surfaces"] if s.get("status") in ("pending", "interrupted")
                    ]
                    self.storage.state["status"] = "completed" if not remaining else "partial_bounded"

                except InterruptionError as exc:
                    shot_path = self.storage.raw_dir / "interruption.png"
                    try:
                        await page.screenshot(path=str(shot_path))
                    except Exception:
                        shot_path = None
                    self.storage.state["status"] = f"interrupted_{exc.interruption.kind}"
                    self.storage.state["interruption"] = {
                        **exc.interruption.to_dict(),
                        "surface": self._current_surface_label,
                        "screenshot": str(shot_path) if shot_path else None,
                    }
                    self._log(
                        f"STOPPED cleanly on {exc.interruption.kind}: {exc.interruption.detail} "
                        f"(never bypassing challenges/blocks). Checkpoint saved."
                    )
                finally:
                    await self.drain_responses()
                    self.adapter.reconcile_stores(self.storage.state["stores"])
                    self.storage.save_checkpoint(pacing_summary=self.pacer.summary())
                    outputs = self.storage.export_derived()

            counts = self.storage.counts()
            self._log(
                f"Run finished status={self.storage.state['status']} "
                f"restaurants={counts['restaurants']} (with_coords={counts['restaurants_with_coords']}) "
                f"non_restaurants={counts['non_restaurants']} total={counts['total_stores']}"
            )
            return {
                "status": self.storage.state["status"],
                "counts": counts,
                "outputs": outputs,
                "pacing": self.pacer.summary(),
                "interruption": self.storage.state.get("interruption"),
            }
