"""Local discovery eligibility; preserve source status instead of claiming open."""
import re

CANADIAN_REGIONS = {
    'AB', 'BC', 'MB', 'NB', 'NL', 'NS', 'NT', 'NU', 'ON', 'PE', 'QC', 'SK', 'YT',
    'ALBERTA', 'BRITISH COLUMBIA', 'MANITOBA', 'NEW BRUNSWICK',
    'NEWFOUNDLAND AND LABRADOR', 'NOVA SCOTIA', 'NORTHWEST TERRITORIES',
    'NUNAVUT', 'ONTARIO', 'PRINCE EDWARD ISLAND', 'QUEBEC', 'SASKATCHEWAN', 'YUKON',
}


def canadian_address(*, country='', region='', province='', city='', postcode=''):
    """Recognize explicit Canadian metadata and the known bbox spillover city."""
    clean = lambda value: str(value or '').strip().upper()
    return (
        clean(country) in {'CA', 'CAN', 'CANADA'}
        or clean(region) in CANADIAN_REGIONS
        or clean(province) in CANADIAN_REGIONS
        or clean(city) == 'AMHERSTBURG'
        or bool(re.fullmatch(r'[ABCEGHJ-NPRSTVXY]\d[ABCEGHJ-NPRSTVWXYZ]\s?\d[ABCEGHJ-NPRSTVWXYZ]\d', clean(postcode)))
    )


def overture_eligibility_reason(properties, reviewed_ids=()):
    """Return source-level exclusion; branding/OSM overlap are separate stages."""
    address = (properties.get('addresses') or [{}])[0]
    if canadian_address(country=address.get('country'), region=address.get('region'),
                        city=address.get('locality'), postcode=address.get('postcode')):
        return 'outside_us_canada'
    country = str(address.get('country') or '').strip().upper()
    if country and country not in {'US', 'USA', 'UNITED STATES', 'UNITED STATES OF AMERICA'}:
        return 'outside_us'
    status = str(properties.get('operating_status') or '').strip().lower()
    if status not in {'', 'open', 'unknown', 'unspecified'}:
        return 'marked_closed' if 'closed' in status else 'unsupported_operating_status'
    if properties.get('id') in reviewed_ids:
        return 'source_identity_requires_review'
    name = (properties.get('names') or {}).get('primary')
    if not name or not address.get('locality') or not address.get('freeform'):
        return 'incomplete_location'
    if str(address.get('region') or '').strip().upper() != 'MI':
        return 'outside_michigan_or_region_missing'
    return None
