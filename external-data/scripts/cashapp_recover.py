#!/usr/bin/env python3
"""Replay only a validated interrupted Cash App publication using original times."""
import argparse
import json
from pathlib import Path
from cashapp_runtime import replay_pending, DEFAULT_MAX_AGE_HOURS


def main():
    p=argparse.ArgumentParser(description=__doc__);p.add_argument('output',type=Path)
    p.add_argument('--max-age-hours',type=float,default=DEFAULT_MAX_AGE_HOURS)
    args=p.parse_args();result=replay_pending(args.output,max_age_hours=args.max_age_hours)
    print(json.dumps({'status':result['status'],'complete':result['complete'],'original_run_id':result['run_id'],
        'scope':result['completion']['scope']}))


if __name__=='__main__':main()
