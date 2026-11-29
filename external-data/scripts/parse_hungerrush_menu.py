#!/usr/bin/env python3
"""Reparse saved HungerRush category/detail packets without new observations/freshness."""
import argparse,json
from pathlib import Path
from hungerrush_data import parse_shell,parse_category,parse_detail
from hungerrush_capture_storage import inventory
from hungerrush_contract import PARTIAL_CAPABILITY

def main():
 p=argparse.ArgumentParser(description=__doc__);p.add_argument('shell',type=Path);p.add_argument('--url',required=True);p.add_argument('--category',nargs=2,action='append',metavar=('SOURCE_URL','PACKET'),required=True);p.add_argument('--detail',nargs=2,action='append',metavar=('ITEM_ID','PACKET'),default=[]);p.add_argument('--output',type=Path,required=True);a=p.parse_args()
 setup=parse_shell(a.shell.read_text(),a.url);packets={u:json.loads(Path(f).read_text())for u,f in a.category};items=inventory(packets,setup['identity']);details=[]
 for ident,path in a.detail:
  found=[i for i in items if i['item_id']==ident]
  if len(found)!=1:raise ValueError('Item context ambiguous or missing')
  details.append(parse_detail(json.loads(Path(path).read_text()),setup['identity'],found[0]))
 result={'schema_version':1,'platform':'hungerrush','reparse_only':True,'new_observation':False,'freshness_renewed':False,'capability':PARTIAL_CAPABILITY,'identity':setup['identity'],'items':items,'details':details,'full_price_complete':False,'orderable_verified':False,'original_observation_windows':[{k:v for k,v in packet.items()if k in ('requested_url','started_at','finished_at')}for packet in packets.values()]}
 a.output.parent.mkdir(parents=True,exist_ok=True);a.output.write_text(json.dumps(result,indent=2,ensure_ascii=False)+'\n');return 0
if __name__=='__main__':raise SystemExit(main())
