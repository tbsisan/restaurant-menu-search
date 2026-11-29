"""Saved AppFront targets and aliases authenticated by directory source evidence."""
from dataclasses import dataclass, replace
import hashlib
import json
from pathlib import Path
from urllib.parse import urlsplit,parse_qs

from appfront_contract import AppFrontError, origin, native_id
from appfront_data import decode_source, parse_directory
from menu_capture_storage import read_artifact


@dataclass(frozen=True)
class AppFrontTarget:
    name: str
    city: str
    ordering_url: str
    branch_id: str
    branch_name: str | None = None
    branch_address: str | None = None
    business_id: str | None = None
    identity_evidence: dict | None = None
    entry_urls: tuple = ()
    provenance: tuple = ()
    aliases: tuple = ()

    def __post_init__(self):
        if not self.name or not self.city: raise AppFrontError('invalid_saved_target')
        native_id(self.branch_id);base=origin(self.ordering_url)
        entries=tuple(dict.fromkeys([base,*(origin(u)for u in self.entry_urls)]))
        if self.identity_evidence:
            identities=[]
            for ref in self.identity_evidence.get('directories',[]):
                packet=decode_source(read_artifact(ref))
                if packet.get('platform')=='appfront'and packet.get('schema_version')==1 and'data'in packet:
                    from appfront_capture_storage import read,validate_packet
                    packet=validate_packet(read(ref))
                url=packet.get('url')or packet.get('response_url')or packet.get('requested_url')
                if packet.get('status')!=200 or url!=origin(url)+'/shared-data.json':raise AppFrontError('invalid_target_source')
                identities.append(parse_directory(packet['body'],source_url=url,branch_id=self.branch_id,
                    expected_name=self.branch_name,expected_address=self.branch_address))
            if set(i['source_origin']for i in identities)!=set(entries):raise AppFrontError('unproven_custom_domain_alias')
            if len({(i['business_id'],i['branch_id'],i['address'])for i in identities})!=1:raise AppFrontError('conflicting_alias_identity')
            ident=identities[0]
            if ' '.join(self.city.split()).casefold()not in' '.join(ident['address'].split()).casefold():raise AppFrontError('target_city_mismatch')
            if self.business_id and self.business_id!=ident['business_id']:raise AppFrontError('business_identity_mismatch')
            object.__setattr__(self,'business_id',ident['business_id'])
            object.__setattr__(self,'branch_name',ident['name']);object.__setattr__(self,'branch_address',ident['address'])
        elif not urlsplit(base).hostname.endswith('.appfront.app') or len(entries)>1:
            raise AppFrontError('unproven_custom_domain')
        object.__setattr__(self,'ordering_url',base);object.__setattr__(self,'entry_urls',entries)
        object.__setattr__(self,'aliases',tuple(self.aliases))

    @property
    def key(self):return (self.business_id if self.business_id and self.identity_evidence else self.ordering_url)+':'+self.branch_id


def discover_targets(paths):
    records=[]
    for path in dict.fromkeys(p for p in paths if p is not None):
        path=Path(path)
        if not path.exists():continue
        content=path.read_bytes();checksum=hashlib.sha256(content).hexdigest()
        if path.suffix=='.jsonl':input_rows=[decode_source(line)for line in content.splitlines()if line.strip()]
        elif path.suffix=='.json':
            value=decode_source(content);input_rows=value.get('targets',[])
        else:continue
        for index,row in enumerate(input_rows):
            provider=(row.get('provider')or'').casefold()
            if not provider and any(str(v).casefold()in ('appfront','appfront.app','appfront.ai')for v in(row.get('providers')or[])):
                provider='appfront'
            url=row.get('appfront_url')or row.get('ordering_url')or row.get('pos_url')
            if not url or provider and provider!='appfront':continue
            if not (provider=='appfront'or urlsplit(url).hostname.endswith('.appfront.app')):continue
            if row.get('result')in ('permanently_closed','temporarily_closed','resolution_failed'):continue
            query=parse_qs(urlsplit(url).query);branch_id=row.get('branch_id')or(query.get('branchId')or[None])[0]
            if not branch_id:continue
            if not urlsplit(url).hostname.endswith('.appfront.app')and not row.get('identity_evidence'):continue
            target=AppFrontTarget(row.get('name'),row.get('city'),url,branch_id,row.get('branch_name')or(query.get('branchName')or[None])[0],row.get('branch_address'),
                row.get('business_id'),row.get('identity_evidence'),tuple(row.get('entry_urls',())),
                ({'path':str(path),'sha256':checksum,'record':index+1},))
            records.append(target)
    bindings={}
    for target in records:
        if target.identity_evidence:
            for entry in target.entry_urls:
                key=(entry,target.branch_id)
                if key in bindings and bindings[key].business_id!=target.business_id:raise AppFrontError('conflicting_alias_identity')
                bindings[key]=target
    result={}
    for target in records:
        proof=bindings.get((target.ordering_url,target.branch_id))
        if proof and not target.identity_evidence:
            target=replace(target,business_id=proof.business_id,identity_evidence=proof.identity_evidence,entry_urls=proof.entry_urls,
                           branch_name=target.branch_name or proof.branch_name,branch_address=target.branch_address or proof.branch_address)
        if target.key in result:
            prior=result[target.key]
            if prior.branch_address!=target.branch_address or prior.city.casefold()!=target.city.casefold():raise AppFrontError('conflicting_saved_targets')
            target=replace(prior,provenance=(*prior.provenance,*target.provenance),
                aliases=tuple(dict.fromkeys([*prior.aliases,*target.aliases,*([target.name]if target.name!=prior.name else[])])))
        result[target.key]=target
    return list(result.values())


def batch_path(root,target,mode='pickup'):
    if mode!='pickup':raise AppFrontError('unsupported_order_mode')
    return Path(root)/mode/(hashlib.sha256(target.key.encode()).hexdigest()+'.json')
