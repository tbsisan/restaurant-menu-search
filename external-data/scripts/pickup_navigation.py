"""Observe a storefront's own navigation before reading a pickup calendar."""
from __future__ import annotations

from menu_browser_interactions import page_challenge_signal, wait_for_page_challenge


PICKUP_CHALLENGE_SECONDS = 30.0


def _state(response, url, title):
    """Only a recognized automatic interstitial gets a separate wait budget."""
    if response.status == 429:
        return "blocked"
    signal = page_challenge_signal(None, title)
    if signal in ("attention required", "access denied", "verify you are human"):
        return "blocked"
    if isinstance(title, str) and any(x in title.lower() for x in ("captcha", "too many requests")):
        return "blocked"
    if (response.status in (200, 403, 503) and
            (response.headers.get("cf-mitigated") == "challenge"
             or signal in ("just a moment", "checking your browser")
             or page_challenge_signal(url) == "cloudflare_challenge_url")):
        return "pending"
    return "ready" if response.ok else "blocked"


def goto_storefront(page, url, *, timeout, evidence=None):
    """Navigate once. Only a successful main document can replace an initial 403.

    No reload, clicks, challenge interaction or schedule requests here. The adapter
    must still verify the restaurant and fulfillment mode on the resulting page.
    """
    from playwright.sync_api import Error

    documents = []

    def observe(response):
        if response.request.is_navigation_request() and response.frame == page.main_frame:
            documents.append(response)

    page.on("response", observe)
    try:
        first = page.goto(url, wait_until="domcontentloaded", timeout=timeout)
        if first is None:
            return None
        if first.status == 429:
            return first
        state = _state(first, page.url, page.title())
        if state != "pending":
            return first if state == "ready" or not first.ok else None

        def read():
            # Sync Playwright delivers new document events during browser reads.
            try:
                title = page.title()
                current = documents[-1] if documents else first
                if any(r.status == 429 for r in documents):
                    return "blocked"
                if 300 <= current.status < 400:
                    return "pending"
                state = _state(current, page.url, title)
                # The storefront can replace its URL with a canonical slug.
                # The adapter verifies its ID after the document has loaded.
                if state == "ready" and (not title or page.evaluate("document.readyState") == "loading"):
                    return "pending"
                return state
            except Error:
                if page.is_closed():
                    raise
                # A document replacement can interrupt a title read.
                return "pending"

        result = wait_for_page_challenge(read, lambda value: value == "pending", "pending",
                                         provider="Pickup", timeout_s=PICKUP_CHALLENGE_SECONDS)
        final = documents[-1] if documents else first
        outcome = result.value if result.ready else "timeout"
        note = {"initial_status": first.status, "final_status": final.status,
                "outcome": outcome, "elapsed_s": round(result.elapsed_s, 2)}
        if evidence is not None:
            evidence["navigation_wait"] = note
        # The overnight response guard records refusals before goto returns.
        # Describe the exact document so it can reconcile just that response.
        notify = vars(page).get("_pickup_navigation_wait")
        if notify is not None:
            notify(first, note)
        return final if outcome == "ready" and final.ok else None
    finally:
        page.remove_listener("response", observe)
