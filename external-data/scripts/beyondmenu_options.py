"""Decode ASP.NET deltas and parse the observed BeyondMenu option markup."""
from dataclasses import dataclass, field
from decimal import Decimal, InvalidOperation
import re

from bs4 import BeautifulSoup

from beyondmenu_catalog import clean, stable_id as catalog_id, text

PANEL = 'cph_menuItemDetailsCtrl_updatePanel'
PREFIX = 'ctl00$cph$menuItemDetailsCtrl$'


class OptionsError(RuntimeError):
    """Locally chosen diagnostics only; never expose form tokens or bodies."""
    def __init__(self, reason, *, artifact=None):
        super().__init__(reason)
        self.artifact = artifact


def stable_id(value, label):
    try: return catalog_id(value,label)
    except ValueError: raise OptionsError('invalid_'+label.replace(' ','_')+'_id') from None


@dataclass(frozen=True)
class Frame:
    kind: str
    id: str
    content: str = field(repr=False)


def decode_delta(body):
    """Frame lengths count UTF-16 code units; pipes inside content are data."""
    if not isinstance(body, str) or not body:
        raise OptionsError('empty_delta_response')
    body = body.removeprefix('\ufeff')
    position, result = 0, []
    def token():
        nonlocal position
        end = body.find('|', position)
        if end < 0: raise OptionsError('truncated_delta_header')
        value = body[position:end]; position = end+1
        return value
    while position < len(body):
        value = token()
        if not value.isascii() or not value.isdigit() or len(value)>10:
            raise OptionsError('invalid_delta_length')
        length, kind, name = int(value), token(), token()
        start, units = position, 0
        while units < length and position < len(body):
            point = ord(body[position])
            if 0xd800 <= point <= 0xdfff: raise OptionsError('invalid_delta_unicode')
            units += 2 if point > 0xffff else 1
            position += 1
        if units != length or position >= len(body) or body[position] != '|':
            raise OptionsError('truncated_or_invalid_delta_frame')
        result.append(Frame(kind, name, body[start:position])); position += 1
    if not result: raise OptionsError('empty_delta_response')
    if any(f.kind in ('error','pageRedirect') for f in result):
        raise OptionsError('server_error_or_redirect_delta')
    return result


def money(value, *, absolute=False):
    if not isinstance(value,str) or not re.fullmatch(r'-?\d+(?:\.\d{1,2})?',value):
        raise OptionsError('missing_or_invalid_option_price')
    try: amount=Decimal(value)
    except InvalidOperation: raise OptionsError('invalid_option_price') from None
    if absolute and amount<0: raise OptionsError('negative_absolute_size_price')
    return format(amount,'.2f')


def selection_rule(value, control):
    raw=clean(value); rule=raw.casefold().rstrip('.')
    exact=re.fullmatch(r'choose exactly (\d+) options?',rule)
    up_to=re.fullmatch(r'choose up to (\d+) options?(?: \(optional\))?',rule)
    between=re.fullmatch(r'choose between (\d+) and (\d+) options?',rule)
    at_least=re.fullmatch(r'choose at least (\d+) options?',rule)
    if exact: minimum=maximum=int(exact[1])
    elif up_to: minimum,maximum=0,int(up_to[1])
    elif between: minimum,maximum=map(int,between.groups())
    elif at_least: minimum,maximum=int(at_least[1]),None
    elif rule=='choose any you want' and control=='checkbox': minimum,maximum=0,None
    elif rule=='optional': minimum,maximum=0,1 if control=='radio' else None
    else: raise OptionsError('unsupported_selection_rule')
    if maximum is not None and (maximum<minimum or (control=='radio' and maximum>1)):
        raise OptionsError('contradictory_selection_rule')
    return {'rule_text':raw,'required':minimum>0,'min_selections':minimum,'max_selections':maximum,
            'selection':'single_select' if control=='radio' else 'multi_select'}


def enabled(node):
    if node.has_attr('disabled'): return False
    parent=node.find_parent(attrs={'data-enabled':True})
    value=parent.get('data-enabled') if parent else None
    if value is None: return None
    if value not in ('true','false'): raise OptionsError('invalid_option_availability')
    return value=='true'


def label(soup, node):
    labels=soup.find_all('label',attrs={'for':node.get('id')})
    if len(labels)!=1 or not text(labels[0]): raise OptionsError('missing_or_ambiguous_option_label')
    raw=text(labels[0])
    name=re.sub(r'\s*(?:\[\s*[+-]\$[\d,.]+\s*\]|\(\s*[+-]\$[\d,.]+\s*\))$','',raw).strip()
    if not name: raise OptionsError('empty_option_label')
    return {'name':name,'label':raw}


def controls(fragment):
    """Successful form controls and names replaced by a partial update.

    Apply the observed radio-name grouping in memory, as the site's initializer
    does after an update. No server script or DOM mutation is executed.
    """
    soup=BeautifulSoup(fragment,'html.parser')
    pairs,names=[],set()
    for node in soup.select('input[name],textarea[name],select[name]'):
        name=node['name'];names.add(name)
        kind=node.get('type','text').lower()
        if node.has_attr('data-size-id') and kind=='radio': name=PANEL+'_size'
        elif node.has_attr('data-modifier-type-id') and kind=='radio': name=PANEL+'_type_'+node['data-modifier-type-id']
        names.add(name)
        if node.has_attr('disabled') or node.find_parent('fieldset',disabled=True): continue
        if node.name=='input':
            if kind in ('submit','button','reset','image','file'): continue
            if kind in ('radio','checkbox') and not node.has_attr('checked'): continue
            values=[node.get('value','on' if kind in ('radio','checkbox') else '')]
        elif node.name=='textarea': values=[node.get_text()]
        else:
            options=[o for o in node.select('option') if not o.has_attr('disabled')]
            selected=[o for o in options if o.has_attr('selected')]
            if not selected and not node.has_attr('multiple'): selected=options[:1]
            values=[o.get('value',o.get_text()) for o in selected]
        pairs.extend((name,value) for value in values)
    return pairs,names


