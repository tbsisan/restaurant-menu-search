"""ASP.NET framing, public option semantics and observed response fixtures."""
import json
from pathlib import Path

import pytest

from beyondmenu_options import Frame, OptionsError, PANEL, PREFIX, controls, decode_delta, parse_details, selection_rule

ROOT=Path(__file__).resolve().parents[2]


def encode(frames):
    return ''.join(f'{len(f.content.encode("utf-16-le"))//2}|{f.kind}|{f.id}|{f.content}|' for f in frames)


def fixture_delta(item='100',selected='11',*,token='fresh-token',sizes=None,groups='',title='Fixture item'):
    sizes=sizes or [('11','Small','3.99'),('12','Large','5.99')]
    size_html=''.join(f'''<div class="bm-radiobutton" data-enabled="true"><input type="radio" id="s{sid}"
        name="{PREFIX}size{sid}" value="radioButton" data-size-id="{sid}" data-price="{price}"
        {'checked' if sid==selected else ''}><label for="s{sid}">{name}</label></div>''' for sid,name,price in sizes)
    hidden=''.join(f'<input type="hidden" id="cph_menuItemDetailsCtrl_{name}" name="{PREFIX}{name}" value="{value}">'
        for name,value in [('hvMenuItemID',item),('hvMenuItemSizeID',selected),('hvIsAddToOrderEnabled','True')])
    panel=f'<div class="mid-itemname">{title}</div><div id="cph_menuItemDetailsCtrl_divSizeList">{size_html}</div>{groups}{hidden}'
    return encode([Frame('#','','4'),Frame('updatePanel','cph_ctl00',f'<input type="hidden" name="ctl00$cph$hvMenuItemID" value="{item}">'),
        Frame('updatePanel',PANEL,panel),Frame('hiddenField','__VIEWSTATE',token),
        Frame('hiddenField','__EVENTVALIDATION','validation-'+token)])


def modifier(*,kind='radio',rule='Choose exactly 1 option',price='1.00',group='50',choice='70'):
    return f'''<div class="mid-modifiertype-container"><div class="mid-modifiertype-title">Rice</div>
      <div class="mid-modifiertype-desc">{rule}</div><div data-enabled="true"><input id="m{choice}" type="{kind}"
      name="{PREFIX}modifier{choice}" value="on" data-modifier-type-id="{group}"
      data-modifier-detail-id="{choice}" data-modifier-price="{price}">
      <label for="m{choice}">Shrimp rice [+$1.00]</label></div></div>'''


def test_frame_lengths_keep_pipes_crlf_unicode_and_zero_length():
    frames=[Frame('#','','4'),Frame('updatePanel','fixture','HTML | 😀\r\n next'),Frame('hiddenField','empty','')]
    assert decode_delta(encode(frames))==frames
    assert decode_delta('\ufeff'+encode(frames))==frames
    assert 'HTML' not in repr(frames[1])


@pytest.mark.parametrize('body',['','-1|x|y||','x|x|y||','1|x|y|😀|','7|x|y|short|','0|x|y|','0|x|y||trailing','<html>Challenge</html>'])
def test_malformed_delta_never_becomes_optionless(body):
    with pytest.raises(OptionsError):decode_delta(body)


@pytest.mark.parametrize('kind',['error','pageRedirect'])
def test_server_error_or_redirect_is_rejected_without_disclosing_content(kind):
    with pytest.raises(OptionsError) as error:decode_delta(encode([Frame(kind,'500','private-form-token')]))
    assert 'private-form-token' not in str(error.value)


@pytest.mark.parametrize('raw,control,minimum,maximum',[
    ('Choose exactly 1 option','radio',1,1),('Choose exactly 2 options','checkbox',2,2),
    ('Choose any you want','checkbox',0,None),('Choose up to 3 options','checkbox',0,3),('Choose between 1 and 2 options','checkbox',1,2),
    ('Choose at least 2 options','checkbox',2,None),('Optional','radio',0,1),('Optional','checkbox',0,None)])
def test_explicit_selection_rules(raw,control,minimum,maximum):
    result=selection_rule(raw,control)
    assert (result['min_selections'],result['max_selections'],result['required'])==(minimum,maximum,minimum>0)


@pytest.mark.parametrize('raw,control',[('Choose any you want','radio'),('Choose wisely','radio'),('Choose exactly 2 options','radio'),('Choose between 3 and 1 options','checkbox')])
def test_unknown_or_contradictory_rules_are_not_guessed(raw,control):
    with pytest.raises(OptionsError):selection_rule(raw,control)


def test_absolute_sizes_and_additive_choices_are_separate():
    parsed=parse_details(decode_delta(fixture_delta(groups=modifier())),'100')
    assert [s['price_amount'] for s in parsed['sizes']]==['3.99','5.99']
    assert all(s['price_basis']=='absolute_item_price' for s in parsed['sizes'])
    group=parsed['option_groups'][0];choice=group['options'][0]
    assert group['required'] is True and choice['name']=='Shrimp rice'
    assert choice['label']=='Shrimp rice [+$1.00]' and choice['price_amount']=='1.00'
    assert choice['price_cents']==100 and choice['price_basis']=='additive_modifier_charge'
    assert choice['selected'] is False and choice['available'] is True


