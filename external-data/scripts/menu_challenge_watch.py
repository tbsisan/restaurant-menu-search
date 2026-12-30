"""Passive, per-visit access observations shared by the supervised menu browsers."""
from __future__ import annotations

import contextlib
import datetime as dt
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import time
import uuid

import requests

from menu_browser_interactions import PAGE_CHALLENGE_POLL_S, PAGE_CHALLENGE_TIMEOUT_S, page_challenge_signal

PROVIDERS = ("doordash", "toast", "grubhub", "ubereats", "clover", "beyondmenu")
ENV = "MENU_HARVEST_VISIT"
NORMAL = "http://localhost:9377"
HEADED = "http://127.0.0.1:9389"
TERMINAL = {"unresolved", "access_denied", "rate_limited"}
EXIT_BLOCKED = 78


def failure_kind(event):
    return "challenge_timeout" if event == "unresolved" else event

# Return classifications only. A CAPTCHA script, invisible widget, menu item
# mentioning robots or a failed image request cannot establish a page challenge.
PROBE = r"""(() => {
 const visible = el => el.getClientRects().length > 0 &&
    el.checkVisibility({visibilityProperty:true,opacityProperty:true});
 const any = sel => [...document.querySelectorAll(sel)].some(visible);
 const prompts = [...document.querySelectorAll('[role="dialog"],[aria-modal="true"],h1')]
   .filter(visible).map(e=>e.innerText.trim().slice(0,350));
 const body = (document.body?.innerText||'').trim().slice(0,260);
 const manual = any('#px-captcha,iframe[src*="challenges.cloudflare.com"],iframe[src*="hcaptcha.com/captcha"],iframe[src*="recaptcha/api2/bframe"]');
 const modal = prompts.concat(body).some(t =>
    /verify (that )?you('re| are) (a )?human|confirm (that )?you('re| are) (not a robot|human)|are you (a robot|human)|press (and|&) hold to (verify|confirm)|complete the security check/i.test(t));
 return {title:document.title.slice(0,160), url:location.href.includes('__cf_chl_')?'__cf_chl_':'',
   status:performance.getEntriesByType('navigation')[0]?.responseStatus||0, manual, modal,
   spinner:/^(checking (your browser|if the site connection|if you are human)|just a moment|verifying you are human)/i.test(body),
   denied:/^(access denied|403 forbidden|request blocked)\b/i.test(body),
   ready:!!body && location.protocol==='https:' && document.readyState!=='loading'
          && !document.documentURI.startsWith('about:')};
})()"""


def classify(page):
    """Separate a visible interstitial from a plain denial or rate limit."""
    status = page.get("status")
    if status == 429:
        return "rate_limited"
    signal = page_challenge_signal(page.get("url"), page.get("title"))
    if page.get("manual"):
        return "verification_widget"
    if page.get("modal"):
        return "verification_prompt"
    if page.get("spinner") or (signal and signal != "access denied"):
        return "challenge_page"
    if signal == "access denied" or page.get("denied") or status in (401, 403):
        return "access_denied"
    return None


def timestamp():
    return dt.datetime.now(dt.timezone.utc).isoformat(timespec="milliseconds")


def ready(page):
    # A gateway error or a partially loaded document cannot prove recovery.
    return bool(page.get("ready")) and (page.get("status") or 0) < 400


def journal(context, event, **fields):
    """Append one bounded JSON line. No URLs, proxy endpoints, cookies or page text."""
    row = {k: v for k, v in context.items() if k not in ("directory", "server")}
    row.update(at=timestamp(), event=event, **fields)
    directory = Path(context["directory"])
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    data = (json.dumps(row, separators=(",", ":")) + "\n").encode()
    fd = os.open(directory/"challenges.jsonl", os.O_CREAT | os.O_APPEND | os.O_WRONLY, 0o600)
    try:
        if os.write(fd, data) != len(data):
            raise OSError("Incomplete challenge log write")
    finally:
        os.close(fd)
    return row


def notify(context, message):
    label = f"{context['provider']} · {context['restaurant']} · {context['route']} / {context['profile']}"
    try:
        subprocess.run(["notify-send", "--urgency=critical", "--app-name=Menu harvest",
                        "--", label, message], timeout=4, check=True, capture_output=True)
    except (OSError, subprocess.SubprocessError):
        print("Desktop notification failed: " + message, file=sys.stderr, flush=True)
        journal(context, "notification_failed")


def directory(state_path):
    return Path(state_path).resolve().with_suffix(".access")


def visit_context(state_path, target, mode, profile, route, *, headed=False):
    return dict(directory=str(directory(state_path)), visit=uuid.uuid4().hex,
                provider=target.provider.name, target=target.key, restaurant=target.name, mode=mode,
                profile=profile, route=route, headed=headed, server=HEADED if headed else NORMAL)


@contextlib.contextmanager
def launching(context):
    # Launchers synchronously spawn workers in the single-threaded dispatch loop.
    # Their scraper subprocesses inherit the context, including DD's separate open.
    previous = os.environ.pop(ENV, None)
    if context:
        os.environ[ENV] = json.dumps(context)
    try:
        yield
    finally:
        os.environ.pop(ENV, None)
        if previous is not None:
            os.environ[ENV] = previous


def current(profile):
    if ENV not in os.environ:
        return None
    value = json.loads(os.environ[ENV])
    if (value["profile"] != profile or value["server"] != (HEADED if value["headed"] else NORMAL)
            or not re.fullmatch(r"[0-9a-f]{32}", value["visit"])):
        raise RuntimeError("Mismatched supervised browser visit")
    return value


def signal_path(context):
    return Path(context["directory"]) / (context["visit"] + ".json")


