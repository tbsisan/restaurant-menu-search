(() => {
  const node = document.querySelector('astro-island[component-export="MenuIsland"]');
  const ownerFooter = Array.from(document.querySelectorAll('a[href]')).some(link => {
    const url = new URL(link.href, location.href);
    return ['owner.com', 'www.owner.com'].includes(url.hostname)
      && (link.textContent.includes('Powered by Owner') || url.searchParams.get('utm_medium') === 'powered-by');
  });
  const documentUrl = location.origin + location.pathname;
  if (!node) return { documentUrl, ownerFooter, error: 'missing_menu_island' };
  let raw;
  try {
    raw = JSON.parse(node.getAttribute('props'));
  } catch {
    return { documentUrl, ownerFooter, error: 'invalid_menu_props' };
  }

  // Keep the source's typed representation and exclude account, analytics,
  // payment-processing and unrelated storefront settings before leaving the page.
  const object = (tuple, allowed) => {
    if (!Array.isArray(tuple) || tuple[0] !== 0 || !tuple[1] ||
        typeof tuple[1] !== 'object' || Array.isArray(tuple[1])) throw Error();
    const result = {};
    for (const [key, filter] of Object.entries(allowed)) {
      if (Object.hasOwn(tuple[1], key)) {
        result[key] = filter ? filter(tuple[1][key]) : tuple[1][key];
      }
    }
    return [0, result];
  };
  const pick = (keys, nested = {}) => tuple => object(tuple, {
    ...Object.fromEntries(keys.split(' ').map(key => [key, null])), ...nested,
  });
  const list = filter => tuple => {
    if (!Array.isArray(tuple) || tuple[0] !== 1 || !Array.isArray(tuple[1])) throw Error();
    return [1, tuple[1].map(filter)];
  };
  const item = pick('id slug name description amount derivedPrice modifierSets variationGroups popular upsell hidden visible available soldOut isHidden isAvailable isSoldOut status');
  const category = pick('id name description hours items hidden visible available soldOut isHidden isAvailable isSoldOut status');
  const group = pick('id name min max displayType modifiers preselectedModifiers');
  const choice = pick('id name amount min max modifierSets variationGroups topping hidden visible available soldOut isHidden isAvailable isSoldOut status');
  const menu = pick('id name type hours fulfillmentTypes mostOrderedItems preorderState preorder', {
    items: list(item), categories: list(category), modifierSets: list(group), modifiers: list(choice),
  });
  const scope = pick('locationId serviceFee', {
    menus: list(menu), itemCatalog: list(item),
    // Some stores also send the menu as it was before Owner's edits, for an A/B test. Note it only.
    controlMenus: tuple => tuple[0] === 1 ? list(pick('id name type'))(tuple) : tuple,
  });
  const listing = pick('id slug name fullDisplayName localTimezone status orderTypes checkoutEnabled hasAvailableOloMenu hasAvailableCateringMenu cateringHours specialHours', {
    address: pick('street unit city state zip country full'),
  });
  try {
    return {
      documentUrl,
      ownerFooter,
      props: object([0, raw], {
        pageData: pick('type', {
          pageInterface: pick('type', {
            data: pick('locationId', { allBrandMenusByLocation: list(scope) }),
          }),
        }),
        brandData: pick('domain defaultLocationId', {
          brand: pick('id name', { paymentDetails: pick('currency') }),
          locations: list(listing),
        }),
      })[1],
    };
  } catch {
    return { documentUrl, ownerFooter, error: 'unsupported_menu_props_shape' };
  }
})()
