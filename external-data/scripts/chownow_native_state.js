(() => {
  const visible = element => Boolean(element?.getClientRects().length &&
    getComputedStyle(element).visibility === 'visible');
  const element = selector => [...document.querySelectorAll(selector)].find(visible);
  const text = selector => element(selector)?.innerText.trim() ?? null;
  const select = label => {
    const control = element(`select[aria-label="${label}"]`);
    return control ? {value: control.value, options: [...control.options]
      .filter(option => option.value && !option.disabled)
      .map(option => ({value: option.value, label: option.label}))} : null;
  };
  const body = document.body.innerText;
  return {
    observedAt: new Date().toISOString(),
    url: location.origin + location.pathname + location.search,
    bundle: [...document.scripts].map(script => script.src).find(url =>
      /^https:\/\/direct\.chownow\.com\/static\/js\/main\.[a-f0-9]+\.js$/.test(url)) ?? null,
    addressHeader: body.slice(0, 500),
    pickup: element('[data-testid="PickupButton"]')?.getAttribute('aria-current') === 'true',
    delivery: element('[data-testid="DeliveryButton"]')?.getAttribute('aria-current') === 'true',
    when: text('[data-testid="OpenFulfillmentTime"] button'),
    start: text('[data-testid="ContinueToMenu"]'),
    nextTime: Boolean(body.match(/^Next available pickup time$/im)),
    closedNotice: /Sorry, we're not accepting orders yet|Ordering unavailable/i.test(body.slice(-1600)),
    cookie: Boolean(element('#onetrust-accept-btn-handler')),
    date: select('Select Pickup date'),
    time: select('Select Pickup time'),
    cards: [...document.querySelectorAll('[data-testid="MenuCard"]')].map(card => ({
      name: card.querySelector('[data-testid="ItemName"]')?.innerText.trim(),
      price: card.querySelector('[data-testid="ItemPrice"]')?.innerText.trim(),
    })),
    menuRequests: performance.getEntriesByType('resource').map(row => row.name)
      .filter(url => /^https:\/\/api\.chownow\.com\/api\/restaurant\/\d+\/menu/.test(url)).slice(-10),
  };
})()
