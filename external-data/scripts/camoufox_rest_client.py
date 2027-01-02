"""Small official-Camoufox REST transport shared by browser capture scripts."""
from __future__ import annotations

import ipaddress
import hashlib
from datetime import datetime, timezone
import json
import os
import sys
import time
from typing import Any, Callable

import requests

from camoufox_rest_health import is_official_backend, official_health, read_proxy_environment, validate_proxy_settings
import menu_challenge_watch as access

EGRESS_URLS = ('https://icanhazip.com/', 'https://api.ipify.org/')
EGRESS_RETRY_DELAY_S = 3
LOCATION_JS = """(async () => {
  if ((await navigator.permissions.query({name:'geolocation'})).state !== 'granted') return null;
  const point = await new Promise(resolve => navigator.geolocation.getCurrentPosition(
    p => resolve([p.coords.latitude, p.coords.longitude]), () => resolve(null),
    {timeout: 5000, maximumAge: 0}));
  return {point, locale:navigator.language, timezone:Intl.DateTimeFormat().resolvedOptions().timeZone};
})()"""


class ProxyVerificationError(RuntimeError):
    """The host or browser route could not be verified."""


class BrowserProfileError(ProxyVerificationError):
    """The assigned browser profile failed a binding or egress check."""


# Reserved for capture CLIs that use run_capture_cli. Generic process failures,
# host IP lookup errors, and individual browser operations use normal exits.
PROFILE_FAILURE_EXIT_CODE = 79


def run_capture_cli(main):
    """Carry a confirmed profile failure across the scraper subprocess boundary."""
    try:
        return main()
    except BrowserProfileError as exc:
        print(str(exc), file=sys.stderr)
        raise SystemExit(PROFILE_FAILURE_EXIT_CODE) from None


def parse_ip(value: Any) -> str | None:
    try:
        return str(ipaddress.ip_address(value.strip())) if isinstance(value, str) else None
    except ValueError:
        return None


def direct_egress_ip() -> str:
    """Get the host's exit without inheriting HTTP(S)_PROXY configuration."""
    override = os.environ.get('CAMOUFOX_UNPROXIED_EGRESS_IP',
                              os.environ.get('CAMOFOX_UNPROXIED_EGRESS_IP', ''))
    if override:
        address = parse_ip(override)
        if address is None:
            raise ProxyVerificationError('CAMOUFOX_UNPROXIED_EGRESS_IP must be a single IP address')
        return address
    with requests.Session() as session:
        session.trust_env = False
        for url in EGRESS_URLS:
            try:
                response = session.get(url, timeout=15)
                response.raise_for_status()
                address = parse_ip(response.text)
                if address:
                    return address
            except requests.RequestException:
                pass
    raise ProxyVerificationError('Cannot determine direct egress; target navigation refused')


