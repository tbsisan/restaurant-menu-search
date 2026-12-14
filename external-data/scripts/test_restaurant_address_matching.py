import pytest

from restaurant_address_matching import address_in_text, compare_streets, parse_street


@pytest.mark.parametrize('left,right,component', [
    ('5084 Chase Rd', '5082 Chase Rd', 'number'),
    ('100-104 Main St', '104 Main St', 'number'),
    ('100 1/2 Main St', '100 Main St', 'number'),
    ('100 W Michigan Ave', '100 E Michigan Ave', 'direction'),
    ('100 Michigan Ave', '100 Michigan Ave Service Dr', 'name'),
    ('100 Oakwood Blvd', '100 Oakwood Dr', 'street_type'),
    ('100 West Rd #A-1', '100 W Road, Suite A-2', 'unit'),
    ('100 Main St Bldg 1', '100 Main St Suite 1', 'unit'),
])
def test_phone_cannot_resolve_an_explicit_conflict(left, right, component):
    for a, b in [(left, right), (right, left)]:
        evidence = compare_streets(a, b)
        assert component in evidence.conflicting
        assert not evidence.supports_branch(same_phone=True)


@pytest.mark.parametrize('left,right,field', [
    ('1370 S Oakwood', '1370 Oakwood', 'direction'),
    ('12720 Dixie Hwy', '12720 North Dixie Highway', 'direction'),
])
def test_missing_direction_is_unknown_in_both_directions(left, right, field):
    for a, b in [(left, right), (right, left)]:
        evidence = compare_streets(a, b)
        assert evidence.missing == (field,)
        assert evidence.supports_branch(same_phone=True)
        assert evidence.supports_branch()


def test_missing_street_type_is_unknown_not_a_conflict():
    for a, b in [('3741 Oakwood', '3741 Oakwood Boulevard'),
                 ('3822 Oakwood Blvd', '3822 Oakwood')]:
        for left, right in ((a, b), (b, a)):
            evidence = compare_streets(left, right)
            assert evidence.missing == ('street_type',)
            assert evidence.supports_branch()
    assert not compare_streets('3741 Oakwood Street', '3741 Oakwood Boulevard').supports_branch()
    assert address_in_text('3741 Oakwood', 'Melvindale', '3741 Oakwood Boulevard, Melvindale, MI')
    assert address_in_text('6665 Vernor Hwy', 'Detroit', '6665 W Vernor Hwy, Detroit, MI')


def test_street_names_and_units_from_local_records():
    assert parse_street('100 West Rd').name == 'w'
    assert not compare_streets('100 West Rd', '100 Rd').supports_branch(same_phone=True)
    for a, b in [('100 W Road', '100 West Rd'), ('100 8 Mile Road', '100 8 Mile Rd'),
                 ('123 Vernor W', '123 W Vernor'), ('100 Main St Suite1', '100 Main St, #1'),
                 ('100 Ford Rd Spc R - 101', '100 Ford Rd #R-101'),
                 ('22040 Eureka Rd A', '22040 Eureka Road #A')]:
        assert compare_streets(a, b).supports_branch()
    assert compare_streets('100 Main St, Suite 2', '100 Main St').missing == ('unit',)
    assert not compare_streets('', '').supports_branch(same_phone=True)
    assert not compare_streets('Main St', 'Main St').supports_branch(same_phone=True)


def test_snippets_keep_branch_components_together():
    assert address_in_text('104 Main St #1', 'Dearborn', 'Coffee House, 104 Main Street, Ste 1, Dearborn, MI')
    assert address_in_text('21729 Telegraph Rd', 'Brownstown Township',
                           "Francesca's, 21729 Telegraph Rd, Brownstown Charter Twp, MI")
    assert address_in_text('21729 Telegraph Rd', 'Brownstown Charter Township',
                           '21729 Telegraph Road, Brownstown Twp, MI')
    assert not address_in_text('21729 Telegraph Rd', 'Brownstown Township',
                               '21729 Telegraph Rd, Brownstown Heights, MI')
    for snippet in ('104 Main St, Taylor; 901 Other St, Dearborn, MI',
                    '100 - 104 Main St, Dearborn, MI', '104 Main St, Suite 2, Dearborn, MI',
                    '104 Main St, Dearborn Heights, MI', '104 Main St, Dearborn, MO 64439'):
        assert not address_in_text('104 Main St #1', 'Dearborn', snippet)


def test_lettered_house_number_requires_the_same_explicit_unit_in_both_orders():
    a, b = '31451b Cherry Hill Road', '31451 Cherry Hill Rd Unit B'
    assert parse_street(a).number == '31451b'
    for left, right in ((a, b), (b, a)):
        match = compare_streets(left, right)
        assert match.letter_as_unit and match.supports_branch() and 'unit' in match.agreed
        assert address_in_text(left, 'Westland', right + ', Westland, MI')
    for other in ('31451 Cherry Hill Rd', '31451 Cherry Hill Rd Unit A', '31451a Cherry Hill Rd',
                  '31451 Cherry Hill Rd Bldg B', '31450-31451 Cherry Hill Rd Unit B'):
        assert not compare_streets(a, other).supports_branch(same_phone=True)
        assert not address_in_text(a, 'Westland', other + ', Westland, MI', same_phone=True)
    assert not compare_streets(a+' #C', b).supports_branch(same_phone=True)
