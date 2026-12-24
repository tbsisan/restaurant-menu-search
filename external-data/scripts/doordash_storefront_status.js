// Only project the storefront identity, service controls and short status lines.
// A requested fulfillmentType or URL query alone does not establish selected mode.
(storeId) => {
  const text = s => (s || '').trim().replace(/\s+/g, ' ');
  const visible = e => e.getClientRects().length && getComputedStyle(e).visibility !== 'hidden';
  const all = selector => [...document.querySelectorAll(selector)].filter(visible);
  const controls = [], modes = new Set();
  for (const e of all('[data-testid^="MenuOrderMethodToggle"], [role=radio], [role=tab], button, [aria-pressed]')) {
    const id = e.getAttribute('data-testid') || '';
    const label = text(e.getAttribute('aria-label') || e.innerText);
    const channel = id.match(/^MenuOrderMethodToggle(Pickup|Delivery)$/i)?.[1] ||
      label.match(/^(pick[ -]?up|delivery)$/i)?.[1];
    if (!channel && !/^(?:order for later|schedule|opens the schedule picker|asap|choose delivery time)/i.test(label)) continue;
    const selected = ['aria-checked','aria-selected','aria-pressed'].some(k => e.getAttribute(k) === 'true');
    const disabled = e.disabled === true || e.getAttribute('aria-disabled') === 'true';
    if (channel && selected) modes.add(disabled ? 'disabled' : channel.toLowerCase().replace(/[ -]/g,''));
    if (controls.length < 12) controls.push({id, label:label.slice(0,100), selected, disabled});
  }
  // An inactive listing can still show a pickup address and a loaded map.
  // Its notice can be mounted separately from the first screen of body text.
  const inactive = /\bis not active[.!]?$|\bnot available on DoorDash right now\b|^this store isn['’]t available[.!]?$/i;
  const status = new Set();
  for (const el of all('[role=dialog], [aria-modal=true], [data-testid^="LAYER-MANAGER-"], h1, h2, h3, [role=heading]')) {
    for (const s of el.innerText.split('\n').map(text)) {
      if (s.length <= 180 && inactive.test(s)) status.add(s);
    }
  }
  for (const el of all('[data-testid^="storeAvailability"], [role=alert], [role=status]')) {
    const s = text(el.innerText);
    if (s && s.length <= 180) status.add(s);
  }
  const header = (document.body?.innerText || '').slice(0,2000);
  // Only keep the gate itself, never address values or suggestions.
  if (/\benter (?:your )?address\s+to see delivery time\b/i.test(header))
    status.add('Enter address to see delivery time');
  for (const line of header.split('\n').map(text)) {
    if (line.length <= 180 && inactive.test(line)) status.add(line);
    if (line.length <= 180 && /^(?:temporarily closed|closed|open now|(?:re)?opens? |unavailable|not accepting|this store is |(?:delivery|pickup)(?: only)?$|delivery time$|ready for pickup$|order for later$)/i.test(line))
      status.add(line);
  }

  // DoorDash serves Apollo and Mosaic layouts. Read only the matched store's
  // header from the JSON chunks. Never execute scripts or retain menu data.
  const chunks = [], headers = [];
  let otherStore = false;
  for (const el of document.scripts) {
    const src = el.textContent.trim();
    if (!src.startsWith('self.__next_f.push(')) continue;
    try {
      const [kind, chunk] = JSON.parse(src.slice(src.indexOf('(')+1,src.lastIndexOf(')')));
      if (kind === 1 && typeof chunk === 'string') chunks.push(chunk);
    } catch {}
  }
  // Flight records can span scripts. A T record ends after its declared
  // UTF-8 bytes, even when the next JSON record follows without a newline.
  function* flightRows(stream) {
    let pos = 0;
    while (pos < stream.length) {
      const separator = stream.indexOf(':', pos);
      if (separator < 0) return;
      pos = separator + 1;
      if (stream[pos] === 'T') {
        const end = stream.indexOf(',', pos + 1);
        if (end < 0) return;
        const hex = stream.slice(pos + 1, end);
        if (!/^[0-9a-f]+$/i.test(hex)) return;
        let remaining = parseInt(hex, 16);
        pos = end + 1;
        // Firefox's isolated evaluation context cannot read TextEncoder's
        // typed array. Count UTF-8 bytes while advancing over UTF-16 units.
        while (remaining > 0 && pos < stream.length) {
          const cp = stream.codePointAt(pos);
          remaining -= cp < 0x80 ? 1 : cp < 0x800 ? 2 : cp < 0x10000 ? 3 : 4;
          pos += cp < 0x10000 ? 1 : 2;
        }
        if (remaining !== 0) return;
        continue;
      }
      const end = stream.indexOf('\n', pos);
      yield stream.slice(pos, end < 0 ? stream.length : end);
      if (end < 0) return;
      pos = end + 1;
    }
  }
  for (const row of flightRows(chunks.join(''))) {
    if (!row.includes('platformProps') || !row.includes('storepageFeed')) continue;
    try {
      const props = JSON.parse(row)?.[0]?.[3]?.platformProps;
      for (const q of props?.additionalPlatformProps?.apolloCacheData || []) {
        const h = q.data?.storepageFeed?.storeHeader;
        if (!h) continue;
        if (String(q.variables?.storeId) === storeId && String(h.id) === storeId) headers.push(h);
        else if (h.id != null) otherStore = true;
      }
      for (const q of props?.initialReactQueryState?.queries || []) {
        if (q.queryKey?.[0] !== 'storepageFeed') continue;
        const h = q.state?.data?.page_metadata;
        if (String(h?.store_id) !== storeId) {
          if (h?.store_id != null) otherStore = true;
          continue;
        }
        headers.push(h);
        const selected = h.selected_fulfillment_method?.match(/^(?:FULFILLMENT_METHOD_)?(PICKUP|DELIVERY)$/i);
        if (selected) modes.add(selected[1].toLowerCase());
      }
    } catch {}
  }
  const flag = (a,b) => {
    const values = headers.map(h => h[a] ?? h[b]);
    return values.includes(false) ? false : values.includes(true) ? true : null;
  };
  const name = text(headers.find(h => h.name)?.name ||
    headers.find(h => h.store_name)?.store_name || all('h1')[0]?.innerText).slice(0,160);
  const blocked = /just a moment|access denied|verify you are human|captcha|attention required|too many requests/i.test(document.title)
    || !!document.querySelector('iframe[src*="challenges.cloudflare.com"], #challenge-form');
  const pickup = flag('offersPickup','offers_pickup'), delivery = flag('offersDelivery','offers_delivery');
  // A page with just one method may show a service label instead of a toggle.
  // Require both the displayed service and matching same-store support flags.
  if (!modes.size && !controls.some(c => /^(?:pickup|delivery)$/i.test(c.label))) {
    const labels = [...status];
    const hasPickup = labels.some(s => /^(?:pickup(?: only)?|ready for pickup)$/i.test(s));
    const hasDelivery = labels.some(s => /^delivery(?: only| time)?$/i.test(s));
    if (hasPickup && !hasDelivery && pickup === true && delivery === false) modes.add('pickup');
    if (hasDelivery && !hasPickup && delivery === true && pickup === false) modes.add('delivery');
  }
  return {store_id:otherStore && !headers.length ? null : storeId, name,
    layout:location.pathname.includes('/convenience/') ? 'convenience' : 'restaurant',
    ready:document.readyState !== 'loading' && !!(name || controls.length || status.size),
    blocked, viewport:[innerWidth,innerHeight], controls, status:[...status].slice(0,12),
    mode:modes.size > 1 ? 'ambiguous' : [...modes][0] || null,
    offers_pickup:pickup, offers_delivery:delivery,
    offers_scheduling:flag('offersScheduling','offers_scheduling')};
}
