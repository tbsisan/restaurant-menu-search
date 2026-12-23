// Runs on the already loaded merchant page. Return provider evidence, never resource query strings.
(expectedUrl) => {
  if (location.href !== expectedUrl) return [];
  const path = location.pathname;
  const menuRoute = /^\/menu\/[^/]+\/?$/.test(path);
  // A branded checkout can retain the merchant URL while Cloudflare serves
  // a denial in place of Olo's app. Keep this evidence distinct from an open menu.
  if (menuRoute && document.title === 'Attention Required! | Cloudflare' &&
      document.querySelector('h1')?.textContent.trim() === 'Sorry, you have been blocked' &&
      [...document.querySelectorAll('h2')].some(h =>
        /^You are unable to access\s+whitelabel\.olo\.com$/i.test(h.textContent.trim())))
    return [{provider:'Olo', evidence:'cloudflare_denial_names_olo_whitelabel', checkout_access:'blocked'}];
  const links = [...document.links];
  const resources = [...document.querySelectorAll('script[src],link[href]')].map(el => el.src || el.href)
    .concat(performance.getEntriesByType('resource').map(entry => entry.name))
    .filter(url => /^https?:\/\//i.test(url)).map(url => new URL(url));
  const found = [];
  const has = (host, path) => resources.some(url => url.hostname === host && path.test(url.pathname));
  const signal = (provider, evidence) => found.push({provider, evidence});
  const owner = links.some(link => ['owner.com', 'www.owner.com'].includes(link.hostname) &&
    (/powered by owner/i.test(link.textContent) || new URL(link.href).searchParams.get('utm_medium') === 'powered-by'));
  if (owner && document.querySelector('astro-island[component-export="MenuIsland"]')) signal('Owner', 'owner_footer_and_menu_island');
  if (document.querySelector('settings-context[host="api.menufy.com"][location-id],cart-context[host="api.menufy.com"][location-id]') &&
      document.querySelector('menufy-order-type-and-time,new-menufy-item-card')) signal('Menufy', 'menufy_location_and_order_controls');
  if (/^\/menu\/[^/]+/.test(path) && has('serve-next.olo.com', /./)) signal('Olo', 'olo_menu_app');
  if (has('static.parastorage.com', /^\/services\/restaurants-orders-ooi\/[^/]+\/OnlineOrdersViewerWidget/))
    signal('Wix', 'wix_restaurants_order_viewer');
  if (document.querySelector('.glf-button[data-glf-cuid]:not([data-glf-reservation])') &&
      ['www.foodbooking.com','www.fbgcdn.com'].some(host => has(host, /^\/(?:widget|embedder)\/js\/ewm2\.js$/)))
    signal('GloriaFood', 'gloriafood_order_widget');
  if (has('java-backend-production.appfront.ai', /^\/BeengoWebService\/rest\/BusinessService\/getBranchesAvailability/) &&
      resources.some(url => url.origin === location.origin && url.pathname === '/page-data/order/page-data.json'))
    signal('Appfront', 'appfront_branch_and_order_catalog');
  if (resources.some(url => /^cdn\d+\.editmysite\.com$/.test(url.hostname) &&
      /^\/app\/store\/api\/v\d+\/editor\/users\/[^/]+\/sites\/[^/]+\/.*products/.test(url.pathname)))
    signal('Square', 'square_storefront_products');
  if (/^\/restaurants\/[a-z0-9_-]+\/online-order\/?/i.test(path) &&
      (/powered by dinevate/i.test(document.body.innerText) ||
       resources.some(url => url.origin === location.origin &&
         url.pathname === '/api/restaurants/' + path.split('/')[2] + '/menu-availability/')))
    signal('Dinevate US', 'dinevate_restaurant_ordering_context');
  // Rocky's exposes the actual checkout in its authored Next.js site settings.
  // Parse serialized data only, without executing page scripts or exporting their contents.
  for (const script of document.querySelectorAll('script:not([src])')) {
    if (!script.textContent.includes('order.ressto.co/')) continue;
    const push = script.textContent.trim().match(/^(?:self\.)?__next_f\.push\((\[.*\])\);?$/s);
    if (!push) continue;
    let chunk;
    try { chunk = JSON.parse(push[1])[1]; } catch { continue; }
    const target = typeof chunk === 'string' && chunk.match(/"orderButton":\{"mode":"redirect","url":"(https:\/\/order\.ressto\.co\/[a-z0-9-]+)"/i);
    if (target) {
      found.push({provider:'Ressto', evidence:'ressto_configured_order_button', url:target[1]});
      break;
    }
  }
  const text = document.body.innerText;
  if (/restaurantdirect orders/i.test(text) && /eatstreet powers the secure payment processing/i.test(text) &&
      [...document.querySelectorAll('button,input[type="submit"]')].some(el => /checkout on eatstreet/i.test(el.textContent || el.value)))
    signal('RestaurantDirect', 'restaurantdirect_ordering_and_eatstreet_checkout');
  return found;
}
