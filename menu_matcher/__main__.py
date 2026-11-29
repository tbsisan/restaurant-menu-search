import argparse
import json
from dataclasses import asdict
from pathlib import Path
from .adapters import load_menu
from .engine import match_menus
from .jev import Jev
from .storage import save_run


def main():
    p=argparse.ArgumentParser(description='Match two menu snapshots from a confirmed restaurant location.')
    p.add_argument('left');p.add_argument('right');p.add_argument('--restaurant-id',required=True)
    p.add_argument('--left-source',required=True);p.add_argument('--right-source',required=True)
    for side in ('left','right'):p.add_argument('--'+side+'-mode',choices=['pickup','delivery','unknown'],default='unknown')
    p.add_argument('--database',help='Append an auditable matching run to SQLite');p.add_argument('--out',required=True);p.add_argument('--jev',action='store_true')
    p.add_argument('--jev-cache',default='artifacts/menu-matcher-jev.sqlite3')
    p.add_argument('--jev-model',default='jev-1.14.0');p.add_argument('--max-judgments',type=int,default=20)
    a=p.parse_args()
    left=load_menu(a.left,a.restaurant_id,a.left_source,a.left_mode)
    right=load_menu(a.right,a.restaurant_id,a.right_source,a.right_mode)
    if a.jev:Path(a.jev_cache).parent.mkdir(parents=True,exist_ok=True)
    judge=Jev(a.jev_cache,a.jev_model) if a.jev else None
    result=match_menus(left,right,judge,a.max_judgments)
    result['inputs']={'left':[asdict(i) for i in left],'right':[asdict(i) for i in right]}
    result['live_jev_calls']=judge.live_calls if judge else 0
    if a.database:result['run_id']=save_run(a.database,result)
    out=Path(a.out);out.parent.mkdir(parents=True,exist_ok=True);out.write_text(json.dumps(result,indent=2,ensure_ascii=False)+'\n')
    print(json.dumps({k:v for k,v in result.items() if k in ('version','restaurant_id','judgment_requests','live_jev_calls')}))
    print(f'{len(left)} / {len(right)} items; {len(result["matches"])} accepted links; {sum(x["status"]=="review" for x in result["candidates"])} review candidates; report {out}')

if __name__=='__main__':main()
