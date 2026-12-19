"""Component evidence for comparing US restaurant street addresses in the local catalogs."""
from dataclasses import dataclass, replace
from functools import lru_cache
import re


SUFFIXES = dict(road='rd', street='st', avenue='ave', drive='dr', boulevard='blvd',
                highway='hwy', lane='ln', court='ct', parkway='pkwy', circle='cir',
                place='pl', terrace='ter', trail='trl', square='sq', freeway='fwy', way='way')
TYPES = set(SUFFIXES.values())
DIRECTIONS = dict(north='n', south='s', east='e', west='w', northeast='ne',
                  northwest='nw', southeast='se', southwest='sw')
COMPASS = set(DIRECTIONS.values())
UNIT = re.compile(r'(?:\b(ste|suite|unit|apt|spc|space|bldg|building|floor|fl)(?=\b|\d)\.?\s*#?\s*|#\s*)'
                  r'([a-z0-9]+(?:\s*-\s*[a-z0-9]+)*)\s*$', re.I)
NUMBER = re.compile(r'^(\d+[a-z]?(?:\s*[-–]\s*\d+[a-z]?|\s+\d+/\d+)?)\b(?:\s+|$)', re.I)


@lru_cache(maxsize=512)
def locality_pattern(city):
    city = city.strip().casefold()
    if not city:
        return r'(?!)'
    if city in ('grosse ile', 'grosse ile township', 'grosse ile twp'):
        return r'grosse\s+ile(?:\s+(?:township|twp)\.?)?'
    tokens = city.split()
    if len(tokens) >= 2 and tokens[-2] == 'charter' and tokens[-1].rstrip('.') in ('twp', 'township'):
        tokens.pop(-2)
    words = [r'(?:charter\s+)?(?:township|twp)\.?' if w.rstrip('.') in ('twp', 'township') else re.escape(w)
             for w in tokens]
    return r'\s+'.join(words)


@dataclass(frozen=True)
class StreetAddress:
    number: str = ''
    name: str = ''
    direction: str = ''
    street_type: str = ''
    unit: str = ''


@lru_cache(maxsize=32768)
def parse_street(value, city=''):
    """Accept a street field or a labelled address with a locality trailer."""
    line = (value or '').strip().lower()
    if city:
        line = re.sub(rf'(?:,\s*|\s+)(?:{locality_pattern(city)})\s*,?\s+(?:mi|michigan)\b.*$', '', line)
    parts = [p.strip() for p in line.split(',')]
    # Some sources put the suite in a separate comma-delimited field.
    line = parts[0]
    for part in parts[1:]:
        if not UNIT.fullmatch(part):
            break
        line += ' ' + part
    number, body = '', line
    if match := NUMBER.match(line):
        number = match[1].replace('–', '-')
        number = re.sub(r'\s*-\s*', '-', number)
        body = line[match.end():]
    unit_parts = []
    while u := UNIT.search(body):
        kind = {'building':'bldg', 'bldg':'bldg', 'fl':'floor', 'floor':'floor'}.get(u[1], '')
        unit_parts.append((kind + ' ' + re.sub(r'\s+', '', u[2])).strip())
        body = body[:u.start()]
    unit = ', '.join(sorted(unit_parts))
    if re.search(r'[#/]|\b(?:suite|ste|unit|apt|floor|bldg|spc)\b', body):
        # Keep unparsed text as evidence. Never turn a complicated address
        # into a wholly absent address that could pass a phone-only fallback.
        return StreetAddress(number, body.strip(), unit=unit)
    words = re.findall(r"[a-z0-9]+", body.replace("'", '').replace('’', ''))
    if (not unit and len(words) >= 3 and len(words[-1]) == 1
            and words[-1].isalpha() and words[-1] not in COMPASS
            and SUFFIXES.get(words[-2], words[-2]) in TYPES):
        unit = words.pop()
    words = [DIRECTIONS.get(t, t) for t in words]
    # A compass word is the street name in "West Rd". Keep at least one
    # name token when stripping components from either end.
    post = words.pop() if len(words) > 1 and words[-1] in COMPASS else ''
    street_type = ''
    if words and SUFFIXES.get(words[-1], words[-1]) in TYPES:
        token = words.pop()
        street_type = SUFFIXES.get(token, token)
    pre = words.pop(0) if len(words) > 1 and words[0] in COMPASS else ''
    return StreetAddress(number, ' '.join(words), ' '.join(filter(None, (pre, post))), street_type, unit)


