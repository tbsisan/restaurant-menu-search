#!/usr/bin/env python3
"""Project-standard export of a validated AppFront publication; preserve IDs/trees."""
import argparse
from collections import OrderedDict
import json
from pathlib import Path

from appfront_capture_storage import validate_publication
from appfront_contract import AppFrontError
from menu_capture_storage import atomic_json


def parse_capture(value):
    validate_publication(value)
    sections=OrderedDict()
    for product in value['result']:
        ident=product['item_id'];detail=value['details'].get(ident)
        item={'source_item_id':ident,'title':product['name'],'ingredients_or_description':product['description'],
              'serving_sizes':product['serving_sizes'],'options_status':detail['options_status']if detail else'unexpanded',
              'option_groups':detail['option_groups']if detail else[], 'detail_supported':detail['detail_supported']if detail else False}
        sections.setdefault(product['category_id'],{'section_id':product['category_id'],'section':product['category_name'],'items':[]})['items'].append(item)
    return {'source':{'platform':'appfront','url':value['source_url'],'business_id':value['identity']['business_id'],
                      'branch_id':value['identity']['branch_id'],'context':value['context'],'status':value['status']},
            'menu_sections':list(sections.values()),'hidden_products':[p for p in value['products'].values()if p['branch_candidate']and p['visibility']=='hidden'],
            'offers':value['offers'],'completion':value['completion']}


def main():
    p=argparse.ArgumentParser(description=__doc__);p.add_argument('input',type=Path);p.add_argument('output',type=Path);args=p.parse_args()
    result=parse_capture(json.loads(args.input.read_text()));atomic_json(args.output,result)
    print(json.dumps({'sections':len(result['menu_sections']),'ordinary_items':sum(len(s['items'])for s in result['menu_sections']),
                      'hidden_products':len(result['hidden_products']),'offers':len(result['offers']),'status':result['source']['status']}))


if __name__=='__main__':main()
