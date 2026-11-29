(() => {
  const visible = node => node && node.getClientRects().length > 0;
  const text = node => node?.innerText.trim() || '';
  const tabs = [...document.querySelectorAll('[role="tablist"] [role="tab"]')].filter(visible);
  const cards = [...document.querySelectorAll('button.menu-item-card[data-menu-group-id]')].filter(visible);
  const start = document.querySelector('[role="dialog"] [data-hr-id="start-order-button"]');
  const dialogs = [...document.querySelectorAll('[role="dialog"]')].filter(visible);
  const pickup = document.querySelector('[data-hr-id="carryout-order-btn"][aria-label^="Pickup -"]');
  const headers = document.querySelector('a.address-link');
  return {
    url: location.origin + location.pathname,
    genius: /Online Ordering by Genius/i.test(document.title),
    address: text(headers),
    mode: sessionStorage.getItem('confirmedOrderType'),
    location_id: sessionStorage.getItem('locationId'),
    selected_group: sessionStorage.getItem('selectedGroup'),
    timezone: Intl.DateTimeFormat().resolvedOptions().timeZone,
    observed_at: new Date().toISOString(),
    when: visible(pickup) ? pickup.getAttribute('aria-label').slice('Pickup - '.length) : '',
    start: visible(start),
    can_pickup: Boolean(start?.closest('[role="dialog"]')?.querySelector('[data-hr-id="carryout-order-btn"][aria-pressed="true"]')),
    categories: tabs.map(text),
    cards: cards.map(card => ({
      name: text(card.querySelector('.item-name')),
      price: text(card.querySelector('.item-price')),
      size: text(card.querySelector('.original-item-text')),
      group_id: card.dataset.menuGroupId,
      section_id: card.dataset.menuSectionId,
      disabled: card.getAttribute('aria-disabled') === 'true',
    })),
    dialog: dialogs.length ? text(dialogs.at(-1)).slice(0, 4000) : '',
  };
})()
