from compare_overture_osm import normalized, name_fingerprint, street, reason_for_nearby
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
    assert street('100 West Road Ste B') == street('100 W Rd Suite 2')
    assert street('101 W Rd') != street('100 West Road')


def test_proximity_alone_does_not_exclude_unrelated_places():
    assert reason_for_nearby(entry(),poi(names=['Completely Different Name']),100) is None
    assert reason_for_nearby(entry(),poi(food=False),40) is None


def test_similar_name_and_same_address_checks_are_spatially_bounded():
    assert reason_for_nearby(entry(name='Old Bakery Inc',street='100 main st'),poi(),300) == 'near_name_number_address_match'
    assert reason_for_nearby(entry(name='Old Bakery Inc'),poi(),300) is None
    assert reason_for_nearby(entry(street='100 main st'),poi(),800) is None
    assert reason_for_nearby(entry(name='Old Bakery'),poi(),2000) is None


def test_combined_identity_requires_all_four_conditions_and_strict_boundaries():
    target=entry(name='Northside Grill LLC',street='100 West Road Ste B')
    other=poi(names=['Northside Restaurant'],street='100 w rd')
    assert reason_for_nearby(target,other,499.9)=='near_name_number_address_match'
    assert reason_for_nearby(target,other,500) is None
    assert reason_for_nearby({**target,'street':'101 West Road'},other,10) is None
    assert reason_for_nearby({**target,'street':'West Road'},poi(names=['Northside'],street='w rd'),10) is None
    # Exact 75% name similarity and exact 90% address similarity do not pass.
    assert reason_for_nearby(entry(name='abcd',street='100 main st'),poi(names=['abce']),10) is None
    assert reason_for_nearby(entry(name='Same',street='100 abcdef'),poi(names=['Same'],street='100 abcdeg'),10) is None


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
