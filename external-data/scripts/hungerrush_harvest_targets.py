"""Saved URL discovery and mode-specific outputs for HungerRush (no live discovery)."""
from dataclasses import dataclass
import hashlib,json,re
from pathlib import Path
from urllib.parse import urlsplit,urlunsplit
from hungerrush_contract import canonical_url
from menu_capture_storage import read_artifact
from hungerrush_data import parse_shell
@dataclass(frozen=True)
class HungerRushTarget:
 name:str
 city:str
 ordering_url:str
 expected_site_id:str|None=None
 expected_business_id:str|None=None
 expected_store_id:str|None=None
 identity_evidence:dict|None=None
 def __post_init__(self):
  if not self.name or not self.city:raise ValueError('Target name/city required')
  url=self.ordering_url
  p=urlsplit(url)
  if p.scheme=='http'and re.fullmatch(r'[a-z0-9-]+\.hungerrush\.com',p.hostname or'')and p.port in (None,80):url=urlunsplit(('https',p.netloc.removesuffix(':80'),p.path,p.query,p.fragment))
  object.__setattr__(self,'ordering_url',canonical_url(url))
  if self.identity_evidence:
   ev = dict(self.identity_evidence)
   if isinstance(ev.get('path'), str) and not Path(ev['path']).exists():
    alt = Path(__file__).resolve().parents[2] / ev['path']
    if alt.exists():
     ev['path'] = str(alt)
   native=json.loads(read_artifact(ev));identity=parse_shell(native['html'],native['url'])['identity']
   if identity['source_url']!=self.ordering_url or self.city.lower()not in identity['native_location']['city_state_postal'].lower():raise ValueError('Saved store identity mismatch')
   for key in ('site_id','business_id','store_id'):
    expected=getattr(self,'expected_'+key)
    if expected is not None and expected!=identity[key]:raise ValueError('Conflicting saved store identity')
    object.__setattr__(self,'expected_'+key,identity[key])
 @property
 def key(self):return self.ordering_url

def discover_targets(paths):
 result={};unresolved=set()
 for path in dict.fromkeys(p for p in paths if p is not None):
  p=Path(path)
  if not p.exists():continue
  if p.suffix=='.jsonl':rows=[json.loads(l)for l in p.read_text().splitlines()if l.strip()]
  elif p.suffix=='.json':
   d=json.loads(p.read_text());rows=d.get('targets',[])if isinstance(d,dict)else d
   if isinstance(d,dict):
    for entry in d.get('unresolved_entries',[]):
     if entry.get('reason')=='store_selection_required':
      ev = dict(entry['evidence'])
      if isinstance(ev.get('path'), str) and not Path(ev['path']).exists():
       alt = Path(__file__).resolve().parents[2] / ev['path']
       if alt.exists():
        ev['path'] = str(alt)
      native=json.loads(read_artifact(ev));soup=__import__('bs4').BeautifulSoup(native['html'],'html.parser')
      if urlsplit(native['url']).hostname!=urlsplit(entry['ordering_url']).hostname or not soup.select_one('#Zip')or not soup.select_one('#findStore')or soup.select_one('#carryout').get('data-url')!='':raise ValueError('Invalid unresolved store gate evidence')
      unresolved.add(canonical_url(entry['ordering_url']))
  else:
   rows=[]
   for l in p.read_text().splitlines():
    if not l.startswith('|'):continue
    cells=[c.strip()for c in l.strip('|').split('|')]
    if cells and cells[0].isdigit():cells=cells[1:]
    for u in re.findall(r'https://[^\s<>\[\]()`,|]+',l):
     try:canonical_url(u)
     except ValueError:continue
     rows.append({'name':cells[0],'city':cells[1],'ordering_url':u})
  for row in rows:
   if row.get('result')in ('permanently_closed','temporarily_closed','resolution_failed'):continue
   urls=[row.get(k)for k in ('ordering_url','hungerrush_url','pos_url')if row.get(k)]
   for u in row.get('ordering_urls',[]):
    if isinstance(u,str):urls.append(u)
    elif isinstance(u,dict)and u.get('provider','').lower()=='hungerrush':urls.append(u['url'])
   for u in urls:
    try:HungerRushTarget(row.get('name'),row.get('city'),u)
    except ValueError:continue
    t=HungerRushTarget(row.get('name'),row.get('city'),u,**{k:row.get(k)for k in ('expected_site_id','expected_business_id','expected_store_id','identity_evidence')})
    if t.key in result and result[t.key]!=t:
     existing=result[t.key]
     if existing.city.casefold()!=t.city.casefold():raise ValueError('Conflicting HungerRush targets')
     merged={}
     for field in ('expected_site_id','expected_business_id','expected_store_id','identity_evidence'):
      a,b=getattr(existing,field),getattr(t,field)
      if a is not None and b is not None and a!=b:raise ValueError('Conflicting HungerRush targets')
      merged[field]=a if a is not None else b
     t=HungerRushTarget(existing.name,existing.city,existing.ordering_url,**merged)
    result[t.key]=t
 return [t for key,t in result.items()if key not in unresolved]

def batch_path(root,target,mode='pickup'):
 if mode!='pickup':raise ValueError('HungerRush supports pickup only')
 slug=re.sub(r'[^a-z0-9]+','-',target.name.lower()).strip('-')
 return Path(root)/'pickup'/(slug+'-'+hashlib.sha256(target.key.encode()).hexdigest()[:12]+'.json')
