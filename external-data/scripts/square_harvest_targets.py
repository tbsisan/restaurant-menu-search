"""Saved Square storefront/location targets and unambiguous output streams."""
from dataclasses import dataclass,replace
import hashlib
import json
from pathlib import Path
import re
from urllib.parse import parse_qs,urlsplit,urlencode

from menu_capture_storage import load_checkpoint,read_artifact
from square_browser import identity_from_sources
from square_capture_storage import validate_setup
from square_contract import canonical_url,native_id
from square_data import decode_source

CLOSED=('permanently_closed','temporarily_closed','resolution_failed')
SUFFIXES=('.checkpoint.json','.attempts.json','.discovery-history.json')


def normalized(value):return ' '.join(value.split()).casefold()


@dataclass(frozen=True)
class SquareTarget:
    name:str
    city:str
    ordering_url:str
    expected_location_id:str|None=None
    location_hint:str|None=None
    location_aliases:tuple=()
    aliases:tuple=()
    provenance:tuple=()

    def __post_init__(self):
        if any(not isinstance(v,str) or not v.strip() for v in (self.name,self.city)):raise ValueError('Square target lacks name/city')
        q=parse_qs(urlsplit(self.ordering_url).query,keep_blank_values=True)
        for key in ('location','location_id'):
            if key in q and (len(q[key])!=1 or not q[key][0]):raise ValueError('Ambiguous Square location hint')
        expected=self.expected_location_id or q.get('location_id',[None])[0]
        if expected and q.get('location_id',[expected])[0]!=expected:raise ValueError('Conflicting Square location IDs')
        hint=self.location_hint or q.get('location',[None])[0]
        if hint and q.get('location',[hint])[0]!=hint:raise ValueError('Conflicting Square location aliases')
        aliases=dict(self.location_aliases)
        if len(aliases)!=len(self.location_aliases):raise ValueError('Duplicate location aliases')
        for a,b in aliases.items():native_id(a);native_id(b)
        if hint in aliases:
            if expected and expected!=aliases[hint]:raise ValueError('Conflicting Square location alias')
            expected=aliases[hint]
        if expected:native_id(expected)
        if hint:native_id(hint)
        object.__setattr__(self,'ordering_url',canonical_url(self.ordering_url))
        object.__setattr__(self,'expected_location_id',expected);object.__setattr__(self,'location_hint',hint)
        object.__setattr__(self,'location_aliases',tuple(sorted(aliases.items())))
        object.__setattr__(self,'aliases',tuple(self.aliases));object.__setattr__(self,'provenance',tuple(self.provenance))
        object.__setattr__(self,'city',' '.join(self.city.split()))

    @property
    def key(self):
        return self.ordering_url+('#location='+self.expected_location_id if self.expected_location_id else '#hint='+self.location_hint if self.location_hint else '')

    @property
    def request_url(self):
        q={}
        if self.location_hint:q['location']=self.location_hint
        if self.expected_location_id:q['location_id']=self.expected_location_id
        return self.ordering_url+('?' + urlencode(q) if q else '')


def native_host(url):
    host=urlsplit(url).hostname or ''
    return host.endswith('.square.site') and host!='www.square.site'


def target_rows(path):
    path=Path(path);content=path.read_bytes();tagged=False
    if path.suffix=='.jsonl':rows=[json.loads(line) for line in content.decode().splitlines() if line.strip()]
    elif path.suffix=='.json':
        value=decode_source(content)
        if type(value.get('schema_version')) is not int or value['schema_version']!=1 or not isinstance(value.get('targets'),list):
            raise ValueError('Expected schema1 Square targets')
        tagged=value.get('provider')=='square';rows=value['targets']
    else:
        rows=[]
        for line in content.decode().splitlines():
            if not line.startswith('|'):continue
            cells=[c.strip() for c in line.strip().strip('|').split('|')]
            if cells and cells[0].isdigit():cells=cells[1:]
            if len(cells)<3:continue
            for cell in cells[2:]:
                # A Square label binds only its own Markdown link, not other links in that cell.
                typed={u for label,u in re.findall(r'\[([^\]]+)\]\((https://[^\s)]+)\)',cell) if normalized(label) in ('square','square online')}
                for url in re.findall(r'https://[^\s<>\[\]\(\)`]+',cell):
                    if native_host(url) or url in typed:rows.append({'name':cells[0],'city':cells[1],'square_url':url})
    if any(not isinstance(r,dict) for r in rows):raise ValueError('Invalid Square target record')
    return rows,hashlib.sha256(content).hexdigest(),tagged


def candidate_urls(row,tagged):
    values=[]
    if row.get('square_url'):values.append(row['square_url'])
    explicit=tagged or row.get('provider')=='square' or row.get('platform')=='square'
    for key in ('ordering_url','pos_url'):
        url=row.get(key)
        if url and (explicit or native_host(url) or key=='pos_url' and normalized(str(row.get('pos',''))) in ('square','square online')):values.append(url)
    links=row.get('ordering_urls',[])
    if not isinstance(links,list):raise ValueError('Square ordering_urls must be a list')
    for link in links:
        if isinstance(link,dict):
            if link.get('provider')=='square':values.append(link['url'])
        elif isinstance(link,str):
            if explicit or native_host(link):values.append(link)
        else:raise ValueError('Invalid ordering URL')
    if any(not isinstance(url,str) for url in values):raise ValueError('Ordering URL must be text')
    return list(dict.fromkeys(values))


