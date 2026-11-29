"""Small official-Camoufox REST transport shared by browser capture scripts."""
from __future__ import annotations

import ipaddress
import hashlib
from datetime import datetime, timezone
import json
import os
import time
from typing import Any, Callable

import requests

from camoufox_rest_health import is_official_backend, read_proxy_environment, validate_proxy_settings

EGRESS_URLS = ('https://icanhazip.com/', 'https://api.ipify.org/')


class ProxyVerificationError(RuntimeError):
    """Browser egress could not be distinguished from the direct connection."""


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
    """Browser transport only; selectors, retries and capture policy belong to callers.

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
        self.server = server.rstrip('/')
        self.user_id = user_id
        self.proxy = read_proxy_environment() if proxy is None else validate_proxy_settings(proxy)
        self.geo_mode = geo_mode if geo_mode is not None else os.environ.get(
            'CAMOUFOX_PROXY_GEO_MODE', os.environ.get('CAMOFOX_PROXY_GEO_MODE', 'proxy-locked'))
        if self.geo_mode not in ('proxy-locked', 'explicit-wins'):
            raise ValueError('CAMOUFOX_PROXY_GEO_MODE must be proxy-locked or explicit-wins')
        self.direct_egress_resolver = direct_egress_resolver or direct_egress_ip
        self.route_verified = False
        self.egress_evidence = None

    def health(self) -> bool:
        return is_official_backend(self.server)

    def _post(self, path: str, body: dict[str, Any], timeout: int = 90) -> dict:
        response = requests.post(self.server + path,
                                 json={'userId': self.user_id, **body}, timeout=timeout)
        response.raise_for_status()
        return response.json()

    def open_tab(self, url: str, lat: float, lon: float, timezone_id: str) -> str:
        self.route_verified = False
        self.egress_evidence = None
        # Guard at the transport boundary as well as in CLI preflight.
        if not self.health():
            raise RuntimeError('Camoufox REST backend official-camoufox is required')
        settings: dict[str, Any] = {'sessionKey': 'default', 'url': url}
        direct = None
        if self.proxy:
            direct = parse_ip(self.direct_egress_resolver())
            if direct is None:
                raise ProxyVerificationError('Cannot determine direct egress; target navigation refused')
            settings.update(proxy=self.proxy, geoMode=self.geo_mode, url=EGRESS_URLS[0])
        if not self.proxy or self.geo_mode == 'explicit-wins':
            settings.update(locale='en-US', timezoneId=timezone_id,
                            geolocation={'latitude': lat, 'longitude': lon})
        try:
            tab = self._post('/tabs', settings)['tabId']
        except requests.HTTPError as exc:
            # The service retains a tab and returns its ID on navigation failure.
            try:
                tab = exc.response.json().get('tabId')
            except (ValueError, AttributeError):
                tab = None
            if tab:
                self.close_tab(tab)
            raise
        if self.proxy:
            try:
                self.verify_proxy_egress(tab, direct)
                self._post(f'/tabs/{tab}/navigate', {'url': url})
                self.route_verified = True
            except BaseException:
                self.close_tab(tab)
                raise
        return tab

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
                    raise ProxyVerificationError(
                        'Proxy egress verification failed: browser IP matches this process\'s direct egress')
                self.egress_evidence = {
                    'verified': True, 'method': 'browser_ip_echo_vs_direct',
                    'browser_sha256': hashlib.sha256(observed.encode()).hexdigest(),
                    'direct_sha256': hashlib.sha256(direct.encode()).hexdigest(),
                    'verified_at': datetime.now(timezone.utc).isoformat(),
                }
                return observed
            time.sleep(.5)
        raise ProxyVerificationError('Proxy egress verification failed: no parseable browser IP')

    def current_tab(self) -> str | None:
        """Read live tab IDs; an unavailable service is not an empty session."""
        response = requests.get(f'{self.server}/tabs',
                                params={'userId': self.user_id}, timeout=15)
        response.raise_for_status()
        tabs = response.json().get('tabs') or []
        return (tabs[0].get('tabId') or tabs[0].get('id')) if tabs else None

    def wait(self, tab: str, timeout_ms: int = 15000) -> None:
        self._post(f'/tabs/{tab}/wait', {'timeout': timeout_ms})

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

    def click(self, tab: str, selector: str) -> None:
        self._post(f'/tabs/{tab}/click', {'selector': selector})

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
        try:
            response = requests.delete(f'{self.server}/sessions/{self.user_id}', timeout=30)
            response.raise_for_status()
        except requests.RequestException:
            if strict:
                raise
            pass
