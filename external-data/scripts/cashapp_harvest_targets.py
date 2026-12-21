"""Saved public cashtag/location targets; no provider-mention-only jobs."""
from dataclasses import dataclass, replace
import hashlib
import json
from pathlib import Path
import re
from cashapp_contract import canonical_url, token
from menu_capture_storage import read_artifact
from cashapp_data import decode_packet


@dataclass(frozen=True)
class CashAppTarget:
    name: str
    city: str
    ordering_url: str
    expected_location_id: str|None = None
    aliases: tuple = ()
    provenance: tuple = ()
    def __post_init__(self):
        if not all(isinstance(x,str) and x.strip() for x in (self.name,self.city)):raise ValueError('Cash App target lacks name/city')
        match=re.search(r'/l/(CALL_[A-Za-z0-9_-]+)/pickup',self.ordering_url)
        hint=match[1] if match else None
        if hint and self.expected_location_id and hint!=self.expected_location_id:raise ValueError('Conflicting Cash App location')
        expected=self.expected_location_id or hint
        if expected:token(expected,'CALL_')
        object.__setattr__(self,'ordering_url',canonical_url(self.ordering_url))
        object.__setattr__(self,'expected_location_id',expected)
        object.__setattr__(self,'aliases',tuple(self.aliases));object.__setattr__(self,'provenance',tuple(self.provenance))
    @property
    def key(self):return self.ordering_url+('#location='+self.expected_location_id if self.expected_location_id else '')
    @property
    def request_url(self):return self.ordering_url+('/l/'+self.expected_location_id+'/pickup' if self.expected_location_id else '')


def discover_targets(paths):
    targets={};records=[];bindings={}
    for path in dict.fromkeys(p for p in paths if p):
        path=Path(path);raw=path.read_bytes();checksum=hashlib.sha256(raw).hexdigest()
        if path.suffix=='.jsonl':rows=[json.loads(x) for x in raw.decode().splitlines() if x.strip()]
        elif path.suffix=='.json':
            value=json.loads(raw);rows=value['targets'] if isinstance(value,dict) and 'targets' in value else value
        else:
            rows=[]
            for line in raw.decode().splitlines():
                cells=[x.strip() for x in line.strip().strip('|').split('|')]
                if not line.startswith('|') or len(cells)<3:continue
                if cells[0].isdigit():cells=cells[1:]
                for url in re.findall(r'https://cash\.app/[^\s<>\[\]\(\)`|]+',line):rows.append({'name':cells[0],'city':cells[1],'cashapp_url':url})
        if not isinstance(rows,list):raise ValueError('Invalid saved Cash App targets')
        for index,row in enumerate(rows):
            if not isinstance(row,dict):raise ValueError('Invalid Cash App target')
            if row.get('result') in ('permanently_closed','temporarily_closed','resolution_failed'):continue
            urls=[row[k] for k in ('cashapp_url','ordering_url','pos_url') if isinstance(row.get(k),str) and row[k].startswith('https://cash.app/$')]
            for entry in row.get('ordering_urls',[]):
                u=entry.get('url') if isinstance(entry,dict) else entry
                if isinstance(u,str) and u.startswith('https://cash.app/$'):urls.append(u)
            for url in dict.fromkeys(urls):
                target=CashAppTarget(row.get('name'),row.get('city'),url,row.get('expected_location_id'),provenance=({'path':str(path),'sha256':checksum,'record':index+1,'recorded_url':url},))
                proof=row.get('identity_evidence')
                if proof:
                    native=json.loads(read_artifact(proof['native']))
                    packet=json.loads(read_artifact(proof['locations']))
                    locations=decode_packet(packet,'nearby_locations')['local_locations']
                    matches=[l for l in locations if l['token']==target.expected_location_id]
                    if len(matches)!=1 or canonical_url(native['url'])!=target.ordering_url:raise ValueError('Invalid Cash App alias evidence')
                    loc=matches[0]
                    if loc['name'] not in native['text'] or loc['address']['address_line_1'] not in native['text']:raise ValueError('Invalid Cash App alias evidence')
                    target=replace(target,name=loc['name'],city=loc['address']['locality'])
                    bindings[target.key]=target
                records.append(target)
    for target in records:
        if binding:=bindings.get(target.key):
            target=replace(target,name=binding.name,city=binding.city,aliases=tuple(dict.fromkeys((*target.aliases,target.name))))
        if old:=targets.get(target.key):
            if old.city.casefold()!=target.city.casefold():raise ValueError('Conflicting Cash App city')
            target=replace(old,aliases=tuple(dict.fromkeys((*old.aliases,*target.aliases,target.name))),provenance=(*old.provenance,*target.provenance))
        targets[target.key]=target
    # A root cashtag cannot inherit a location just from another discovery URL.
    for root in list(targets.values()):
        if root.expected_location_id:continue
        locations=[t for t in targets.values() if t.ordering_url==root.ordering_url and t.expected_location_id]
        if locations:raise ValueError('Unproven Cash App root/location alias; supply expected_location_id and source evidence')
    return list(targets.values())


def batch_path(directory,target,mode='pickup'):
    if mode!='pickup':raise ValueError('Cash App supports pickup only')
    suffix=hashlib.sha256(target.key.encode()).hexdigest()[:16]
    slug=re.sub('[^a-z0-9]+','-',target.name.lower()).strip('-')
    return Path(directory)/(slug+'-'+suffix+'-cashapp-pickup.json')
