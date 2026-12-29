"""Toast selectors/ownership over the shared bounded native interaction helpers."""
import json
import uuid

from menu_browser_interactions import (
    browser_read_failure as browser_read_failure,
    InteractionError, close_dialog, dismiss_blockers, poll_until, scroll_into_view, wait_for_page_challenge,
)


def wait_for_toast_challenge(read, challenged, initial, *, timeout_s=None):
    return wait_for_page_challenge(read, challenged, initial, provider='Toast', timeout_s=timeout_s)


# Toast may remove its global after hydration. Both menu and pickup checks
# can still read the embedded initializer without executing arbitrary scripts.
ORDERING_STATE_JS = r"""(() => {
  let state = window.__OO_STATE__;
  if (!state?.ROOT_QUERY) {
    for (const script of document.scripts) {
      const text = script.textContent || '';
      const match = text.match(/^\s*window\.__OO_STATE__\s*=\s*/m);
      if (!match) continue;
      const json = text.slice(match.index + match[0].length);
      // More assignments can follow on the same script. Find the end
      // of the JSON object without evaluating the page's code.
      let depth = 0, quoted = false;
      for (let i = 0; i < json.length; i++) {
        const c = json[i];
        if (quoted && c === '\\') { i++; continue; }
        if (c === '"') quoted = !quoted;
        if (quoted) continue;
        if (c === '{') depth++;
        if (c === '}' && --depth === 0) {
          try { state = JSON.parse(json.slice(0, i + 1)); } catch {}
          break;
        }
      }
      break;
    }
  }
  return state;
})()"""

ANY_DIALOG_OPEN_JS = "Boolean(document.querySelector('[role=dialog]'))"
ITEM_DIALOG_SELECTOR = '[role="dialog"].itemModalWrapper, [role="dialog"][aria-labelledby="menu-item-modal-header"]'
OWNED_DIALOG_ATTRIBUTE = 'data-toast-scraper-dialog'

# Legacy links contain their own text. Newer cards put the item ID on a
# dialog button beside the text and a separate, unrelated quick-add control.
ITEM_CONTROL_SELECTOR = (
    'a[data-testid^="add-to-cart-"], '
    '[data-testid="menu-item-card"] button[data-testid^="add-to-cart-"]'
)

# Walk in document order so the inventory and native dialog picker always
# agree on section ownership, even when Featured Items repeats a regular item.
# When Toast omits a redundant h3 for a sole child named like its parent menu,
# the group's <section id="menuGroup-<uuid>"> still carries the exact UUID and
# sits inside the parent <div id="menu-..."> carrying the visible <h2> title.
MENU_DOM_JS = r"""
(() => {
  const items = [], headings = [];
  let heading = null;
  for (const node of document.querySelectorAll('h3, section[id^="menuGroup-"], ' + __CONTROLS__)) {
    if (node.matches('section[id^="menuGroup-"]')) {
      const m = node.id.match(/^menuGroup-([a-f0-9-]+)$/i);
      if (!m || node.querySelector('h3[id^="menuGroup-"][id$="-heading"]')) continue;
      const menuWrap = node.closest('[id^="menu-"]');
      const h2 = menuWrap?.querySelector('h2');
      const name = h2?.textContent.trim() || null;
      if (name) {
        heading = { name, section_id: m[1] };
        headings.push(heading);
      }
      continue;
    }
    if (node.matches('h3')) {
      if (node.closest('a[data-testid^="add-to-cart-"], [data-testid="menu-item-card"]')) continue;
      heading = {
        name: node.textContent.trim(),
        section_id: node.id.match(/^menuGroup-([a-f0-9-]+)-heading$/i)?.[1] || null
      };
      headings.push(heading);
      continue;
    }
    const card = node.matches('a') ? node : node.closest('[data-testid="menu-item-card"]');
    items.push({
      control: node, card,
      item_id: node.getAttribute('data-testid').slice('add-to-cart-'.length),
      section: heading?.name ?? null,
      section_id: heading?.section_id ?? null
    });
  }
  return {items, headings};
})()
""".strip().replace('__CONTROLS__', json.dumps(ITEM_CONTROL_SELECTOR))

PREPARE_ITEM_FOR_CLICK_JS = r"""
((itemId, section) => { /* toast-item-target */
  const matches = __MENU_DOM__.items.filter(item => item.item_id === itemId);
  const item = matches.find(item => item.section === section) || matches[0];
  if (!item) return {found:false};
  const {control, card} = item;
  const rect = control.getBoundingClientRect(), h = innerHeight;
  const opener = control.matches('a') ? 'a' : '[data-testid="menu-item-card"] button[aria-haspopup="dialog"]';
  const selector = opener + '[data-testid="' + CSS.escape('add-to-cart-' + itemId) + '"]';
  const index = Array.from(document.querySelectorAll(selector)).indexOf(control);
  if (index < 0) return {found:false};
  return {found:rect.width>0 && rect.height>0, visible:rect.top>=60 && rect.bottom<=h-20,
    direction:rect.top<60?'up':'down', amount:Math.max(120, Math.abs(rect.top-h*.3)),
    selector:selector+' >> nth='+index,
    name:card.querySelector('.headerText')?.textContent.trim() || ''};
})(%s, %s)
""".strip().replace('__MENU_DOM__', MENU_DOM_JS)

