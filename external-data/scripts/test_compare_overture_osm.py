from compare_overture_osm import (
    CONFIRMED, normalized, name_fingerprint, osm_point, reason_for_nearby, screen_branch,
)
from restaurant_address_matching import compare_streets
from restaurant_discovery_eligibility import canadian_address, overture_eligibility_reason


def poi(**changes):
    return {'name':'Old Bakery','names':['Old Bakery'],'food':True,
            'street':'100 main st','websites':['https://example-bakery.com'], **changes}


def entry(**changes):
    return {'name':'New Bakery','street':'101 main st','websites':[], **changes}


def test_name_variants_do_not_look_absent_due_to_unicode_or_html():
    assert normalized("Domino’s") == normalized("Domino's") == normalized('Dominos')
    assert normalized('Pizza &amp; Grill') == normalized('Pizza and Grill')
    assert name_fingerprint("Domino's Pizza LLC") == name_fingerprint("Domino’s")
    assert name_fingerprint('Pizza House Grill LLC')=='pizza house'


def test_address_units_and_suffixes_match():
    assert compare_streets('100 West Road Ste B', '100 W Rd #B').supports_branch()
    assert compare_streets('100 West Road Ste B', '100 W Rd Suite 2').conflicting == ('unit',)
    assert compare_streets('101 W Rd', '100 West Road').conflicting == ('number',)


def test_proximity_alone_does_not_exclude_unrelated_places():
    assert reason_for_nearby(entry(),poi(names=['Completely Different Name']),100) is None
    assert reason_for_nearby(entry(),poi(food=False),40) is None


def test_similar_name_and_same_address_checks_are_spatially_bounded():
    assert reason_for_nearby(entry(name='Old Bakery Inc',street='100 main st'),poi(),300) == 'near_name_number_address_match'
    assert reason_for_nearby(entry(name='Old Bakery Inc'),poi(),300) == 'near_name_address_conflict_review'
    assert reason_for_nearby(entry(street='100 main st'),poi(),800) is None
    assert reason_for_nearby(entry(name='Old Bakery'),poi(),2000) is None


def test_combined_identity_requires_all_four_conditions_and_strict_boundaries():
    target=entry(name='Northside Grill LLC',street='100 West Road Ste B')
    other=poi(names=['Northside Restaurant'],street='100 w rd')
    assert reason_for_nearby(target,other,499.9)=='near_name_number_address_match'
    assert reason_for_nearby(target,other,500) is None
    assert reason_for_nearby({**target,'street':'101 West Road'},other,10) == 'near_name_address_conflict_review'
    assert reason_for_nearby({**target,'street':'West Road'},poi(names=['Northside'],street='w rd'),10) == 'near_name_incomplete_address_review'
    # The name threshold is strict, and street names need to agree.
    assert reason_for_nearby(entry(name='abcd',street='100 main st'),poi(names=['abce']),10) is None
    assert reason_for_nearby(entry(name='Same',street='100 abcdef'),poi(names=['Same'],street='100 abcdeg'),10) == 'near_name_address_conflict_review'


def test_website_rule_is_preserved_independently_of_the_combined_match():
    target=entry(name='Different',websites=['https://example-bakery.com/order'])
    assert reason_for_nearby(target,poi(),500)=='near_same_website_review'
    assert reason_for_nearby(target,poi(),500.1) is None


def test_generic_social_domain_is_not_used_as_a_business_identity():
    assert reason_for_nearby(entry(name='North Deli',websites=['https://facebook.com/north']),
                            poi(names=['South Lounge'],food=False,websites=['https://facebook.com/south']),300) is None


