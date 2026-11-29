"""Narrow, hashed source/native rule interpretations; no generic sentinel guesses."""
from functools import lru_cache
import json
from pathlib import Path
from appfront_contract import digest


def group_fingerprint(group):
    return digest({k:group.get(k)for k in ('title','minNumOfMarkedComponentOptions','maxNumOfMarkedOptionsIncluded',
        'maxNumOfMarkedOptions','enableMultiSelectOption','parentComponentTitle','parentOptionIds')}|
        {'option_ids':[o['orderItemComponentOptionId']for o in group['orderItemComponentOptions']]})


@lru_cache(maxsize=1)
def registry():
    path=Path(__file__).parent/'fixtures/appfront-native-rules-v1/rules.json'
    value=json.loads(path.read_text());return {r['fingerprint']:r for r in value['rules']}


def resolved_limits(group):
    proof=registry().get(group_fingerprint(group))
    if not proof:return None
    return {'max_selected':proof['resolved_max_selection'],'basis':proof['basis'],'configuration_sha256':proof['fingerprint'],
            'evidence':'fixtures/appfront-native-rules-v1/rules.json'}
