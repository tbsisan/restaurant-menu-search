(() => {
  const visible = node => !!node.getClientRects().length && getComputedStyle(node).visibility !== 'hidden';
  const text = node => node?.innerText?.replace(/\s+/g, ' ').trim() || '';
  const label = node => node.getAttribute('aria-label') || text(node);
  const buttons = root => Array.from(root.querySelectorAll('button')).filter(visible).map(node => ({
    label: label(node), text: text(node), disabled: node.disabled || node.getAttribute('aria-disabled') === 'true',
    selected: node.getAttribute('aria-selected') || node.getAttribute('aria-pressed') || node.getAttribute('data-state'),
  })).filter(node => node.label);
  const dialog = Array.from(document.querySelectorAll('[role=dialog], dialog[open]')).find(visible);
  const radios = dialog ? Array.from(dialog.querySelectorAll('[role=radio],input[type=radio]'))
    .filter(node => visible(node) || (node.labels && Array.from(node.labels).some(visible)))
    .map(node => ({
      label: node.getAttribute('aria-label') || text(node.labels?.[0]) || text(node),
      selected: node.checked === true || node.getAttribute('aria-checked') === 'true',
      disabled: node.disabled || node.getAttribute('aria-disabled') === 'true',
    })) : [];
  const main = document.querySelector('main');
  const selected = (root, mode) => root && Array.from(root.querySelectorAll('[role=tab][aria-selected=true]'))
    .filter(visible).some(node => label(node).toLowerCase() === mode);
  return {
    documentUrl: location.origin + location.pathname,
    title: document.title,
    headings: main ? Array.from(main.querySelectorAll('h1')).map(text) : [],
    pickupSelected: selected(dialog || main, 'pickup'),
    deliverySelected: selected(dialog || main, 'delivery'),
    pickupButtons: main ? buttons(main).filter(node => /pickup|^today,|^tomorrow,|^asap/i.test(node.label)).slice(0, 14) : [],
    // Cloudflare's page replaces the storefront, so only its own title or text counts.
    botCheck: /^(just a moment|attention required)/i.test(document.title)
      || /performing security verification/i.test(document.body?.innerText?.slice(0, 2000) || ''),
    menuIsland: !!document.querySelector('astro-island[component-export="MenuIsland"]'),
    dialog: dialog && { heading: text(dialog.querySelector('h1,h2,[role=heading]')), text: text(dialog).slice(0, 3200), buttons: buttons(dialog).slice(0, 55), radios },
  };
})()