def verify_identity_evidence(target,reference,case_key=None):
    value=decode_source(read_artifact(reference))
    cases=[c for c in value['cases'] if (not case_key or c['key']==case_key) and canonical_url(c['source_url'])==target.ordering_url]
    if len(cases)!=1:raise ValueError('Ambiguous saved Square identity')
    case=cases[0]
    state={'url':target.request_url,'bootstrap':case['bootstrap'],'header':[]}
    identity=identity_from_sources(state,json.dumps({'data':case['locations']}),target.request_url,expected_location_id=target.expected_location_id)
    if normalized(identity['city'])!=normalized(target.city):raise ValueError('Conflicting Square city')
    aliases=tuple((r['weebly_id'],r['id']) for r in case['locations'])
    return replace(target,expected_location_id=identity['location_id'],location_aliases=aliases)


def discover_targets(paths):
    records=[];bindings={};closed_names=set()
    for path in dict.fromkeys(p for p in paths if p is not None):
        rows,checksum,tagged=target_rows(path)
        for number,row in enumerate(rows,1):
            urls=candidate_urls(row,tagged)
            if (not urls and row.get('result') in CLOSED and isinstance(row.get('name'),str) and isinstance(row.get('city'),str)):
                closed_names.add((normalized(row['name']),normalized(row['city'])))
            for url in urls:
                target=SquareTarget(row.get('name'),row.get('city'),url,row.get('expected_location_id'),row.get('location_hint'))
                if reference:=row.get('identity_evidence'):
                    target=verify_identity_evidence(target,reference,row.get('identity_case'))
                    aliases=bindings.setdefault(target.ordering_url,{})
                    for a,b in target.location_aliases:
                        if a in aliases and aliases[a]!=b:raise ValueError('Conflicting saved Square alias')
                        aliases[a]=b
                provenance={'path':str(path),'sha256':checksum,'record':number,'recorded_url':url,
                    'record_id':row.get('osm_id') or row.get('external_source_id')}
                if row.get('identity_evidence'):provenance['identity_evidence']=row['identity_evidence']
                records.append((replace(target,provenance=(provenance,)),row.get('result') in CLOSED))
    resolved=[]
    for t,closed in records:
        aliases=bindings.get(t.ordering_url,{})
        ids=set(aliases.values())
        expected=t.expected_location_id or (next(iter(ids)) if not t.location_hint and len(ids)==1 else None)
        resolved.append((replace(t,expected_location_id=expected,location_aliases=tuple(aliases.items())),closed))
    records=resolved
    closed_keys={t.key for t,closed in records if closed}
    closed_names.update((normalized(t.name),normalized(t.city)) for t,closed in records if closed and not t.expected_location_id and not t.location_hint)
    targets={}
    for target,closed in records:
        if closed or target.key in closed_keys or (normalized(target.name),normalized(target.city)) in closed_names:continue
        if prior:=targets.get(target.key):
            if normalized(prior.city)!=normalized(target.city):raise ValueError('Conflicting Square store city')
            target=replace(prior,location_hint=prior.location_hint or target.location_hint,
                aliases=tuple(dict.fromkeys((*prior.aliases,target.name))) if target.name!=prior.name else prior.aliases,
                provenance=(*prior.provenance,*target.provenance))
        targets[target.key]=target
    # Without alias evidence, merging differently identified copies would guess the location.
    values=list(targets.values())
    for i,t in enumerate(values):
        for other in values[i+1:]:
            if t.ordering_url==other.ordering_url and (not t.expected_location_id or not other.expected_location_id):
                raise ValueError('Unresolved Square location aliases; reconcile targets')
    return values


def _matches(value,target):
    history=value.get('scope')
    if isinstance(history,dict):
        return (history.get('provider')=='square' and history.get('order_mode')=='pickup'
            and history.get('source_url')==target.ordering_url and target.expected_location_id is not None
            and history.get('restaurant_id')==target.expected_location_id)
    if value.get('platform')!='square' or value.get('order_mode')!='pickup' or value.get('source_url')!=target.ordering_url:return False
    identity=value.get('restaurant') or value.get('identity');aliases=(value.get('location_settings') or {}).get('location_aliases',{})
    if value.get('evidence_run_id')==value.get('run_id') and value.get('evidence'):
        proof=validate_setup(value['evidence']['setup'],value['run_id']);identity=proof['identity'];aliases=proof['location']['location_aliases']
    if not identity:return target.expected_location_id is None and target.location_hint is None
    location=identity['location_id']
    return (target.expected_location_id is None or location==target.expected_location_id) and (
        target.location_hint is None or target.location_hint==location or aliases.get(target.location_hint)==location or dict(target.location_aliases).get(target.location_hint)==location)


def batch_path(root,target,mode='pickup'):
    if mode!='pickup':raise ValueError('Square supports pickup only')
    root=Path(root)/mode;canonical=root/(hashlib.sha256(target.key.encode()).hexdigest()+'.json')
    candidates={canonical} if any(Path(str(canonical)+s).exists() for s in ('',*SUFFIXES)) else set()
    for path in root.glob('*.json'):
        output=path
        for suffix in SUFFIXES:
            if str(path).endswith(suffix):output=Path(str(path).removesuffix(suffix));break
        try:
            if _matches(load_checkpoint(path),target):candidates.add(output)
        except (OSError,ValueError,KeyError,TypeError,AttributeError):pass
    if len(candidates)>1:raise ValueError('Multiple Square outputs; reconcile location streams before dispatch')
    return next(iter(candidates),canonical)