@pytest.mark.parametrize('old,new',[
    ('value="100"','value="101"'),('data-price="3.99"','data-price="unknown"'),
    ('data-modifier-price="1.00"',''),('data-modifier-detail-id="70"',''),
    ('data-enabled="true"','data-enabled="maybe"'),('type="radio" id="s11"','type="checkbox" id="s11"')])
def test_bad_identity_or_price_or_structure_is_rejected(old,new):
    frames=decode_delta(fixture_delta(groups=modifier()))
    frames=[Frame(f.kind,f.id,f.content.replace(old,new)) for f in frames]
    with pytest.raises(OptionsError):parse_details(frames,'100')


def test_wrong_requested_size_and_unknown_controls_cannot_be_accepted():
    with pytest.raises(OptionsError,match='size_response'):parse_details(decode_delta(fixture_delta()),'100',size_id='12')
    frames=decode_delta(fixture_delta(groups='<select><option>Unknown option</option></select>'))
    with pytest.raises(OptionsError,match='unsupported'):parse_details(frames,'100')


def test_unhandled_client_state_directive_is_not_ignored():
    frames=decode_delta(fixture_delta())+[Frame('formAction','','https://other.example/')]
    with pytest.raises(OptionsError,match='state_change'):parse_details(frames,'100')


def test_controls_preserve_duplicate_values_but_exclude_unselected_disabled_and_submit():
    html=f'''<input name="keep" value="1"><input name="keep" value="2"><input name="disabled" disabled value="3">
      <input name="submit" type="submit" value="Do not submit"><textarea name="notes">A | B</textarea>
      <input type="radio" name="original" value="radioButton" data-size-id="11" checked>
      <input type="radio" name="original2" value="radioButton" data-size-id="12">
      <select name="multi" multiple><option selected value="a">A</option><option selected value="b">B</option></select>'''
    pairs,names=controls(html)
    assert pairs==[('keep','1'),('keep','2'),('notes','A | B'),(PANEL+'_size','radioButton'),('multi','a'),('multi','b')]
    assert {'original','original2',PANEL+'_size','submit'}<=names


@pytest.mark.parametrize('filename,item,size',[
    ('network/0144.body','50898984','63989402'),('network/0153.body','50898990','63989410'),
    ('soup-api-replay.json','50898990','63989409'),('dinner-api-replay.json','50899096','63989575')])
def test_observed_responses_decode_and_keep_ui_verified_prices(filename,item,size):
    file=ROOT/'artifacts/beyondmenu-data-path-probe-20261111'/filename
    if not file.exists():pytest.skip('Local research fixture not installed')
    raw=json.loads(file.read_text())['text'] if file.suffix=='.json' else file.read_bytes().decode()
    parsed=parse_details(decode_delta(raw),item,size_id=size)
    assert parsed['selected_size_id']==size
    if item=='50898990':assert [s['price_amount'] for s in parsed['sizes']]==['3.99','5.99']
    if item=='50899096':
        assert [s['price_amount'] for s in parsed['sizes']]==['11.80']
        assert [len(g['options']) for g in parsed['option_groups']]==[2,4,3]
        assert parsed['option_groups'][0]['options'][1]['price_amount']=='1.00'


@pytest.mark.parametrize('size,price',[('69575276','4.71'),('69575277','6.77')])
def test_observed_chopstick_checkbox_and_absolute_sizes(size,price):
    panel=(ROOT/'external-data/scripts/fixtures/beyondmenu-options'/('55414681-'+size+'.html')).read_text()
    parsed=parse_details([Frame('#','','4'),Frame('updatePanel',PANEL,panel)],'55414681',size_id=size)
    assert [s['price_amount'] for s in parsed['sizes']]==['4.71','6.77']
    assert next(s for s in parsed['sizes'] if s['selected'])['price_amount']==price
    group,=parsed['option_groups']
    assert (group['min_selections'],group['max_selections'],group['required'])==(0,1,False)
    option,=group['options']
    assert option['control']=='checkbox' and option['price_cents']==100
    assert option['platform_option_id']=='36255695'


def test_observed_family_dinner_is_optionless_with_retained_base_price():
    panel=(ROOT/'external-data/scripts/fixtures/beyondmenu-options/55414835-69575469.html').read_text()
    parsed=parse_details([Frame('#','','4'),Frame('updatePanel',PANEL,panel)],'55414835')
    assert parsed['option_groups']==[]
    assert parsed['size_selector_hidden'] and parsed['sizes'][0]['price_amount']=='94.45'


def test_observed_china_house_unlimited_optional_checkboxes():
    panel=(ROOT/'external-data/scripts/fixtures/beyondmenu-options/110-125.html').read_text()
    parsed=parse_details([Frame('#','','4'),Frame('updatePanel',PANEL,panel)],'110')
    group,=parsed['option_groups']
    assert group['rule_text']=='Choose any you want'
    assert (group['min_selections'],group['max_selections'],group['required'])==(0,None,False)
    assert len(group['options'])==9 and {o['control'] for o in group['options']}=={'checkbox'}
    prices={o['platform_option_id']:o['price_amount'] for o in group['options']}
    assert prices['18']=='3.00' and prices['63']=='1.00' and prices['42']=='0.00'
