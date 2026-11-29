"""Recognize Clover blockers; shared helpers own native click and verification."""
from menu_browser_interactions import dismiss_blockers

BLOCKER_PROBE_JS = r'''(() => {
  const visible = e => {const r=e.getBoundingClientRect();
    return r.width>0 && r.height>0 && getComputedStyle(e).visibility!=='hidden';};
  const dialogs=[...document.querySelectorAll('[role="dialog"]')].filter(visible);
  if (dialogs.length===1 && !dialogs[0].querySelector('[data-testid="item-modal-name"]') &&
      /you can have it delivered!/i.test(dialogs[0].innerText) &&
      [...dialogs[0].querySelectorAll('button')].some(b=>visible(b)&&!b.disabled&&b.innerText.trim()==='Not today'))
    return {kind:'delivery_offer', selector:'[role="dialog"]:has-text("You can have it delivered!") button:text-is("Not today")'};
  // Preserve item dialogs, order/address forms, and all unknown modal types.
  if (dialogs.length) return null;
  return null;
})()'''


def dismiss_known_blockers(client, tab):
    return dismiss_blockers(client,tab,lambda:client.evaluate(tab,BLOCKER_PROBE_JS))