class CamoufoxRestClient:
    """Browser transport only; selectors and restaurant retries belong to callers.

    A missing proxy argument loads the environment. Full-capture entry points
    must still enforce scrape_network_policy before using this client; direct
    mode exists for explicitly bounded spot checks. Operations raise on failure,
    while tab/session cleanup defaults to best effort (strict=True propagates
    failures for callers validating publication). Native input is humanized by the
    official Camoufox REST service, not by JavaScript injected here.
    """

    def __init__(self, server: str, user_id: str, proxy: dict | None = None, *,
                 geo_mode: str | None = None,
                 direct_egress_resolver: Callable[[], str] | None = None) -> None:
        context = access.current(user_id)
        self.watch = access.Watch(context) if context else None
        self.session_key = 'default'
        if context and context.get("fresh_sample") and not context["headed"]:
            # All opens for this visit, including any menu reload, share one session.
            self.session_key = "shallow-sample-" + context["visit"]
        self._watched_tab = None
        self.server = context['server'] if context else server.rstrip('/')
        self.user_id = user_id
        self.proxy = read_proxy_environment() if proxy is None else validate_proxy_settings(proxy)
        self.geo_mode = geo_mode if geo_mode is not None else os.environ.get(
            'CAMOUFOX_PROXY_GEO_MODE', os.environ.get('CAMOFOX_PROXY_GEO_MODE', 'proxy-locked'))
        if self.geo_mode not in ('proxy-locked', 'explicit-wins', 'session-location'):
            raise ValueError('Invalid CAMOUFOX_PROXY_GEO_MODE')
        if self.geo_mode == 'session-location' and not self.proxy:
            raise ProxyVerificationError('Session location requires a configured proxy')
        self.direct_egress_resolver = direct_egress_resolver or direct_egress_ip
        self.route_verified = False
        self.egress_evidence = None

    def health(self) -> bool:
        if not self.watch:
            return is_official_backend(self.server)
        health = official_health(self.server)
        if not health:
            return False
        # The regular service may also have been started in visible mode.
        # Keep the actual browser mode distinct from the designated review pool.
        self.watch.context.update(headless=health.get("headless"), browser_version=health.get("browserVersion"))
        if self.watch.context.get("unattended"):
            return not self.watch.context["headed"] and health.get("headless") is True
        return not self.watch.context["headed"] or health.get("headless") is False

    def _post(self, path: str, body: dict[str, Any], timeout: int = 90) -> dict:
        if self.watch and self._watched_tab and path.startswith(f'/tabs/{self._watched_tab}/'):
            self._check_access(path.split('/')[2])
        return self._request(path, body, timeout)

    def _request(self, path, body, timeout):
        response = requests.post(self.server + path,
                                 json={'userId': self.user_id, **body}, timeout=timeout)
        response.raise_for_status()
        return response.json()

    def _check_access(self, tab, *, force=False, observe=False):
        def read(timeout):
            result = self._request(f'/tabs/{tab}/evaluate',
                                   {'expression': access.PROBE, 'timeout': max(1, int(timeout * 1000))},
                                   timeout).get('result')
            return result if isinstance(result, dict) else {}
        if observe:
            self._watched_tab = tab
            self.watch.start(read)
        else:
            self.watch.check(read, force=force)

    def end_observation(self):
        tab = self._watched_tab
        if self.watch:
            self.watch.shutdown()
        self._watched_tab = None
        if tab and self.watch and not self.watch.stopped and os.environ.get("SHALLOW_DIALOG_ATTEMPT"):
            # The normal observer has finished. This local read must not start another access check.
            import shallow_dialogs
            shallow_dialogs.capture(self, tab)

    def _create_tab(self, settings: dict) -> tuple[str, int]:
        """Retry only a timed-out browser IP check. Never replay a store visit."""
        attempt = 1
        while True:
            try:
                return self._post('/tabs', settings)['tabId'], attempt
            except requests.HTTPError as exc:
                status = exc.response.status_code if exc.response is not None else None
                try:
                    details = exc.response.json()
                except (ValueError, AttributeError):
                    details = {}
                if not isinstance(details, dict):
                    details = {}
                retry = bool(self.proxy and settings['url'] in EGRESS_URLS and status == 504 and attempt == 1)
                # On navigation errors REST can retain a tab. Clean it up
                # before retrying, without disturbing other tabs in this profile.
                if tab := details.get('tabId'):
                    if retry:
                        self.close_tab(tab, strict=True)
                    else:
                        self.close_tab(tab)
                if status == 409 and str(details.get('error', '')).startswith('Session profile conflict'):
                    raise BrowserProfileError('Camoufox session profile conflict') from exc
                if not retry:
                    raise
            if self.watch:
                access.journal(self.watch.context, 'egress_retry', status=504, delay_s=EGRESS_RETRY_DELAY_S)
            print(f'Browser IP check timed out (504). Retrying once in {EGRESS_RETRY_DELAY_S}s on the same route.',
                  file=sys.stderr, flush=True)
            time.sleep(EGRESS_RETRY_DELAY_S)
            if self.watch and self.watch.stopped:
                raise access.AccessStop()
            attempt += 1

    def open_tab(self, url: str, lat: float, lon: float, timezone_id: str, *,
                 observe_grubhub_pickup: str | None = None) -> str:
        self.pickup_observer_tab = None
        self.end_observation()
        if self.watch and self.watch.stopped:
            raise access.AccessStop()
        self.route_verified = False
        self.egress_evidence = None
        # Guard at the transport boundary as well as in CLI preflight.
        if not self.health():
            raise RuntimeError('Camoufox REST backend official-camoufox is required')
        settings: dict[str, Any] = {'sessionKey': self.session_key, 'url': url}
        direct = None
        if self.proxy:
            direct = parse_ip(self.direct_egress_resolver())
            if direct is None:
                raise ProxyVerificationError('Cannot determine direct egress; target navigation refused')
            settings.update(proxy=self.proxy, geoMode=self.geo_mode, url=EGRESS_URLS[0])
        if not self.proxy or self.geo_mode in ('explicit-wins', 'session-location'):
            settings.update(locale='en-US', timezoneId=timezone_id,
                            geolocation={'latitude': lat, 'longitude': lon})
        tab, attempts = self._create_tab(settings)
        if self.proxy:
            try:
                self.verify_proxy_egress(tab, direct)
                if attempts > 1:
                    self.egress_evidence['probe_attempts'] = attempts
                if self.geo_mode == 'session-location':
                    # Verify on the HTTPS echo page, before visiting the restaurant.
                    observed = self.evaluate(tab, LOCATION_JS, timeout=12)
                    expected = {'point': [lat, lon], 'locale': 'en-US', 'timezone': timezone_id}
                    if observed != expected:
                        raise BrowserProfileError('Browser location, locale or timezone did not match the job')
                    self.egress_evidence['location'] = observed
                if self.watch and url not in EGRESS_URLS:
                    verified = bool((self.egress_evidence or {}).get("verified"))
                    if self.server == access.HEADED and verified:
                        # Bind a possible retained review to this exact verified tab.
                        self.watch.verified_tab_sha256 = hashlib.sha256(tab.encode()).hexdigest()
                    access.journal(self.watch.context, "egress_verified", verified=verified)
                try:
                    navigation = {"url": url}
                    if observe_grubhub_pickup:
                        navigation["observeGrubhubPickup"] = observe_grubhub_pickup
                    response = self._post(f'/tabs/{tab}/navigate', navigation)
                    if observe_grubhub_pickup and response.get("observingPickup") is True:
                        self.pickup_observer_tab = tab
                except requests.RequestException:
                    # A timed-out navigation can leave a visible interstitial.
                    if self.watch and url not in EGRESS_URLS:
                        self._check_access(tab, force=True)
                    raise
                self.route_verified = True
                if self.watch and url not in EGRESS_URLS:
                    self._check_access(tab, observe=True)
            except BaseException:
                self.close_tab(tab)
                raise
        return tab

    def pickup_observation(self, tab: str) -> dict:
        if not self.route_verified or getattr(self, "pickup_observer_tab", None) != tab:
            return {"error": "observer_unavailable"}
        return self._post(f"/tabs/{tab}/pickup-observation", {}, timeout=8)["result"]

    def verify_proxy_egress(self, tab: str, direct_ip: str) -> str:
        """Check the same browser context before it can reach a target site."""
        self.egress_evidence = None
        direct = parse_ip(direct_ip)
        if not self.proxy or direct is None:
            raise ProxyVerificationError('Proxy egress verification requires a proxy and valid direct IP')
        for _ in range(15):
            try:
                observed = parse_ip(self.evaluate(tab, 'document.body.innerText.trim()', timeout=15))
            except requests.RequestException:
                observed = None
            if observed:
                if observed == direct:
                    raise BrowserProfileError(
                        'Proxy egress verification failed: browser IP matches this process\'s direct egress')
                self.egress_evidence = {
                    'verified': True, 'method': 'browser_ip_echo_vs_direct',
                    'browser_sha256': hashlib.sha256(observed.encode()).hexdigest(),
                    'direct_sha256': hashlib.sha256(direct.encode()).hexdigest(),
                    'verified_at': datetime.now(timezone.utc).isoformat(),
                }
                return observed
            time.sleep(.5)
        raise BrowserProfileError('Proxy egress verification failed: no parseable browser IP')

    def current_tab(self) -> str | None:
        """Read live tab IDs; an unavailable service is not an empty session."""
        response = requests.get(f'{self.server}/tabs',
                                params={'userId': self.user_id}, timeout=15)
        response.raise_for_status()
        tabs = response.json().get('tabs') or []
        tab = (tabs[0].get('tabId') or tabs[0].get('id')) if tabs else None
        if tab and self.watch:
            # DoorDash can transfer a verified open tab to a harvest subprocess.
            self._check_access(tab, force=True, observe=tab != self._watched_tab)
        return tab

    def wait(self, tab: str, timeout_ms: int = 15000) -> None:
        path = f'/tabs/{tab}/wait'
        if not self.watch or self._watched_tab != tab:
            self._post(path, {'timeout': timeout_ms})
            return
        # REST serializes actions on the session. Yield between short local
        # waits so the observer can read the page even during network activity.
        deadline = time.monotonic() + timeout_ms / 1000
        interval = int(access.PAGE_CHALLENGE_POLL_S * 1000)
        while (remaining := deadline - time.monotonic()) > 0:
            budget = max(1, min(interval, int(remaining * 1000)))
            if self._post(path, {'timeout': budget}).get('ready') is not False:
                break

    def evaluate(self, tab: str, expression: str, timeout: int = 90) -> Any:
        """Evaluate with an HTTP timeout in seconds, preserving scalar strings."""
        data = self._post(f'/tabs/{tab}/evaluate', {'expression': expression}, timeout=timeout)
        if data.get('truncated'):
            raise RuntimeError('Camoufox REST returned truncated evaluation data')
        value = data.get('result')
        # Older extraction snippets JSON.stringify arrays/objects. Keep scalar
        # strings (including "true" or "123") in their native string form.
        if isinstance(value, str) and value.lstrip().startswith(('[', '{')):
            try:
                return json.loads(value)
            except ValueError:
                pass
        return value

    def click(self, tab: str, selector: str, *, timeout_ms: int | None = None) -> None:
        payload: dict[str, Any] = {'selector': selector}
        if timeout_ms is not None:
            payload['timeout'] = timeout_ms
        self._post(f'/tabs/{tab}/click', payload)

    def scroll(self, tab: str, amount: int, direction: str = 'down') -> None:
        self._post(f'/tabs/{tab}/scroll', {'direction': direction, 'amount': amount})

    def press(self, tab: str, key: str) -> None:
        self._post(f'/tabs/{tab}/press', {'key': key})

    def refresh(self, tab: str) -> None:
        self._post(f'/tabs/{tab}/refresh', {})

    def screenshot(self, tab: str) -> bytes:
        response = requests.get(f'{self.server}/tabs/{tab}/screenshot',
                                params={'userId': self.user_id}, timeout=90)
        response.raise_for_status()
        return response.content

    def close_tab(self, tab: str, *, strict: bool = False) -> None:
        if self._watched_tab == tab:
            self.end_observation()
        if self.watch and access.retained(self.watch.context):
            return
        try:
            response = requests.delete(f'{self.server}/tabs/{tab}',
                                       params={'userId': self.user_id}, timeout=30)
            response.raise_for_status()
        except requests.RequestException:
            if strict:
                raise
            # Do not mask the capture error or tear down other tabs in this profile.
            pass

    def close_session(self, *, strict: bool = False) -> None:
        """Explicitly release all contexts for this profile, preserving disk state."""
        self.end_observation()
        if self.watch and access.retained(self.watch.context):
            return
        try:
            response = requests.delete(f'{self.server}/sessions/{self.user_id}', timeout=30)
            response.raise_for_status()
        except requests.RequestException:
            if strict:
                raise
            pass