def test_unspecified_status_can_reach_discovery_but_closed_and_canadian_records_cannot():
    p={'id':'restaurant','names':{'primary':'Local Grill'},'operating_status':None,
       'addresses':[{'country':'US','region':'MI','locality':'Dearborn','freeform':'100 Main St'}]}
    assert overture_eligibility_reason(p) is None
    assert overture_eligibility_reason({**p,'operating_status':'permanently_closed'})=='marked_closed'
    guac={**p,'addresses':[{'country':'CA','region':'ON','locality':'Amherstburg','freeform':'400 Sandwich St S'}]}
    assert overture_eligibility_reason(guac)=='outside_us_canada'
    assert overture_eligibility_reason(p,{'restaurant'})=='source_identity_requires_review'


def test_country_guard_handles_osm_partial_addresses_without_excluding_michigan():
    assert canadian_address(province='Ontario')
    assert canadian_address(city='Amherstburg')
    assert canadian_address(postcode='N9V 1Z9')
    assert not canadian_address(region='MI',city='Dearborn',postcode='48126')
    assert not canadian_address(city='La Salle',region='MI')


def test_phone_and_city_conflicts_keep_both_branches_available():
    target = entry(name="Sal's Pizza", street='5084 Chase Rd', city='Dearborn', phone='313-555-0100')
    other = poi(names=["Sal's Pizza"], street='5082 Chase Road', phones=['3135550100'])
    reason, _, evidence = screen_branch(target, [(25, other)])
    assert reason == 'near_phone_address_conflict_review'
    assert evidence['address_conflicting'] == ('number',)
    assert screen_branch(target, [(25, {**other, 'street':'', 'city':'Taylor'})])[0] == reason
    assert screen_branch(target, [(25, {**other, 'street':''})])[0] == 'near_name_phone_match'
    assert screen_branch(target, [(25, {**other, 'street':''})], {'3135550100'})[0] == 'near_name_incomplete_address_review'
    assert screen_branch(target, [(25, other), (45, {**other, 'street':'5084 Chase Rd'})])[0] == 'near_name_number_address_match'


def test_osm_unit_is_retained_in_comparison_index():
    point = osm_point({'id':12, 'lat':42, 'lon':-83, 'type':'node', 'tags':{
        'addr:housenumber':'100', 'addr:street':'West Road', 'addr:city':'Trenton', 'addr:unit':'B-2'}})
    assert point['street'] == '100 West Road Unit B-2'
    assert point['city'] == 'Trenton'


def test_rare_primary_name_can_identify_a_nearby_food_poi_without_a_street():
    target = entry(name='Bierhaven', street='20030 Vreeland Rd', city='Woodhaven', phone='7345550101')
    other = poi(name='Bierhaven', names=['Bierhaven'], street='')
    reason, _, evidence = screen_branch(target, [(4.3, other)])
    assert reason == 'near_rare_primary_name_match' and evidence['matches']
    assert (evidence['rare_word'], evidence['rare_word_listings']) == ('bierhaven', 1)
    for metres, changes in [(25.1, {}), (4, {'food':False}), (4, {'name':'Other Venue'}),
                            (4, {'city':'Taylor'}), (4, {'phones':['7345550199']}),
                            (4, {'street':'20032 Vreeland Rd'}), (4, {'street':'20030 Sibley Rd'})]:
        result = screen_branch(target, [(metres, {**other, **changes})])
        assert result[0] not in CONFIRMED
    assert screen_branch(target, [(4.3, other), (7, other.copy())])[0] not in CONFIRMED
    point = {**other, 'lat':42.2, 'lon':-83.2}
    close = [(4.3, point), (14600, other)]
    assert screen_branch(target, close)[0] in CONFIRMED
    assert screen_branch(target, close, same_name_sources=[point, point.copy()])[0] not in CONFIRMED
    assert screen_branch(target, close, same_name_sources=[point, {**point,'lat':42.3}])[0] in CONFIRMED
    generic = entry(name='Pizza House')
    generic_poi = poi(name='Pizza House', names=['Pizza House'], street='')
    assert screen_branch(generic, [(2, generic_poi)])[0] not in CONFIRMED
    # A confirmed numbered address takes precedence over a closer incomplete record.
    alternate = {**other, 'name':'Bierhaven Restaurant', 'street':target['street']}
    assert screen_branch(target, [(4.3, other), (11, alternate)])[1] == [alternate]


