// Read public menu fields from the server-rendered React Flight stream. Parse
// JSON only. Never execute page scripts or return the raw cache to the client.
(() => {
  const all = selector => Array.from(document.querySelectorAll(selector));
  const clean = value => (value || '').replace(/\s+/g, ' ').trim();
  const decode = value => value?.startsWith('$$') ? value.slice(1) : value;
  const text = value => clean(decode(value));
  const check = (ok, reason) => { if (!ok) throw new Error(reason); };
  const feeds = [];
  let layout = null;
  // Keep diagnostics independent of script text, menu data and exception messages.
  let stage = 'flight', component = null, position = null;
  function readFeeds() {
    const chunks = [];
    for (const script of document.scripts) {
      const src = script.textContent.trim();
      if (!src.startsWith('self.__next_f.push(')) continue;
      const [type, chunk] = JSON.parse(src.slice(src.indexOf('(') + 1, src.lastIndexOf(')')));
      if (type === 1) chunks.push(chunk);
    }
    for (const line of chunks.flatMap(chunk => chunk.split('\n'))) {
      if (!line.includes('platformProps') || !line.includes('storepageFeed')) continue;
      const record = JSON.parse(line.slice(line.indexOf(':') + 1));
      const props = record?.[0]?.[3]?.platformProps;
      for (const q of props?.additionalPlatformProps?.apolloCacheData || []) {
        if (q.data?.storepageFeed) feeds.push({layout:'apollo', query:q});
      }
      for (const q of props?.initialReactQueryState?.queries || []) {
        if (q.queryKey?.[0] === 'storepageFeed') feeds.push({layout:'mosaic', query:q});
      }
    }
  }

  function apollo(query) {
    const {storeHeader, menuBook, itemLists} = query.data.storepageFeed;
    const {storeId, menuId, fulfillmentType} = query.variables;
    check(String(storeId) === String(storeHeader.id) && (menuId == null ||
          String(menuId) === String(menuBook.id)), 'apollo_identity_mismatch');
    const categories = menuBook.menuCategories;
    check(categories.length === itemLists.length, 'category_count_mismatch');
    const headings = all('h2').map(h => clean(h.textContent)).filter(Boolean);
    const groups = itemLists.map((list, i) => {
      const category = categories[i], section = text(list.name);
      check([category.id, 'category-' + category.id].includes(list.id) &&
            section === text(category.name) && headings.includes(section), 'category_mismatch');
      check(!category.next?.cursor && category.numItems === list.items.length, 'item_count_mismatch');
      const shelf = list.id === 'popular-items' || /^(most ordered|picked for you)$/i.test(section);
      const items = list.items.map(item => {
        check(item.__typename === 'MenuPageItem', 'unknown_item_type');
        return {item_id:String(item.id), name:text(item.name), description:decode(item.description),
                card_price:decode(item.displayPrice), rating:item.ratingDisplayString};
      });
      return {section, category_id:String(category.id), shelf, items};
    });
    const menu_list = (menuBook.menuList || []).filter(m => m && m.id != null).map(m => ({
      id: String(m.id),
      name: text(m.name),
      display_open_hours: decode(m.displayOpenHours) || null,
    }));
    const display_open_hours = decode(menuBook.displayOpenHours) || null;
    const ratings = storeHeader.ratings;
    // Only this store's header, never the customer's selected address.
    const a = storeHeader.address;
    return {store_id:String(storeHeader.id), menu_id:String(menuBook.id), menu_name:text(menuBook.name),
            listing:{name:storeHeader.name, address:{streetAddress:a?.street, addressLocality:a?.city,
                     addressRegion:a?.state, postalCode:a?.postalCode, addressCountry:a?.countryShortname,
                     displayAddress:a?.displayAddress}},
            store_rating:ratings && {score:ratings.averageRating, count:ratings.numRatings,
                                     display:ratings.numRatingsDisplayString},
            display_open_hours, menu_list, mode:fulfillmentType, groups};
  }

  function mosaic(query) {
    stage = 'page';
    const {page_metadata:meta, mosaic_page_response:page} = query.state.data;
    const selected = meta.selected_menu_id, method = meta.selected_fulfillment_method;
    const missingMenu = selected == null || selected === '$undefined' || selected === '';
    // A closed storefront can still show cards from a menu that isn't selected.
    // Compare their IDs and actions for consistency, never infer the active menu.
    let menu = missingMenu ? null : String(selected);
    check(page.page_name === 'rx_store', 'unknown_page');
    const cards = new Map(), groups = [];
    let store;
    function card(child, index) {
      stage = 'identity';
      position = index;
      const d = child.data, id = d['props.item-id'], key = child.key;
      const tracking = d['props.component-tracking-id'];
      const path = d[tracking + '.on-tap']?.action?.parameters?.path;
      const action = new URLSearchParams(path?.split('?')[1]);
      store ??= d['props.store-id'];
      menu ??= d['props.menu-id'];
      check(/^i_\d+$/.test(id) && d['props.menu-id'] === menu && d['props.store-id'] === store &&
            d['props.fulfillment-method'] === method && action.get('item_id') === id &&
            action.get('store_id') === store && action.get('menu_id') === menu, 'card_identity_mismatch');
      check(key && !cards.has(key), 'ambiguous_component');
      stage = 'price';
      const price = d['price-slot.children']?.[0]?.data;
      const dollars = price?.['dollar.content'], cents = price?.['cent.content'];
      check(!price || (d['props.currency-code'] === 'USD' && /^\d[\d,]*$/.test(dollars) &&
            /^\d\d\+?$/.test(cents)), 'unknown_display_price');
      stage = 'badges';
      const rating = ['callout-slot.children','callout-secondary-slot.children','tag-slot.children']
        .flatMap(k => (d[k] || []).map(x => x.data?.['props.text'])).join(' ');
      stage = 'description';
      const item = {item_id:id.slice(2), name:text(d['title.content']),
                    description:decode(d['description.content']),
                    card_price:price ? '$' + dollars + '.' + cents : null, rating};
      cards.set(key, item);
      return item;
    }

    const blocks = page.components.map(c => c.content?.elements?.[0]?.data);
    for (const [index, block] of blocks.entries()) {
      stage = 'category';
      component = index;
      position = null;
      const grid = block?.['rx-item-category-grid.children'];
      const children = grid || block?.['items.children'];
      if (!children || (!grid && !children.some(c => c.data?.['props.item-id']))) continue;
      const header = grid ? blocks[index - 1] : block;
      groups.push({section:text(header['props.section-title']), category_id:header['props.category-id'],
                   shelf:!grid, items:children.map(card)});
    }
    stage = 'grids';
    component = position = null;
    // Catch cards under unknown containers, even if the visible ones all match.
    const rawCards = JSON.stringify(page).match(/"props\.item-id":/g) || [];
    check(rawCards.length === cards.size, 'unmapped_feed_cards');
    const mode = {FULFILLMENT_METHOD_PICKUP:'Pickup', FULFILLMENT_METHOD_DELIVERY:'Delivery'}[method];
    if (missingMenu && cards.size) {
      return {error:'menu_selection_missing', store_id:store, mode, card_menu_id:menu};
    }
    const nav = all('[data-testid="category-nav-vertical-item"]').map(n => clean(n.innerText));
    check(nav.length === groups.length && groups.every((g,i) => g.section === nav[i]), 'category_mismatch');
    const grids = all('[data-testid="rx-item-category-grid"]');
    const shelves = all('[data-testid="rx-item-carousel-with-nav-arrows"]');
    let gi = 0, si = 0;
    for (const group of groups) {
      const node = group.shelf ? shelves[si++]?.querySelector('[data-testid="items"]') : grids[gi++];
      let count = node?.dataset.ccItemCount;
      // Singleton grids omit the count, but mount their only card directly.
      if (count == null && !group.shelf && node?.querySelectorAll('[data-testid^="rx-item-card-"]').length === 1)
        count = '1';
      check(count === String(group.items.length), 'item_count_mismatch');
    }
    check(gi === grids.length && si === shelves.length, 'grid_count_mismatch');
    stage = 'rendered';
    const rendered = all('[data-testid^="rx-item-card-"]');
    check(rendered.length, 'no_rendered_cards');
    for (const node of rendered) {
      const title = node.querySelector('[data-testid="title"]');
      const item = cards.get(title?.dataset.ccComponent);
      const dollars = node.querySelector('[data-testid="dollar"]')?.textContent;
      const cents = node.querySelector('[data-testid="cent"]')?.textContent;
      const price = dollars == null && cents == null ? null : '$' + dollars + '.' + cents;
      check(item && item.name === clean(title.textContent) && item.card_price === price, 'rendered_card_mismatch');
    }
    stage = 'hours';
    const rawMenuList = Array.isArray(meta.menus) ? meta.menus : (Array.isArray(meta.menu_list) ? meta.menu_list : []);
    const menu_list = rawMenuList.filter(m => m && m.id != null).map(m => ({
      id: String(m.id),
      name: text(m.name || m.title || ''),
      display_open_hours: decode(m.displayOpenHours || m.display_open_hours) || null,
    }));
    if (!menu_list.length && menu) {
      menu_list.push({id: menu, name: text(meta.selected_menu_name || ''), display_open_hours: null});
    }
    const display_open_hours = decode(meta.display_open_hours || meta.displayOpenHours) || null;
    return {store_id:store, menu_id:menu, display_open_hours, menu_list, mode, groups, rendered_cards:rendered.length};
  }

  // Featured tiles may have no native item ID on the DOM node. Require a
  // unique feed ID for the exact title/price pair before attaching a rank.
  function attachVisibleRanks(groups) {
    const lines = (document.body?.innerText || '').split('\n').map(clean).filter(Boolean);
    const cards = groups.flatMap(g => g.items);
    for (const [i, line] of lines.entries()) {
      const rank = line.match(/^#(\d+)\s+most liked$/i);
      if (!rank) continue;
      let price = i - 1;
      if (/^\d+%\s*\([\d,]+\+?\)$/.test(lines[price])) price--;
      if (lines[price] === '•') price--;
      if (price < 1 || !lines[price].startsWith('$')) continue;
      const matches = cards.filter(c => c.name === lines[price-1] && c.card_price === lines[price]);
      if (new Set(matches.map(c => c.item_id)).size === 1) {
        for (const card of matches) card.featured_rank = Number(rank[1]);
      }
    }
  }

  try {
    readFeeds();
    check(feeds.length === 1, feeds.length ? 'ambiguous_feed' : 'feed_missing');
    layout = feeds[0].layout;
    const menu = layout === 'apollo' ? apollo(feeds[0].query) : mosaic(feeds[0].query);
    stage = 'ranks';
    if (!menu.error) attachVisibleRanks(menu.groups);
    return {url:location.href, layout, ...menu};
  } catch (error) {
    // Do not leak script snippets from JSON parser errors.
    const reason = /^[a-z_]+$/.test(error.message) ? error.message : 'invalid_feed';
    const diagnostic = layout === 'mosaic' && reason === 'invalid_feed'
      ? {stage, component, position, type: error instanceof TypeError ? 'type' : 'other'} : null;
    return {url:location.href, layout, error:reason, ...(diagnostic && {diagnostic})};
  }
})()