_OWNED_DIALOG_STATE_JS = r"""
((token, claim) => { /* toast-owned-dialog */
  const ownedSelector = '[data-toast-scraper-dialog="'+token+'"]';
  let dialog = document.querySelector(ownedSelector);
  if (!dialog && claim) {
    const candidates = document.querySelectorAll(__ITEM_SELECTOR__);
    // With no pre-existing dialog and exactly one Toast item surface, this is
    // the result of our opening attempt. Claim its node once, never a replacement.
    if (candidates.length===1) {
      dialog = candidates[0]; dialog.setAttribute('data-toast-scraper-dialog', token);
    }
  }
  if (!dialog) return {present:false, other_dialogs:document.querySelectorAll('[role="dialog"]').length};
  const visible = el => { const r=el.getBoundingClientRect();
    return r.width>0 && r.height>0 && getComputedStyle(el).visibility!=='hidden'; };
  return {present:true,
    title:(dialog.querySelector('#menu-item-modal-header, [data-testid="modal-content"] h1, [data-testid="modal-content"] h2')?.textContent || '').trim(),
    has_content:!!dialog.querySelector('[data-testid="item-modal-root-content"], [data-testid="modal-content"]'),
    can_close:[...dialog.querySelectorAll('[data-testid="modal-close-button"]')].some(visible),
    other_dialogs:[...document.querySelectorAll('[role="dialog"]')].filter(el=>el!==dialog).length};
})(__TOKEN__, __CLAIM__)
""".strip().replace('__ITEM_SELECTOR__', json.dumps(ITEM_DIALOG_SELECTOR))


def _refuse_existing_dialog(client, tab):
    present = client.evaluate(tab, ANY_DIALOG_OPEN_JS)
    if not isinstance(present, bool):
        raise InteractionError('Cannot inspect Toast dialog ownership')
    if present:
        raise InteractionError('Refusing to replace an existing item dialog or other Toast dialog')


def prepare_item_target(client, tab, item_id, section):
    expression = PREPARE_ITEM_FOR_CLICK_JS % (json.dumps(str(item_id)), json.dumps(section or 'Uncategorized'))
    _refuse_existing_dialog(client, tab)
    # A genuinely missing card remains a per-item failure. Malformed geometry
    # or exhausted native scrolling is an interaction failure, never permission
    # to fall back to locator auto-scroll or JavaScript scrolling.
    state = client.evaluate(tab, expression)
    if isinstance(state, dict) and state.get('found') is False:
        return None
    target = scroll_into_view(client, tab, lambda: client.evaluate(tab, expression),
                              before_probe=lambda: _refuse_existing_dialog(client, tab))
    if not isinstance(target.get('selector'), str) or not target['selector']:
        raise InteractionError('Cannot identify visible Toast card')
    return target


def prepare_item_for_click(client, tab, item_id, section):
    """Retain the legacy public boolean helper while using native preparation."""
    return prepare_item_target(client, tab, item_id, section) is not None


def wait_for_menu(client, tab, expression):
    def ready(value):
        return (isinstance(value, list) and bool(value) and
                all(isinstance(entry, dict) for entry in value) and
                any(entry.get('item_id') for entry in value))
    result = poll_until(lambda: client.evaluate(tab, expression), ready=ready, timeout_s=15)
    if not result.ready:
        raise InteractionError('Empty Toast inventory or invalid cards after readiness timeout; existing checkpoint left unchanged')
    return result.value


class ToastItemDialog:
    """Claim only the item node created by our action, and clean up that node."""
    def __init__(self, client, tab):
        self.client = client
        self.tab = tab
        self.token = uuid.uuid4().hex
        self.claimed = False
        self.attempted = False

    def any_open(self):
        return self.client.evaluate(self.tab, ANY_DIALOG_OPEN_JS)

    def read(self):
        expression = _OWNED_DIALOG_STATE_JS.replace('__TOKEN__', json.dumps(self.token)).replace(
            '__CLAIM__', 'false' if self.claimed else 'true')
        state = self.client.evaluate(self.tab, expression)
        if not isinstance(state, dict) or not isinstance(state.get('present'), bool):
            raise InteractionError('Cannot inspect owned Toast item dialog')
        if not self.claimed and not state['present'] and state.get('other_dialogs', 0):
            raise InteractionError('Unrecognized dialog appeared after Toast item click')
        if state['present']:
            if (not isinstance(state.get('title'), str) or
                    not isinstance(state.get('has_content'), bool) or
                    not isinstance(state.get('can_close'), bool) or
                    type(state.get('other_dialogs')) is not int or state['other_dialogs'] < 0):
                raise InteractionError('Malformed owned Toast item dialog state')
            self.claimed = True
        return state

    def open(self, selector):
        _refuse_existing_dialog(self.client, self.tab)
        self.attempted = True
        self.client.click(self.tab, selector)

    def _before_close(self):
        state = self.read()
        if state['present'] and state['other_dialogs']:
            raise InteractionError('Unrecognized dialog blocks owned Toast item cleanup')

    def close(self):
        if not self.attempted:
            return

        def probe():
            state = self.read()
            if not state['present']:
                return None
            self._before_close()
            if not state['can_close']:
                raise InteractionError('Owned Toast close control is unavailable')
            return {'kind': 'toast-owned-item', 'selector':
                    f'[{OWNED_DIALOG_ATTRIBUTE}="{self.token}"] [data-testid="modal-close-button"]:visible >> nth=0'}

        state = self.read()
        if not state['present']:
            return
        if state['can_close']:
            dismiss_blockers(self.client, self.tab, probe, max_actions=1)
        else:
            # A partially opened shell may expose no Close control yet.
            close_dialog(self.client, self.tab, lambda: self.read()['present'],
                         before_press=self._before_close)