def test_street_type_discrepancy_needs_independent_branch_evidence():
    target = entry(name='El Barzon Restaurante', street='3710 Junction Ave', city='Detroit', phone='3135550101')
    other = poi(name='El Barzon', names=['El Barzon'], street='3710 Junction St', phones=['3135550101'])
    reason, _, evidence = screen_branch(target, [(.6, other)])
    assert reason == 'near_phone_street_type_variant_match' and evidence['matches']
    assert evidence['address_conflicting'] == ('street_type',)
    assert evidence['primary_name_similarity'] > .9
    for metres, changes in [(25.1, {}), (1, {'phones':[]}), (1, {'city':'Dearborn'}),
                            (1, {'name':'Other Restaurant'}), (1, {'street':'3712 Junction St'}),
                            (1, {'street':'3710 W Junction St'}), (1, {'street':'3710 Junction St #2'})]:
        assert screen_branch(target, [(metres, {**other, **changes})])[0] not in CONFIRMED
    assert screen_branch(target, [(1, other)], shared_numbers={'3135550101'})[0] not in CONFIRMED


def test_candidate_output_keeps_distant_names_and_suspected_address_errors(tmp_path, monkeypatch):
    import json
    import compare_overture_osm as screen

    target = {'id':'target', 'properties':{'names':{'primary':"Leon's Family Dining"},
              'addresses':[{'freeform':'303 S Wayne Rd','locality':'Westland','region':'MI','country':'US'}],
              'phones':['3135550100']}, 'geometry':{'coordinates':[-83.38,42.31]}}
    overture = tmp_path/'overture.jsonl'
    overture.write_text(json.dumps(target)+'\n')
    for key, value in [('ROOT',tmp_path), ('OUT',tmp_path/'screen'), ('SOURCE_QUALITY_FILE',tmp_path/'reviews.json'),
                       ('OVERTURE',overture)]:
        monkeypatch.setattr(screen,key,value)
    remote = poi(id='remote', type='node', lat=42.27, lon=-83.25, name="Leon's Family Dining",
                 names=["Leon's Family Dining"], street='8787 Telegraph Rd', phones=['3135550100'])
    close = {**remote, 'id':'close', 'lat':42.31, 'lon':-83.38, 'street':'305 S Wayne Rd'}
    for records, reason in [([remote], 'unmatched_candidate'), ([close], 'near_phone_address_conflict_review'),
                            ([{**close,'street':'303 South Wayne Road'}], 'near_name_number_address_match')]:
        monkeypatch.setattr(screen, 'load_osm_index', lambda: (records, {}))
        screen.main()
        assert json.loads((screen.OUT/'matching-decisions.jsonl').read_text())['reason'] == reason
        assert bool((screen.OUT/'candidates.jsonl').read_text()) == (reason not in screen.CONFIRMED)