def parse_details(frames, item_id, *, size_id=None):
    panels=[f for f in frames if f.kind=='updatePanel' and f.id==PANEL]
    if len(panels)!=1: raise OptionsError('missing_or_ambiguous_item_panel')
    versions=[f.content for f in frames if f.kind=='#']
    if versions!=['4']: raise OptionsError('unsupported_delta_version')
    if any(f.kind in ('formAction','expando','arrayDeclaration') for f in frames):
        raise OptionsError('unsupported_delta_state_change')
    soup=BeautifulSoup(panels[0].content,'html.parser')
    def hidden(suffix):
        nodes=soup.select('#cph_menuItemDetailsCtrl_'+suffix)
        if len(nodes)!=1: raise OptionsError('missing_item_state')
        return nodes[0].get('value','')
    if hidden('hvMenuItemID')!=str(item_id): raise OptionsError('item_response_identity_mismatch')
    selected=stable_id(hidden('hvMenuItemSizeID'),'selected size')
    if size_id is not None and selected!=str(size_id): raise OptionsError('size_response_identity_mismatch')
    item_name=soup.select('.mid-itemname')
    if len(item_name)!=1 or not text(item_name[0]): raise OptionsError('missing_item_name')
    if soup.select('[data-modifier-builder-detail-id], [data-modifier-builder-id]'):
        raise OptionsError('unsupported_modifier_builder')
    if soup.select('select') or any(not (n.has_attr('data-size-id') or n.has_attr('data-modifier-type-id'))
            for n in soup.select('input[type="radio"],input[type="checkbox"]')):
        raise OptionsError('unsupported_option_control')
    sizes=[]
    for node in soup.select('input[data-size-id]'):
        if node.get('type')!='radio': raise OptionsError('unsupported_size_control')
        ident=stable_id(node.get('data-size-id'),'size')
        sizes.append({'size_id':ident,**label(soup,node),'price_amount':money(node.get('data-price'),absolute=True),
            'price_basis':'absolute_item_price','selected':node.has_attr('checked'),'available':enabled(node),
            '_control_value':node.get('value','on')})
    if (not sizes or len({s['size_id'] for s in sizes})!=len(sizes) or
            [s['size_id'] for s in sizes if s['selected']]!=[selected]):
        raise OptionsError('missing_or_inconsistent_sizes')
    groups=[];parsed_choices=0
    for group in soup.select('.mid-modifiertype-container'):
        if group.select('.mid-modifiertype-container'): raise OptionsError('unsupported_nested_modifier_group')
        choices=group.select('input[data-modifier-type-id]')
        if not choices or len(choices)!=len(group.select('input:not([type="hidden"]),select,textarea')):
            raise OptionsError('unsupported_or_empty_modifier_group')
        ids={stable_id(n.get('data-modifier-type-id'),'modifier group') for n in choices}
        kinds={n.get('type') for n in choices}
        title,description=group.select('.mid-modifiertype-title'),group.select('.mid-modifiertype-desc')
        if (len(ids)!=1 or len(kinds)!=1 or not kinds<={'radio','checkbox'} or len(title)!=1
                or not text(title[0]) or len(description)!=1):
            raise OptionsError('unsupported_modifier_group')
        group_id=next(iter(ids));control=next(iter(kinds))
        if any(g['platform_group_id']==group_id for g in groups): raise OptionsError('duplicate_modifier_group')
        rule=selection_rule(text(description[0]),control)
        if rule['min_selections']>len(choices): raise OptionsError('unsatisfiable_modifier_group')
        options=[]
        for node in choices:
            amount=money(node.get('data-modifier-price'))
            options.append({'platform_option_id':stable_id(node.get('data-modifier-detail-id'),'modifier choice'),
                **label(soup,node),'price_amount':amount,'price_cents':int(Decimal(amount)*100),
                'price_basis':'additive_modifier_charge','control':control,
                'selected':node.has_attr('checked'),'available':enabled(node)})
        if len({o['platform_option_id'] for o in options})!=len(options): raise OptionsError('duplicate_modifier_choice')
        groups.append({'platform_group_id':group_id,'group':text(title[0]),**rule,'options':options})
        parsed_choices+=len(choices)
    if parsed_choices!=len(soup.select('[data-modifier-type-id]')):
        raise OptionsError('orphaned_modifier_choices')
    orderable=hidden('hvIsAddToOrderEnabled')
    if orderable not in ('True','False'): raise OptionsError('missing_orderability_state')
    return {'item_id':str(item_id),'api_item_name':text(item_name[0]),'selected_size_id':selected,
        'sizes':sizes,'option_groups':groups,'is_add_to_order_enabled':orderable=='True',
        'size_selector_hidden':bool(soup.select_one('#cph_menuItemDetailsCtrl_divSizeList[style*="display:none"]'))}
