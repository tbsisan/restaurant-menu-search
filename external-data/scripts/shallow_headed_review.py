"""Passively check retained, verified tabs while an attended shallow batch is running."""
import hashlib
import re
import time
from urllib.parse import urlsplit

import requests

import menu_challenge_policy as policy
import menu_challenge_watch as access
import menu_harvest_orchestrator_core as core
import shallow_observer as observer
from shallow_catalog import listing_key
from shallow_harvest import validated_provider_url

POLL_SECONDS = 5
PROBE = r"""(() => {
 const page = """ + access.PROBE + r""";
 const store = """ + observer.PROBE + r""";
 const text = (document.body?.innerText || '').trim();
 return {page, store, url:location.origin+location.pathname,
   loaded:document.readyState==='complete',
   menu:/\$\s?\d|\bbrowse menu\b/i.test(text),
   limit:/^too many requests\b/i.test(text)};
})()"""
READ_ERRORS = (requests.RequestException, ValueError, KeyError, TypeError, AttributeError)


def eligible(state, provider, path):
    """Require a finished headed trial belonging to this batch and this incident."""
    hold = state.get("provider_challenges", {}).get(provider, {})
    ctx = hold.get("context", {})
    if (state.get("unattended_until") or hold.get("phase") != "manual"
            or hold.get("reason") != "unresolved" or hold.get("profiles")
            or not ctx.get("headed") or ctx.get("unattended") or not ctx.get("route")
            or ctx.get("server") != access.HEADED or ctx.get("provider") != provider
            or ctx.get("directory") != str(access.directory(path))
            or hold.get("trial") != ctx.get("visit")):
        return None
    job = next((j for j in reversed(state["history"]) if j.get("access") == ctx), None)
    if not job or job.get("status") != "challenge_timeout" or job["target_key"] != ctx["target"]:
        return None
    event = job["access_event"]
    if event.get("event") == "unresolved" and event.get("review_tab_sha256"):
        return hold, event["review_tab_sha256"]


def matches(target, url):
    try:
        provider = target["provider"]
        validated_provider_url(provider, url)
        return listing_key(provider, url) == listing_key(provider, target["url"])
    except (ValueError, KeyError, TypeError, AttributeError):
        return False


def read(ctx, digest, target):
    """No navigation or interaction. Only inspect the tab that passed browser egress."""
    user = dict(userId=ctx["profile"])
    with observer.local_session() as session:
        def get(path, **params):
            response = session.get(access.HEADED + path, params=params, timeout=2, allow_redirects=False)
            response.raise_for_status()
            return response.json()

        health = get("/health")
        if health.get("backend") != "official-camoufox" or health.get("headless") is not False:
            return "service_changed", None
        tabs = get("/tabs", **user)["tabs"]
        tab = next((t for t in tabs if re.fullmatch("[0-9a-f]{32}", t["tabId"])
                    and hashlib.sha256(t["tabId"].encode()).hexdigest() == digest), None)
        if not tab:
            return "tab_missing", None
        if not observer.allowed(urlsplit(tab["url"]).hostname, ctx["provider"]):
            return "waiting", None
        response = session.post(access.HEADED + "/tabs/" + tab["tabId"] + "/evaluate",
                                json=dict(user, expression=PROBE, timeout=2000),
                                timeout=3, allow_redirects=False)
        response.raise_for_status()
        result = response.json()["result"]
    page, store = result["page"], result["store"]
    kind = access.classify(page)
    if result["limit"] or kind == "rate_limited":
        return "rate_limited", None
    if kind == "access_denied" or store["refused"] or page["denied"] or page["status"] == 401:
        return "access_denied", None
    if (kind or not access.ready(page) or not result["loaded"] or store["prompt"]
            or not store["content"] or not result["menu"] or not matches(target, result["url"])):
        return "waiting", None
    return "clear", tab["tabId"]


def close_review(ctx, tab):
    # Deleting only this tab releases its session when it was the last one.
    try:
        with observer.local_session() as session:
            response = session.delete(access.HEADED + "/tabs/" + tab, params=dict(userId=ctx["profile"]),
                                      timeout=3, allow_redirects=False)
            response.raise_for_status()
    except requests.RequestException:
        access.journal(ctx, "review_tab_cleanup_failed")


class Reviews:
    def __init__(self, path, roster):
        self.path = path
        self.roster = roster
        self.pending = set()
        self.last_clear = set()
        self.due = 0

    def delay(self, normal):
        return min(normal, max(0, self.due - time.monotonic())) if self.pending else normal

    def poll(self, state):
        self.pending = {p for p in state.get("provider_challenges", {})
                        if (trial := eligible(state, p, self.path))
                        and trial[0]["context"]["target"] in self.roster}
        if not self.pending:
            self.last_clear.clear()
            self.due = 0
            return state
        if time.monotonic() < self.due:
            return state
        self.due = time.monotonic() + POLL_SECONDS
        clear = set()
        for provider in sorted(self.pending):
            # An operator release may have been applied along with another decision.
            trial = eligible(state, provider, self.path)
            if not trial:
                self.pending.discard(provider)
                continue
            hold, digest = trial
            ctx = hold["context"]
            try:
                status, tab = read(ctx, digest, self.roster[ctx["target"]])
            except READ_ERRORS:
                continue  # A failed read breaks the streak. Never navigate to recover.
            if status == "waiting":
                continue
            if status == "clear":
                key = (hold["cycle"], ctx["visit"], digest)
                if key not in self.last_clear:
                    clear.add(key)
                    continue
            state = self.decide(provider, hold, digest, status, tab)
            self.pending.discard(provider)
        self.last_clear = clear
        return state

    def decide(self, provider, hold, digest, status, tab):
        # Browser I/O stays outside the scheduler lock. A concurrent operator
        # release or a different incident invalidates both samples.
        ctx = hold["context"]
        with core.scheduler_lock(self.path, True):
            current = core.read_state(self.path)
            changed = policy.apply_resumes(current)
            if eligible(current, provider, self.path) != (hold, digest):
                if changed:
                    core.write_state(self.path, current)
                return current
            if status == "clear":
                policy.release(current, provider, ctx, "headed_late_clear")
            else:
                policy.pause(policy.holds(current)[provider], ctx, status)
            core.write_state(self.path, current)
        if tab:
            close_review(ctx, tab)
        return current