def test_ten_reviewed_branches():
    # Same-phone examples use a synthetic number with the observed agreement.
    cases = [
        ("Motz's Burgers", '7208 W Fort St', 'Detroit', "Motz's Burgers", '', '', 1.6, False,
         'near_rare_primary_name_match'),
        ('Magdaleno Ristorante', '152 Elm St', 'Wyandotte', 'Magadaleno Ristorante', '152 Elm Street', 'Wyandotte',
         12.6, True, 'near_name_number_address_match'),
        ('Taqueria El Paisa', '1715 Fort St', 'Lincoln Park', 'El Paisa Mexican Restaurant', '1715 Fort Street',
         'Lincoln Park', 10.4, True, 'near_corroborated_branch_match'),
        ('Billy’s Fish & Chicken', '3964 W Jefferson Ave', 'Ecorse', "Billy's Fish & Chicken",
         '3964 West Jefferson Avenue', 'Detroit', 2.1, True, 'near_phone_city_variant_match'),
        ('Taza Fresh Grill', '16185 Dix Toledo Rd', 'Southgate', 'Taza Fresh Grill', '16185 Dix-Toledo Highway',
         'Southgate', 1.5, False, 'near_exact_name_street_type_variant_match'),
        ("Fat Daddy's Hot Chicken and Waffles", '18283 M-85', 'Riverview', 'Fat Daddy’s Hot Chicken and Waffles',
         '18283 Fort Street', 'Riverview', 12.9, False, 'near_numbered_route_match'),
        ('Little Caesars Pizza', '31451b Cherry Hill Road', 'Westland', 'Little Caesars',
         '31451 Cherry Hill Road Unit B', 'Westland', 208.8, False, 'near_name_number_address_match'),
        ('Luna Bar & Bistro', '2910 Van Alstyne Blvd', 'Wyandotte', 'Wine Dotte Bistro',
         '2910 Van Alstyne Boulevard', 'Wyandotte', 5.2, True, None),
        ('Pizza Hut Express', '26650 Ford Rd', 'Dearborn Heights', 'Target',
         '26650 Ford Road', 'Dearborn Heights', 15.1, True, None),
        ("Ramsey's Coney Island", '1832 Biddle Ave', 'Wyandotte', "Ramsey's Coney Island",
         '12552 Dix-Toledo Highway', 'Southgate', 3600, False, None),
    ]
    for name, street, city, other_name, osm_street, osm_city, metres, phone, expected in cases:
        target = entry(name=name, street=street, city=city, phone='3135550100')
        other = poi(name=other_name, names=[other_name], street=osm_street, city=osm_city,
                    phones=['3135550100'] if phone else [])
        if expected == 'near_numbered_route_match':
            other['route_aliases'] = [{'route':'M-85', 'street':'Fort Street', 'osm_way':'257568776'}]
        assert screen_branch(target, [(metres, other)])[0] == expected, name


def test_city_and_street_type_exceptions_require_corroborating_evidence():
    target = entry(name='River Bistro', street='100 W Fort St', city='Ecorse', phone='3135550100')
    other = poi(name='River Bistro', names=['River Bistro'], street='100 W Fort Street', city='Detroit',
                phones=['3135550100'])
    for change in ({'phones':[]}, {'name':'Dockside Bistro'}, {'street':'101 W Fort St'}, {'street':'100 E Fort St'}):
        assert screen_branch(target, [(2, {**other, **change})])[0] not in CONFIRMED
    assert screen_branch(target, [(26, other)])[0] not in CONFIRMED
    variant = {**other, 'city':'Ecorse', 'street':'100 W Fort Rd', 'phones':[]}
    assert screen_branch(target, [(2, variant)])[0] == 'near_exact_name_street_type_variant_match'
    for change in ({'food':False}, {'name':'Dockside Bistro'}, {'phones':['7345550111']}, {'street':'101 W Fort Rd'}):
        assert screen_branch(target, [(2, {**variant, **change})])[0] not in CONFIRMED
    assert screen_branch(target, [(2, variant), (4, variant.copy())])[0] not in CONFIRMED


def test_a_former_name_or_host_brand_cannot_establish_a_current_business_match():
    for expected, current, tag in [('Luna Bar & Bistro', 'Wine Dotte Bistro', 'old_name'),
                                   ('Pizza Hut Express', 'Target', 'brand')]:
        listing = entry(name=expected, street='100 Main St', phone='3135550100', city='Dearborn')
        tags = {'name':current, tag:expected, 'addr:housenumber':'100', 'addr:street':'Main Street',
                'addr:city':'Dearborn','phone':'3135550100'}
        other = osm_point({'id':'1','type':'node','lat':42.2,'lon':-83.2,'tags':tags})
        assert expected in other['names'] and expected not in other['current_names']
        assert screen_branch(listing, [(2, other)])[0] not in CONFIRMED


