"""Record unresolved dialog evidence without clicking controls or changing visit outcomes."""
from contextlib import contextmanager
import json
import os
from pathlib import Path
import sys
from urllib.parse import urlsplit

from menu_capture_storage import atomic_json, atomic_write


ENV = "SHALLOW_DIALOG_ATTEMPT"
RECORD = Path("evidence/pickup/dialog.json")
IMAGE = RECORD.with_suffix(".png")
LABELS = {
    "close": "Close", "dismiss": "Dismiss", "not now": "Not now", "browse menu": "Browse menu",
    "switch to pickup": "Switch to pickup", "switch to delivery": "Switch to delivery",
    "continue": "Continue", "sign in": "Sign in", "log in": "Log in", "got it": "Got it",
    "ok": "OK", "ok, got it": "OK, got it", "cancel": "Cancel", "update": "Update",
    "schedule": "Schedule", "schedule my order": "Schedule my order",
}

# Only return known button labels. Free text, input values and addresses stay off the dashboard.
PROBE = r"""(() => {
  const visible = e => {
    const r = e.getBoundingClientRect();
    return r.width > 0 && r.height > 0 && r.right > 0 && r.bottom > 0 &&
      r.x < innerWidth && r.y < innerHeight && e.getAttribute('aria-hidden') !== 'true' &&
      e.checkVisibility({visibilityProperty:true, opacityProperty:true});
  };
  const dialogs = [...document.querySelectorAll(
    'dialog[open],[role="dialog"],[role="alertdialog"],[aria-modal="true"],' +
    '[data-testid="LAYER-MANAGER-MODAL"],[data-testid="LAYER-MANAGER-SHEET"]'
  )].filter(e => visible(e) && (e.innerText.trim() || e.querySelector('button, [role="button"], input')));
  if (!dialogs.length) return null;
  const buttons = [...new Set(dialogs.flatMap(d => [...d.querySelectorAll('button,[role="button"]')]))]
    .filter(e => {
      if (!visible(e)) return false;
      const r = e.getBoundingClientRect();
      const hit = document.elementFromPoint(r.x+r.width/2, r.y+r.height/2);
      return hit === e || e.contains(hit);
    });
  const labels = buttons.map(b => (b.innerText || b.getAttribute('aria-label') || '').trim()
    .replace(/\s+/g,' ').toLowerCase()).filter(t => KNOWN.includes(t));
  return {host:location.hostname, buttons:buttons.length, labels:[...new Set(labels)]};
})()""".replace("KNOWN", json.dumps(list(LABELS)))


@contextmanager
def reviewing(attempt):
    """The provider adapter may launch a separate browser client process."""
    previous = os.environ.get(ENV)
    os.environ[ENV] = str(attempt)
    try:
        yield
    finally:
        if previous is None:
            os.environ.pop(ENV, None)
        else:
            os.environ[ENV] = previous


def capture(client, tab):
    """Best effort at tab teardown. Never replace a worker result with a diagnostic error."""
    if not os.environ.get(ENV) or not client.route_verified or not client.proxy:
        return
    try:
        attempt = Path(os.environ[ENV])
        target = json.loads((attempt / "target.json").read_text())
        ctx = client.watch.context
        if ctx["target"] != target["provider"] + ":" + target["canonical_id"]:
            return
        # A second verified tab can replace an earlier attempt at selecting pickup.
        read(attempt, ctx, discard=True)
        state = client.evaluate(tab, PROBE, timeout=3)
        if not isinstance(state, dict) or state.get("host") != urlsplit(target["url"]).hostname:
            return
        record = dict(visit=ctx["visit"], buttons=state["buttons"],
                      labels=[v for v in state["labels"] if v in LABELS])
        # Reuse the adapter's screenshot if it already captured this failure.
        saved = (attempt / "evidence/pickup/page.png", attempt / "pickup/menus/raw/grubhub-order-failure.png")
        try:
            if not any(path.is_file() for path in saved):
                record["screenshot"] = "failed"
                image = client.screenshot(tab)
                if isinstance(image, bytes) and image.startswith(b"\x89PNG\r\n\x1a\n"):
                    atomic_write(attempt / IMAGE, image)
                    record["screenshot"] = "saved"
        finally:
            atomic_json(attempt / RECORD, record)
    except Exception as exc:
        print("Dialog evidence unavailable:", type(exc).__name__, file=sys.stderr)


def read(attempt, context, *, discard=False):
    """Keep evidence only for a failed visit, never delete provider-owned screenshots."""
    try:
        data = json.loads((attempt / RECORD).read_text())
        if data.get("visit") == context["visit"]:
            if discard:
                if data.get("screenshot") == "saved":
                    (attempt / IMAGE).unlink(missing_ok=True)
                (attempt / RECORD).unlink(missing_ok=True)
            else:
                return data
    except (OSError, ValueError, TypeError, AttributeError, KeyError):
        pass
