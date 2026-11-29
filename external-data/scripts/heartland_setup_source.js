(() => {
  const origin = 'https://online.hrpos.heartland.us';
  const setupTiming = performance.getEntriesByName(origin + '/initial_data', 'resource').findLast(entry => entry.responseStatus === 200);
  if (!setupTiming) return null;

  // The storefront projected the initialization response into its committed
  // React stores. Follow only live child/sibling pointers and read the meal
  // setup table fields that the decoder actually uses.
  const root = document.getElementById('app');
  const rootKey = root && Object.keys(root).find(key => key.startsWith('__reactContainer$'));
  const queue = [rootKey && (root[rootKey]?.stateNode?.current || root[rootKey])];
  let state = null;
  for (let index = 0; index < queue.length && index < 3000; index++) {
    const fiber = queue[index];
    if (!fiber) continue;
    const held = fiber.updateQueue?.stores?.find(store => store.value?.setupInfo?.setupMenuItems);
    if (held && held.value.locationId > 0) {
      state = held.value;
      break;
    }
    queue.push(fiber.child, fiber.sibling);
  }
  if (!state?.setupInfo?.setupLocation || state.locationId !== state.setupInfo.setupLocation.locationId) return null;

  const pick = (object, keys) => Object.fromEntries(keys.filter(key => key in (object ?? {})).map(key => [key, object[key]]));
  const map = (object, transform) => Object.fromEntries(Object.entries(object ?? {}).map(([key,value]) => [key,transform(value)]));
  const rows = (value, transform) => Array.isArray(value) ? value.map(transform) : null;
  const sizeInfo = value => pick(value, ['sizeId','defaultName','defaultShortName']);
  const ingredientContext = value => ({
    ...pick(value,['ingredientContextId','multiplier','menuContextId']),
    contextInfo:pick(value.contextInfo,['contextId','defaultName','defaultShortName']),
  });
  const ingredientInfo = value => ({
    ...pick(value,['ingredientId','defaultName','defaultShortName','subMenuItemId']),
    contextItems:rows(value?.contextItems,ingredientContext),
  });
  const variant = value => ({
    ...pick(value,['price','maxPrice','isDefault']),
    sizeInfo:sizeInfo(value.sizeInfo),
  });
  const choice = value => ({
    ...pick(value,['menuItemTemplateId','basePrice','cachedPrice','defaultOn','subMenuItemSizeId']),
    sizes:rows(value.sizes, row => ({
      ...pick(row,['templateIngredientId','price','maxPrice','cachedPrice','ingredientSizeId','isDefault','multiplier']),
      sizeInfo:sizeInfo(row.sizeInfo),
    })),
    ingredientInfo:ingredientInfo(value.ingredientInfo),
  });
  const template = value => ({
    ...pick(value,['menuItemTemplateId','modifierId','defaultName','minChoice','maxChoice','type','showName',
      'includedIngredients','allowDuplicateIngredients','allowSubstitutes','ingredientMultiplier','segmentMultiplier']),
    ingredientSegments:rows(value.ingredientSegments,row=>pick(row,['ingredientSegmentId','name','multiplier','price','sort'])),
    ingredients:rows(value.ingredients,choice),
  });
  const menuItem = value => ({
    ...pick(value,['itemId','defaultName','defaultItemDescription','basePrice','categoryId','useDays','isManualPrice',
      'weighted','displayGroupId','giftCard','isAlcohol']),
    days:rows(value.days,row=>typeof row === 'object' ? pick(row,['day','startTime','endTime','isEnabled']) : row),
    tags:rows(value.tags,row=>typeof row === 'object' ? pick(row,['tagId','defaultName','sort']) : row),
    segmentPricing:rows(value.segmentPricing,row=>typeof row === 'object' ? pick(row,['segmentId','price','isDefault']) : row),
    sizes:rows(value.sizes,variant),
    modifiers:rows(value.modifiers,template),
  });
  const source = state.setupInfo;
  const group = value=>({
    ...pick(value,['groupId','defaultName','sort','startDate','endDate','useDays']),
    dayTimes:rows(value.dayTimes,row=>pick(row,['day','startTime','endTime','isEnabled'])),
  });
  const section = value=>({
    ...pick(value,['sectionId','defaultName','sort','useDays']),
    days:rows(value.days,row=>typeof row === 'object' ? pick(row,['day','startTime','endTime','isEnabled']) : row),
  });
  const schedules = rows(source.setupSchedules,value=>({
    ...pick(value,['scheduleId','defaultName','startDate','endDate','sortOrder','isRoomSpecific','startTime','endTime',
      'menuGroupId','monday','tuesday','wednesday','thursday','friday','saturday','sunday','sort','orderType','orderMethod']),
    dayParts:rows(value.dayParts,row=>pick(row,['dayPartId','startTime','endTime','menuGroupId','name'])),
  }));
  const setup = {
    setupGroups:map(source.setupGroups,group),
    setupGroupSections:map(source.setupGroupSections,values=>rows(values,value=>Number(value))),
    setupSections:map(source.setupSections,section),
    setupSectionItems:map(source.setupSectionItems,values=>rows(values,value=>Number(value))),
    setupMenuItems:map(source.setupMenuItems,menuItem),
    setupMenuItemTemplates:map(source.setupMenuItemTemplates,template),
    setupSizes:map(source.setupSizes,sizeInfo),
    setupIngredients:map(source.setupIngredients,ingredientInfo),
    setupContextMenuItems:map(source.setupContextMenuItems,value=>pick(value,['contextId','defaultName','defaultShortName'])),
    setupIngredientContextItems:map(source.setupIngredientContextItems,ingredientContext),
    setupSchedules:schedules,
  };

  return {
    setup: {status:'ok', location:{Subdomain:location.hostname.split('.')[0], LocationID:state.locationId}, setup},
    service: {order_type:state.ticket?.orderType, order_method:state.ticket?.orderMethod},
    setup_request: {url:origin+'/initial_data', status:setupTiming.responseStatus,
      finished_at:new Date(performance.timeOrigin + setupTiming.responseEnd).toISOString()},
    stock_packet: window.__heartlandMenuEvidence?.stock || null,
  };
})()