def test_independent_branch_evidence_can_confirm_a_weak_name_score():
    cases = [
        ('Family Treats', 'Family Treat', '2010 Springwells St', '2010 Springwells Street', 16.9,
         'single_spelling_difference', ('treats', 'treat')),
        ('Gracie See Pastaria', "Gracie's Pastaria", '26734 Michigan Ave', '26734 Michigan Avenue', 6,
         'shared_distinctive_word', 'pastaria'),
        ('The Waterfront Wyandotte', 'The Waterfront Restaurant & Lounge', '507 Biddle Ave', '507 Biddle Avenue', 12.2,
         'shared_distinctive_word', 'waterfront'),
    ]
    for left, right, street, osm_street, metres, signal, expected in cases:
        target = entry(name=left, street=street, city='Wyandotte', phone='(313) 555-0100')
        other = poi(name=right, names=[right], street=osm_street, phones=['3135550100'])
        reason, _, evidence = screen_branch(target, [(metres, other)])
        assert reason == 'near_corroborated_branch_match' and reason in CONFIRMED
        assert evidence['name_similarity'] < .75
        assert evidence['same_branch_phone'] and evidence['current_name_corroboration'][signal] == expected
        for change in ({'street':''}, {'street':'1080 '+osm_street}, {'street':osm_street+' #B'},
                       {'phones':[]}, {'phones':['3135550101']}, {'city':'Ecorse'}, {'food':False}):
            assert screen_branch(target, [(metres, {**other, **change})])[0] not in CONFIRMED
        assert screen_branch(target, [(metres, other)], {'3135550100'})[0] not in CONFIRMED
        assert screen_branch(target, [(500, other)])[0] not in CONFIRMED


def test_matching_premises_and_phone_do_not_merge_a_successor_counter_or_group():
    for left, right, food in [('Luna Bar & Bistro', 'Wine Dotte Bistro', True),
                              ("George's Family Dining", "Leon's Family Dining", True),
                              ('Sin Limite Taqueria', 'Supermercado Sin Limite', False),
                              ('Pizza Hut Express', 'Target', False),
                              ("Fiorelli's Restaurant Collection", 'The Roc Restaurant & Wine Bar', True)]:
        target = entry(name=left, street='100 Main St', phone='3135550100', websites=['https://example.com/'])
        other = poi(name=right, names=[right], food=food, phones=['3135550100'], websites=['http://www.example.com'])
        assert screen_branch(target, [(6, other)])[0] not in CONFIRMED


def test_full_venue_page_can_corroborate_a_rare_name_beyond_close_pin_radius():
    target = entry(name='Gracie See Pastaria', street='100 Main St', phone='3135550100',
                   websites=['https://example.com/venues/pasta/'])
    other = poi(name="Gracie's Pastaria", names=["Gracie's Pastaria"], phones=['3135550100'],
                websites=['http://www.example.com/venues/pasta'])
    reason, _, evidence = screen_branch(target, [(55, other)])
    assert reason == 'near_corroborated_branch_match'
    assert evidence['current_name_corroboration']['same_website_page'] == '//example.com/venues/pasta'
    for page in ['https://example.com/venues/wine', 'https://example.com/venues/pasta?location=2']:
        assert screen_branch(target, [(55, {**other, 'websites':[page]})])[0] not in CONFIRMED
    homepage = {'websites':['https://www.facebook.com/']}
    assert screen_branch({**target, **homepage}, [(55, {**other, **homepage})])[0] not in CONFIRMED


def test_branch_phone_and_address_beat_a_closer_candidate_with_only_the_address():
    target = entry(name='Family Treats', street='2010 Springwells St', phone='3135550100')
    address_only = poi(name='Family Treats', names=['Family Treats'], street=target['street'], phones=[])
    corroborated = poi(name='Family Treat', names=['Family Treat'], street=target['street'], phones=['3135550100'])
    assert screen_branch(target, [(2, address_only), (16.9, corroborated)])[1] == [corroborated]
