(() => {
 const root=document.querySelector('[data-testid="emi-container"]');
 if(!root)return null;
 const text=e=>e?[...e.childNodes].map(n=>n.nodeType===3?n.textContent:text(n)).join(' ').replace(/\s+/g,' ').trim():'';
 const groupSelector='[data-testid^="emi-category-group-"]:not([data-testid$="-wrapper"]),[data-testid^="emi-childOption-"]';
 const owner=e=>e?.closest(groupSelector);
 const own=(g,selector)=>[...g.querySelectorAll(selector)].filter(e=>owner(e)===g);
 const groups=[...root.querySelectorAll(groupSelector)];
 const rows=groups.map(g=>{
  const nested=g.getAttribute('data-testid').startsWith('emi-childOption-');
  const header=own(g,nested?'[data-testid="emi-category"]':'[data-testid="expansion-panel-title"]')[0];
  const category=header?.querySelector('[data-testid="emi-category"]')||header;
  const title=nested?category?.firstElementChild:header?.querySelector('h1,h2,h3,h4,h5,h6');
  const rules=text(category), ruleTail=rules.match(/\b(?:Required|Optional)\b.*$/i)?.[0]||'';
  const required=/\bRequired\b/i.test(ruleTail)?true:/\bOptional\b/i.test(ruleTail)?false:null;
  const range=ruleTail.match(/(?:Select|Choose)\s+(\d+)\s*(?:to|-|–)\s*(\d+)/i);
  const exact=ruleTail.match(/(?:Select|Choose)\s+(\d+)/i);
  const upTo=ruleTail.match(/(?:up to|max(?:imum)?(?: of)?)\s+(\d+)/i);
  const atLeast=ruleTail.match(/at least\s+(\d+)/i);
  const total=ruleTail.match(/\((\d+)\s+total\)/i);
  const min=required===false?0:range?Number(range[1]):atLeast?Number(atLeast[1]):required&&exact?Number(exact[1]):required?1:null;
  const max=range?Number(range[2]):upTo?Number(upTo[1]):exact?Number(exact[1]):null;
  const optionNodes=own(g,'[data-testid="emi-radio-item"],[data-testid="emi-checkbox-item"],[data-testid="emi-list-choice-option"],[data-testid="emi-childOptions-submodifierBtn"]');
  const options=optionNodes.filter(e=>!optionNodes.some(other=>other!==e&&other.contains(e))).map((e,index)=>{
   const input=e.querySelector('input[type=radio],input[type=checkbox]');
   const quantity=e.querySelector('[data-testid="quantity-input"]');
   const quantityInput=quantity?.querySelector('input[type=number]');
   const tag=e.getAttribute('data-testid')==='emi-childOptions-submodifierBtn';
   const choice=e.closest('[data-testid="emi-childrenList-cell"]');
   const priceNode=e.querySelector('[data-testid="emi-listItem-sumOfPrices"]');
   const priceText=text(priceNode),priceMatch=priceText.match(/^([+-]?)\s*\$\s*(\d+)(?:\.(\d{2}))?$/);
   const cents=priceMatch?(priceMatch[1]==='-'?-1:1)*(Number(priceMatch[2])*100+Number(priceMatch[3]||0)):priceText?null:0;
   return {platform_option_id:input?.value||e.getAttribute('nid')||choice?.id?.replace(/^choice-/,'')||null,
     dom_index:index,name:tag?text(e.querySelector('span')||e):text(e.querySelector('[data-testid="emi-listItem-choiceDescription"]')),
     price_text:priceText,price_cents:cents,price_basis:priceNode?'displayed_surcharge':'no_surcharge_label',
     control:input?.type||(quantity?'quantity':tag?'tag':null),
     selected:input?input.checked:quantity?Number(quantityInput?.value||0)>0:e.classList.contains('selected'),
     quantity:quantity?Number(quantityInput?.value||0):null,
     quantity_max:quantityInput?.hasAttribute('max')?Number(quantityInput.max):null,
     disabled:input?(input.disabled||input.getAttribute('aria-disabled')==='true'):e.getAttribute('aria-disabled')==='true'};
  });
  const childGroups=groups.filter(child=>owner(child.parentElement)===g);
  const content=own(g,'[data-testid="expansion-panel-content"]')[0];
  const container=!nested&&!content&&!options.length&&childGroups.length>0;
  const parent=owner(g.parentElement);
  const parentCell=nested?g.closest('[data-testid="emi-list-cell"]'):null;
  const parentChoice=parentCell?.querySelector('[data-testid="emi-childrenList-cell"]');
  return {platform_group_id:g.getAttribute('data-testid'),group:text(title),rules_text:rules,required,
    parent_group_id:parent?.getAttribute('data-testid')||null,
    parent_option_id:parentChoice?.id?.replace(/^choice-/,'')||null,
    kind:container?'container':'choices',min_selections:min,max_selections:max,
    total_quantity:total?Number(total[1]):null,
    selection:options.some(o=>o.control==='quantity')?'quantity':options.some(o=>o.control==='checkbox')?'multi_select':options.some(o=>o.control==='radio')?'single_select':options.some(o=>o.control==='tag')?(max===1?'single_select':'multi_select'):null,
    expanded:nested||!!content,options};
 });
 const headings=[...root.querySelectorAll('h1,h2,h3,h4')].filter(e=>!owner(e));
 return {item_id:(location.pathname.match(/\/menu-item\/(\d+)/)||[])[1]||null,
   name:text(headings[0]),base_price_text:text(root.querySelector('[data-testid="emi-single-item-price"]')),
   ready:!!root.querySelector('[data-testid="emi-footer"]'),groups:rows};
})()
