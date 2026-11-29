"""Saved SpotOn targets, source-proven aliases and unambiguous output lookup."""
from dataclasses import dataclass, replace
import hashlib
import json
from pathlib import Path
import re
from urllib.parse import urlsplit, urlunsplit

from menu_capture_storage import load_checkpoint, read_artifact
from spoton_contract import canonical_url, native_id, validate_identity
from spoton_data import decode_source, parse_location_settings
from spoton_capture_storage import read, validate_setup

CLOSED = ('permanently_closed', 'temporarily_closed', 'resolution_failed')
SUFFIXES = ('.checkpoint.json', '.attempts.json', '.discovery-history.json')


def normalized(value):
    return ' '.join(value.split()).casefold()


def native_host(url):
    return isinstance(url, str) and urlsplit(url).hostname in ('order.spoton.com', 'o.spoton.com')


def source_identity(reference, url):
    """A hash and matching text alone do not prove the merchant/branch binding."""
    raw = decode_source(read_artifact(reference))
    return parse_location_settings(raw['merchantData'], raw['digital_location'], raw['jsonld'], source_url=url)['restaurant']


@dataclass(frozen=True)
class SpotOnTarget:
    name: str
    city: str
    ordering_url: str
    expected_merchant_id: str | None = None
    expected_location_id: str | None = None
    identity_evidence: dict | None = None
    entry_urls: tuple = ()
    aliases: tuple = ()
    provenance: tuple = ()
    navigation_url: str | None = None

    def __post_init__(self):
        if any(not isinstance(v, str) or not v.strip() for v in (self.name, self.city)):
            raise ValueError('SpotOn target lacks name/city')
        url = canonical_url(self.ordering_url)
        entries = tuple(dict.fromkeys([url, *(canonical_url(u) for u in self.entry_urls)]))
        navigation = self.navigation_url or self.ordering_url
        if canonical_url(navigation) not in entries: raise ValueError('Conflicting SpotOn navigation URL')
        if self.expected_merchant_id:
            if canonical_url('https://order.spoton.com/' + self.expected_merchant_id).rsplit('/', 1)[-1] != self.expected_merchant_id:
                raise ValueError('Invalid expected merchant')
        if self.expected_location_id: native_id(self.expected_location_id)
        if self.identity_evidence:
            identity = source_identity(self.identity_evidence, url)
            for entry in entries: validate_identity(identity, entry)
            if (normalized(identity['city']) != normalized(self.city)
                    or self.expected_merchant_id and identity['merchant_id'] != self.expected_merchant_id
                    or self.expected_location_id and identity['location_id'] != self.expected_location_id):
                raise ValueError('Conflicting SpotOn source identity')
            url = identity['source_url']
            object.__setattr__(self, 'expected_merchant_id', identity['merchant_id'])
            object.__setattr__(self, 'expected_location_id', identity['location_id'])
        object.__setattr__(self, 'ordering_url', url)
        object.__setattr__(self, 'entry_urls', entries)
        object.__setattr__(self, 'aliases', tuple(self.aliases))
        object.__setattr__(self, 'provenance', tuple(self.provenance))
        object.__setattr__(self, 'city', ' '.join(self.city.split()))
        object.__setattr__(self, 'navigation_url', navigation)

    @property
    def key(self): return self.ordering_url

    @property
    def request_url(self):
        parsed = urlsplit(self.navigation_url)
        path = parsed.path.rstrip('/')
        if parsed.hostname == 'order.spoton.com' and not path.endswith('/pickup'): path += '/pickup'
        return urlunsplit(parsed._replace(path=path))


def target_identity(identity, target):
    for url in (target.ordering_url, *target.entry_urls): validate_identity(identity, url)
    if (normalized(identity['city']) != normalized(target.city)
            or target.expected_merchant_id and identity['merchant_id'] != target.expected_merchant_id
            or target.expected_location_id and identity['location_id'] != target.expected_location_id):
        raise ValueError('SpotOn target identity mismatch')


def target_rows(path):
    path = Path(path); content = path.read_bytes()
    if path.suffix == '.jsonl':
        rows = [json.loads(s) for s in content.decode().splitlines() if s.strip()]
    elif path.suffix == '.json':
        value = decode_source(content)
        if type(value.get('schema_version')) is not int or value['schema_version'] != 1 or not isinstance(value.get('targets'), list):
            raise ValueError('Expected schema1 SpotOn targets')
        rows = value['targets']
    else:
        rows = []
        for line in content.decode().splitlines():
            if not line.startswith('|'): continue
            cells = [c.strip() for c in line.strip().strip('|').split('|')]
            if cells and cells[0].isdigit(): cells = cells[1:]
            if len(cells) < 3: continue
            for url in re.findall(r'https://[^\s<>\[\]\(\)`]+', ' '.join(cells[2:])):
                if native_host(url): rows.append({'name': cells[0], 'city': cells[1], 'ordering_url': url})
    if any(not isinstance(r, dict) for r in rows): raise ValueError('Invalid SpotOn target record')
    return rows, hashlib.sha256(content).hexdigest()


