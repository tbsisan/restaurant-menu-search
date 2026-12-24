"""Check one rendered Uber Eats pickup time without selecting or submitting it."""
import re
from urllib.parse import urlsplit

# Only schedule openers and date tabs are clicked. A time is tested using
# Playwright's actionability trial. No time selection, confirmation or cart.
_OPENER = re.compile(r"^(?:pick ?up now|schedule (?:a )?pickup|schedule for later|pick ?up later)$", re.I)
_DIALOG = '[role="dialog"]:visible, [aria-modal="true"]:visible'
_PASSIVE_NOTICE = """el => {
    const panel = el.closest('#privacy-cookie-banners-root');
    return !!panel && getComputedStyle(panel).position === 'fixed' &&
        !el.closest('[aria-modal="true"], dialog[open]') &&
        !!panel.querySelector('button[data-tracking-name="cookie-preferences-sloo-opt-in"]') &&
        !!panel.querySelector('button[data-tracking-name="cookie-preferences-sloo-opt-out"]');
}"""
_DATE = '[role="tab"]:visible, [role="radio"]:visible, button[aria-pressed]:visible'
_SELECTED = '[aria-selected="true"], [aria-checked="true"], [aria-pressed="true"]'
_OPTION = '[role="radio"]:visible, [role="option"]:visible, button:visible, label:visible'
_RESTRICTED = re.compile(
    r"^(?:currently unavailable|not accepting (?:online )?orders(?: right now)?|"
    r"pick ?up (?:unavailable|not available)|asap only|temporarily closed)[.!]?$", re.I)
_WAIT = 4000


def date_label(day):
    return f"{day:%b} {day.day}"


def option_label(text):
    return re.sub(r"\s+", "", text).replace("–", "-").upper()


def _time_pattern(labels):
    # Compare both endpoints of the exact accessibility label. Neither a lone
    # time nor an unrelated delivery time in the background can satisfy it.
    times = [re.escape(label).replace(r"\-", r"\s*[–-]\s*") for label in labels]
    pattern = "|".join(times).replace("AM", r"\s*AM").replace("PM", r"\s*PM")
    return re.compile(r"^(?:" + pattern + r")$", re.I)


def check_picker(page, uid, day, options, check_page):
    """Read a single visible pickup dialog. Only dismiss a dialog this call opened."""
    from playwright.sync_api import TimeoutError as PlaywrightTimeout

    label = date_label(day)
    result = {"store_id": uid, "day": day.isoformat(), "ready": False, "dismissed": True}
    dialog = page.locator(_DIALOG)
    opened = False

    def safe():
        mode = check_page()  # Recheck origin, UUID, mode, challenges and refusals.
        if mode["selected"] != ["PICKUP"]:
            result["status"] = "mode_unverified"
            return False
        result["mode"] = "PICKUP"
        restriction = page.get_by_text(_RESTRICTED).filter(visible=True)
        if mode.get("ordering_banner") or restriction.count():
            result["restriction"] = mode.get("ordering_banner") or restriction.first.inner_text(timeout=_WAIT)
            result["status"] = "restricted"
            return False
        return True

    def click(control):
        control.hover(timeout=_WAIT)
        page.wait_for_timeout(550)
        if not safe():
            return False
        control.click(timeout=_WAIT)
        return True

    def inspect():
        nonlocal opened, dialog
        if not safe():
            return
        result["timezone"] = page.evaluate("Intl.DateTimeFormat().resolvedOptions().timeZone")
        if result["timezone"] != "America/Detroit":
            return "timezone_unverified"
        if dialog.count():
            # The US cookie panel is labeled as a dialog. Leave both choices
            # untouched. Normal Playwright hit testing still blocks overlap.
            if dialog.count() != 1 or not dialog.evaluate(_PASSIVE_NOTICE, timeout=_WAIT):
                return "existing_dialog"
            result["passive_notice"] = True
            dialog = page.locator('[role="dialog"]:visible:not(#privacy-cookie-banners-root)'
                                  ':not(#privacy-cookie-banners-root *), [aria-modal="true"]:visible')
            if dialog.count():
                return "existing_dialog"
        result["ready"] = True
        opener = page.locator('button:visible, a:visible, [role="button"]:visible').filter(has_text=_OPENER)
        if not opener.count():
            return "missing_opener"
        if opener.count() != 1 or not opener.is_enabled():
            return "ambiguous_or_disabled_opener"
        href = opener.get_attribute("href")
        if href and href not in ("#", urlsplit(page.url).path):
            return "unverified_link"
        if opener.evaluate("""e => !!e.closest('form, [form], [formaction], [data-testid^="store-item-"], [target]')"""):
            return "unverified_opener"
        if not click(opener):
            return
        dialog.first.wait_for(state="visible", timeout=_WAIT)
        opened = True
        result["dismissed"] = False
        if not safe():
            return
        if (dialog.count() != 1
                or dialog.get_by_text("Schedule pickup", exact=True).filter(visible=True).count() != 1):
            return "unexpected_dialog"
        pattern = re.compile(r"^(?:(?:Tomorrow|Today|" + day.strftime("%a") + r")[,\s]*)?"
                             + re.escape(label) + r"$", re.I)
        tab = dialog.locator(_DATE).filter(has_text=pattern)
        if not tab.count():
            return "missing_date"
        if tab.count() != 1 or not tab.is_enabled():
            return "ambiguous_or_disabled_date"
        selected = tab.and_(page.locator(_SELECTED))
        if not selected.count():
            if tab.evaluate("e => !!e.closest('form, [form], [formaction], a')") or not click(tab):
                return "unverified_date_control"
            selected.wait_for(state="visible", timeout=_WAIT)
        result["date_label"] = label
        if not safe():
            return
        times = dialog.locator(_OPTION).filter(has_text=_time_pattern(options))
        if not times.count():
            return "missing_option"
        option = times.first
        # A visible label may still point to a disabled input or no input.
        if not option.is_enabled() or option.evaluate("""e => e.tagName === 'LABEL' &&
            (!e.control || e.control.matches(':disabled, [aria-disabled=true]'))"""):
            return "disabled_option"
        option.click(trial=True, timeout=_WAIT)
        observed = option_label(option.inner_text(timeout=_WAIT))
        if (safe() and selected.count() == 1 and observed in options
                and option.is_visible() and option.is_enabled()):
            result["option"] = observed
            return "actionable"
        return "picker_changed"

    try:
        result["status"] = inspect() or result["status"]
    except PlaywrightTimeout:
        result["status"] = "picker_timeout"
    finally:
        if opened and dialog.count() == 1 and safe():
            try:
                page.keyboard.press("Escape")
                dialog.wait_for(state="hidden", timeout=_WAIT)
                result["dismissed"] = True
                check_page()
            except PlaywrightTimeout:
                result.update(status="dismiss_failed", dismissed=False)
    return result