@dataclass(frozen=True)
class AddressComparison:
    agreed: tuple
    missing: tuple
    conflicting: tuple
    letter_as_unit: bool = False

    def supports_branch(self, *, same_phone=False, allow_street_type_conflict=False):
        return ('number' in self.agreed and 'name' in self.agreed
                and (not self.conflicting
                     or (allow_street_type_conflict and self.conflicting == ('street_type',))))


def compare_streets(left, right, *, city=''):
    """Missing lists fields supplied on one side only. Unknown on both contributes nothing."""
    a, b = parse_street(left, city), parse_street(right, city)
    # Some catalogs attach a unit letter to the house number. Only interpret
    # it that way when the other address explicitly supplies the same unit.
    def align_letter(address, other):
        suffix = re.fullmatch(r'(\d+)([a-z])', address.number)
        if (suffix and other.number == suffix[1] and other.unit == suffix[2]
                and address.unit in ('', other.unit)):
            return replace(address, number=other.number, unit=other.unit)
        return address

    left_address, right_address = align_letter(a, b), align_letter(b, a)
    agreed, missing, conflicting = [], [], []
    for field in StreetAddress.__dataclass_fields__:
        x, y = getattr(left_address, field), getattr(right_address, field)
        if x and y:
            (agreed if x == y else conflicting).append(field)
        elif x or y:
            missing.append(field)
    return AddressComparison(tuple(agreed), tuple(missing), tuple(conflicting), a != left_address or b != right_address)


def address_in_text(street, city, text, *, same_phone=False, allow_street_type_conflict=False, expected_zip=''):
    """Compare a numbered address ending at the requested city within one result."""
    expected = parse_street(street, city)
    if not expected.number or not expected.name or not city:
        return False
    number_pattern = re.escape(expected.number)
    suffix = re.fullmatch(r'(\d+)([a-z])', expected.number)
    if suffix:
        number_pattern = suffix[1] + suffix[2] + '?'
    elif expected.number.isdigit() and re.fullmatch('[a-z]', expected.unit):
        number_pattern += expected.unit + '?'
    qualifier = r'(?:township|twp|heights|hts|park|city|shores|woods|farms|beach)'
    cities = re.compile(rf'\b(?:{locality_pattern(city)})(?!\w|\s+{qualifier}\b)', re.I)
    for loc in cities.finditer(text):
        state = re.match(r',\s*([A-Z]{2})(?=\s+\d{5}\b|\s*[,.;]|\s*$)', text[loc.end():])
        if state and state[1] != 'MI':
            continue
        if expected_zip:
            zipcode = re.match(r'\s*,?\s*(?:(?:MI|Michigan)\s+)?(\d{5})\b', text[loc.end():], re.I)
            if zipcode and zipcode[1] != expected_zip:
                continue
        # Start at the last mention of the target house number before this city.
        # Reject intervening prose/other addresses rather than mixing branches.
        prefix = text[:loc.start()].rstrip(' \t\n,.')
        prefix = re.sub(r'\s+in$', '', prefix, flags=re.I)
        starts = list(re.finditer(rf'(?<![\w/#-]){number_pattern}(?=\s)', prefix, re.I))
        if not starts:
            continue
        before = prefix[:starts[-1].start()]
        if re.search(r'\d[a-z]?\s*[-–]\s*$', before, re.I):
            # Yelp separates the update month/year and street with a dash.
            if not re.search(r'\bupdated\s+[a-z]+\s+\d{4}\s*[-–]\s*$', before, re.I):
                continue
        candidate = prefix[starts[-1].start():]
        fields = candidate.split(',')
        if not all(UNIT.fullmatch(part.strip()) for part in fields[1:]):
            continue
        if compare_streets(street, candidate, city=city).supports_branch(
                same_phone=same_phone, allow_street_type_conflict=allow_street_type_conflict):
            return True
    return False
