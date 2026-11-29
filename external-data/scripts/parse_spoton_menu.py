#!/usr/bin/env python3
"""Validate and export a normalized SpotOn worker capture without losing options.

The current worker already parses categories and recursive details. The retired
card/name-based conversion is archived in legacy/parse_spoton_card_capture.py.
"""
import argparse
from pathlib import Path

from menu_capture_storage import atomic_json, load_checkpoint
from spoton_capture_storage import validate_capture


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('input',type=Path);parser.add_argument('output',type=Path)
    args=parser.parse_args();value=load_checkpoint(args.input,schema_version=1)
    if value is None:raise ValueError('SpotOn capture missing')
    validate_capture(value,output=args.input)
    atomic_json(args.output,value)
    print({'status':value['status'],'items':len(value['result']),'output':str(args.output)})


if __name__=='__main__':main()