def candidate_urls(row):
    links = row.get('ordering_urls') or []
    if not isinstance(links, list): raise ValueError('SpotOn ordering_urls must be a list')
    values = [row[k] for k in ('ordering_url', 'spoton_url', 'pos_url') if row.get(k)]
    for link in links:
        if isinstance(link, dict):
            if link.get('provider', '').casefold() == 'spoton': values.append(link['url'])
        elif isinstance(link, str): values.append(link)
        else: raise ValueError('Invalid ordering URL')
    return list(dict.fromkeys(u for u in values if native_host(u)))


def discover_targets(paths):
    records = []; bindings = {}; closed_names = set()
    for path in dict.fromkeys(p for p in paths if p is not None):
        rows, checksum = target_rows(path)
        for number, row in enumerate(rows, 1):
            closed = row.get('result') in CLOSED
            if closed and isinstance(row.get('name'), str) and isinstance(row.get('city'), str):
                closed_names.add((normalized(row['name']), normalized(row['city'])))
            for url in candidate_urls(row):
                target = SpotOnTarget(row.get('name'), row.get('city'), url, row.get('expected_merchant_id'),
                    row.get('expected_location_id'), row.get('identity_evidence'), entry_urls=row.get('entry_urls', ()),
                    navigation_url=row.get('navigation_url'))
                if target.identity_evidence:
                    ident = source_identity(target.identity_evidence, target.ordering_url)
                    for token in (ident['merchant_id'], ident['business_alias']):
                        if token is None: continue
                        key = 'https://order.spoton.com/' + token
                        if key in bindings and bindings[key][0] != ident: raise ValueError('Conflicting SpotOn aliases')
                        bindings[key] = (ident, target.identity_evidence)
                provenance = {'path': str(path), 'sha256': checksum, 'record': number, 'recorded_url': url,
                    'record_id': row.get('osm_id') or row.get('external_source_id')}
                if target.identity_evidence: provenance['identity_evidence'] = target.identity_evidence
                records.append((replace(target, provenance=(provenance,)), closed))
    resolved = []
    for target, closed in records:
        if binding := bindings.get(target.ordering_url):
            target = replace(target, identity_evidence=binding[1])
        resolved.append((target, closed))
    closed_keys = {t.key for t, closed in resolved if closed}; targets = {}
    for target, closed in resolved:
        if closed or target.key in closed_keys or (normalized(target.name), normalized(target.city)) in closed_names: continue
        if prior := targets.get(target.key):
            if (normalized(prior.city) != normalized(target.city)
                    or prior.expected_location_id and target.expected_location_id and prior.expected_location_id != target.expected_location_id
                    or prior.expected_merchant_id and target.expected_merchant_id and prior.expected_merchant_id != target.expected_merchant_id):
                raise ValueError('Conflicting SpotOn target identity')
            target = replace(prior, expected_location_id=prior.expected_location_id or target.expected_location_id,
                expected_merchant_id=prior.expected_merchant_id or target.expected_merchant_id,
                identity_evidence=prior.identity_evidence or target.identity_evidence,
                entry_urls=(*prior.entry_urls, *target.entry_urls),
                aliases=tuple(dict.fromkeys((*prior.aliases, target.name))) if target.name != prior.name else prior.aliases,
                provenance=(*prior.provenance, *target.provenance))
        targets[target.key] = target
    return list(targets.values())


def matches(value, target):
    if isinstance(scope := value.get('scope'), dict):
        if scope.get('provider') != 'spoton' or scope.get('order_mode') != 'pickup' or scope.get('source_url') != target.ordering_url:
            return False
        merchant = target.expected_merchant_id or target.ordering_url.rsplit('/', 1)[-1]
        ident = scope.get('restaurant_id', '')
        return ident == merchant + ':' + target.expected_location_id if target.expected_location_id else ident.startswith(merchant + ':')
    if value.get('platform') != 'spoton' or value.get('order_mode') != 'pickup': return False
    # Alias lookup requires source proof, never an unverified descriptor's alias.
    if value.get('evidence') and value.get('capture_run'):
        identity = validate_setup(value['evidence']['setup'], value['capture_run']['run_id'])['identity']
    elif value.get('inventory'):
        inventory_run = decode_source(read_artifact(value['inventory']))['run_id']
        evidence = read(value['inventory'], inventory_run)['evidence']
        identity = validate_setup(evidence['setup'], inventory_run)['identity']
    else:
        return value.get('source_url') == target.ordering_url
    target_identity(identity, target)
    return True


def batch_path(root, target, mode='pickup'):
    if mode != 'pickup': raise ValueError('SpotOn supports pickup only')
    root = Path(root) / mode
    canonical = root / (hashlib.sha256(target.key.encode()).hexdigest() + '.json')
    candidates = {canonical} if any(Path(str(canonical) + s).exists() for s in ('', *SUFFIXES)) else set()
    for path in root.glob('*.json'):
        output = path
        for suffix in SUFFIXES:
            if str(path).endswith(suffix): output = Path(str(path).removesuffix(suffix)); break
        try:
            value = load_checkpoint(path)
            if matches(value, target): candidates.add(output)
        except (OSError, ValueError, KeyError, TypeError, AttributeError): pass
    if len(candidates) > 1: raise ValueError('Multiple SpotOn outputs; reconcile alias streams before dispatch')
    return next(iter(candidates), canonical)