def latest(context):
    if context:
        try:
            return json.loads(signal_path(context).read_text())
        except FileNotFoundError:
            pass
    return {}


def retained(context):
    return bool(context and context["headed"] and latest(context).get("event") in TERMINAL)


def signal(context, event, **fields):
    row = journal(context, event, **fields)
    path = signal_path(context)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(row))
    tmp.replace(path)
    if event != "page_seen":
        print(f"Access {event}: {context['provider']} {context['restaurant']} "
              f"route={context['route']} profile={context['profile']} {fields}", file=sys.stderr, flush=True)
    return row


class AccessStop(SystemExit):
    """Stop nested provider retry loops. The scheduler reads the durable event."""
    def __init__(self):
        super().__init__(EXIT_BLOCKED)


class Watch:
    def __init__(self, context):
        self.context = context
        self.next_probe = 0.0
        previous = latest(context).get("event")
        self.observed = previous in ("page_seen", "headed_page_clear", "cleared")
        self.stopped = previous in TERMINAL

    def record_stop(self, event, **fields):
        self.stopped = True
        signal(self.context, event, **fields)
        if self.context["headed"]:
            message = "Headed check needs review. Provider paused until resumed. Browser left open."
        elif event == "unresolved":
            message = "Challenge did not clear in 60s. Provider cooling down for 10 minutes."
        else:
            message = "Access issue needs review: " + event.replace("_", " ")
        notify(self.context, message)

    def stop(self, event, **fields):
        self.record_stop(event, **fields)
        raise AccessStop()

    def check(self, read, *, force=False):
        if self.stopped:
            raise AccessStop()
        if not force and time.monotonic() < self.next_probe:
            return
        self.next_probe = time.monotonic() + PAGE_CHALLENGE_POLL_S
        page = read(5)
        kind = classify(page)
        if not kind:
            if not self.observed and ready(page):
                signal(self.context, "headed_page_clear" if self.context["headed"] else "page_seen",
                       http_status=page.get("status"))
                self.observed = True
            return
        started = time.monotonic()
        if kind in ("access_denied", "rate_limited"):
            self.stop(kind, http_status=page.get("status"), wait_s=0)
        signal(self.context, "detected", kind=kind, http_status=page.get("status"))
        while True:
            remaining = started + PAGE_CHALLENGE_TIMEOUT_S - time.monotonic()
            if remaining <= 0:
                self.stop("unresolved", kind=kind, wait_s=round(time.monotonic()-started, 2))
            time.sleep(min(remaining, PAGE_CHALLENGE_POLL_S))
            remaining = started + PAGE_CHALLENGE_TIMEOUT_S - time.monotonic()
            if remaining <= 0:
                continue
            try:
                page = read(min(5, remaining))
            except requests.RequestException:
                # A navigation can interrupt a read. Never treat this as clearance.
                continue
            observed = classify(page)
            elapsed = round(time.monotonic()-started, 2)
            if observed in ("access_denied", "rate_limited"):
                self.stop(observed, http_status=page.get("status"), wait_s=elapsed)
            if not observed and ready(page) and elapsed <= PAGE_CHALLENGE_TIMEOUT_S:
                signal(self.context, "cleared", kind=kind, wait_s=elapsed)
                self.observed = True
                self.next_probe = time.monotonic() + PAGE_CHALLENGE_POLL_S
                return
            if observed and observed != kind:
                kind = observed
                signal(self.context, "changed", kind=kind, wait_s=elapsed)


def report(state_path):
    """Count visits, not polling attempts or repeated challenge transitions."""
    path = directory(state_path) / "challenges.jsonl"
    print(f"Challenge log {path}")
    if not path.exists():
        print("No observations recorded.")
        return 0
    groups = {}
    with path.open() as source:
        for line in source:
            if not line.endswith("\n"):
                break  # An active writer may still be finishing the last line.
            row = json.loads(line)
            key = (row["provider"], row["route"] or "-", row["profile"], row["headed"])
            visits = groups.setdefault(key, {})
            events = visits.setdefault(row["visit"], {})
            events.setdefault(row["event"], row["at"])
    print("provider route profile mode | observed challenged cleared unresolved denied limited unobserved")
    for (provider, route, profile, headed), visits in sorted(groups.items()):
        signals = {"detected", "page_seen", "headed_page_clear", "cleared"} | TERMINAL
        seen = sum(not signals.isdisjoint(events) for events in visits.values())
        challenged = sum(not {"detected", "unresolved", "cleared"}.isdisjoint(events) for events in visits.values())
        counts = [challenged] + [sum(kind in events for events in visits.values())
                                for kind in ("cleared", "unresolved", "access_denied", "rate_limited")]
        print(provider, route, profile, "headed" if headed else "normal", "|",
              seen, *counts, len(visits) - seen)
        # A successful visible check is on a different route and browser
        # store. Only compare later visits to this exact combination.
        last_timeout = None
        for events in visits.values():
            first = next((at for event, at in events.items() if event in signals), None)
            if last_timeout and first:
                elapsed = dt.datetime.fromisoformat(first) - last_timeout
                if elapsed.total_seconds() >= 0:
                    observed = next((kind for kind in ("unresolved", "access_denied", "rate_limited",
                                                       "cleared", "detected") if kind in events),
                                    "no challenge observed")
                    print(f"  Next observation after timeout (+{elapsed.total_seconds()/60:.1f} min) {observed}")
                    last_timeout = None
            if "unresolved" in events:
                last_timeout = dt.datetime.fromisoformat(events["unresolved"])
        if last_timeout:
            print("  No later observation on this combination yet.")
    return 0
