from __future__ import annotations

import math
import re
import unicodedata
from collections import Counter, defaultdict
from dataclasses import asdict, dataclass, field
from difflib import SequenceMatcher
from statistics import mean, median, pstdev
from typing import Callable

VERSION = '1.5'


def norm(text):
    text = unicodedata.normalize('NFKD', str(text)).casefold()
    text = ''.join(c for c in text if not unicodedata.combining(c))
    text = text.replace('’', "'").replace("'", '').replace('&', ' and ')
    return ' '.join(re.findall(r'[^\W_]+', text, re.UNICODE))


def name_norm(text):
    normalized = norm(text)
    def latin(c):
        return c.isalpha() and 'LATIN' in unicodedata.name(c, '')
    # Require a Latin-script word, not just a menu code such as L12 or 64a.
    if not any(len(word) >= 2 and all(latin(c) for c in word)
               for word in normalized.split()):
        return normalized
    return ' '.join(''.join(' ' if c.isalpha() and not latin(c) else c
                           for c in normalized).split())


@dataclass
class Item:
    id: str
    restaurant_id: str
    source: str
    name: str
    category: str = ''
    description: str = ''
    options: list = field(default_factory=list)
    price_cents: int | None = None
    currency: str = 'USD'
    price_basis: str = 'base'
    fulfillment: str = 'unknown'
    promotion: bool = False
    attributes: dict = field(default_factory=dict)
    provenance: dict = field(default_factory=dict)


def identity(item):
    # Keep quantity and size tokens. Menu codes are moved out only after tier detection.
    name = name_norm(item.name)
    context = name + ' ' + norm(item.category)
    attrs = dict(item.attributes)
    for tier, pattern in [('lunch', r'\blunch\b|^l\s*\d+\b'),
                          ('combo', r'\bcombo\b|\bcombination plate\b|^c\s*\d+\b'),
                          ('catering', r'\bcatering\b|\bparty tray\b'),
                          ('kids', r'\bkids?\b|\bchildren\b'),
                          ('a_la_carte', r'\ba la carte\b')]:
        if re.search(pattern, context):
            attrs.setdefault('tier', tier)
            break
    size = re.search(r'\b(small|sm|medium|med|large|lg|xl|personal|family)\b', name)
    if size:
        attrs.setdefault('size', {'sm':'small','med':'medium','lg':'large'}.get(size[0], size[0]))
    for key, pattern in [('count',r'\b(\d+)\s*(?:pc|pcs|piece|pieces|count)\b'),
                         ('inches',r'(\d+(?:\.\d+)?)\s*(?:["″”]|inch|inches)')]:
        v = re.search(pattern, item.name.casefold())
        if v: attrs.setdefault(key, v[1])
    proteins = set(re.findall(r'\b(?:chicken|beef|pork|shrimp|lamb|tofu|salmon|turkey)\b', name))
    if proteins: attrs.setdefault('proteins', sorted(proteins))
    name = re.sub(r'^(?:[a-z]{1,2}\s*)?\d+\s+', '', name) if re.match(r'^\s*(?:[A-Za-z]{1,2}\s*)?\d+[.)]\s*', item.name) else name
    return name, attrs


def conflicts(a, b):
    aa, bb = identity(a)[1], identity(b)[1]
    return [k for k in aa.keys() & bb.keys() if aa[k] != bb[k]]


def similarity(a, b):
    if not a or not b: return 0.0
    a, b = norm(a), norm(b)
    sa, sb = set(a.split()), set(b.split())
    # SequenceMatcher's tie-breaking can depend on argument order. Average both
    # orientations so one unordered item pair always has one text similarity.
    character_score = (SequenceMatcher(None, a, b).ratio() +
                       SequenceMatcher(None, b, a).ratio()) / 2
    return max(character_score,
               2 * len(sa & sb) / max(1, len(sa) + len(sb)))


def option_text(options):
    parts=[]
    def walk(value):
        if isinstance(value,list):
            for child in value:walk(child)
        elif isinstance(value,dict):
            if value.get('type')=='item':return  # Cross-sells are not modifiers.
            for key in ('name','group','description'):
                if isinstance(value.get(key),str) and value[key]:parts.append(value[key])
            for key in ('options','nested','nestedExtrasList','option_groups'):
                walk(value.get(key))
    walk(options)
    return ' '.join(parts)


def comparable(a, b):
    return (a.price_cents is not None and b.price_cents is not None
            and a.price_cents > 0 and b.price_cents > 0
            and a.currency == b.currency and a.price_basis == b.price_basis
            and a.price_basis in ('base', 'required_minimum', 'fixed')
            and not a.promotion and not b.promotion
            and a.fulfillment != 'unknown' and b.fulfillment != 'unknown')


def price_scope(a,b):
    return (a.currency,a.price_basis,a.fulfillment,b.currency,b.price_basis,b.fulfillment)


def fit_price(pairs, minimum):
    pairs = [(a,b) for a,b in pairs if comparable(a,b)]
    if len(pairs) < minimum or len({price_scope(a,b) for a,b in pairs}) != 1: return None
    ratios = [b.price_cents / a.price_cents for a,b in pairs]
    factor = median(ratios)
    residuals = [abs(b.price_cents - factor*a.price_cents) / max(100, factor*a.price_cents) for a,b in pairs]
    # Robust, explicit reliability gate. Irregular/additive pricing stays disabled.
    inliers = [i for i,r in enumerate(residuals) if r <= .035 or abs(pairs[i][1].price_cents-factor*pairs[i][0].price_cents) <= 8]
    if len(inliers) < minimum or len(inliers)/len(pairs) < .85: return None
    factor = median([ratios[i] for i in inliers])
    return dict(factor=factor, anchors=len(pairs), inliers=len(inliers),
                tolerance_fraction=max(.035, 3*median(residuals)),
                anchor_pairs=[[a.id,b.id] for a,b in pairs])


def price_reference(left, rights, trusted_pairs):
    """Descriptive snapshot averages; unknown fulfillment is disclosed, not inferred."""
    excluded_right = {x.id for x in rights}
    eligible = [(a,b) for a,b in trusted_pairs
                if a.restaurant_id == b.restaurant_id == left.restaurant_id
                and a.source == left.source and a.id != left.id
                and b.id not in excluded_right
                and a.price_cents is not None and b.price_cents is not None
                and a.price_cents > 0 and b.price_cents > 0
                and a.currency == b.currency and a.price_basis == b.price_basis
                and a.price_basis in ('base','required_minimum','fixed')
                and not a.promotion and not b.promotion]
    def summary(pairs, minimum):
        if not pairs:
            return {'status':'unavailable','anchor_count':0}
        ratios = [b.price_cents/a.price_cents for a,b in pairs]
        center = median(ratios)
        share = sum(abs(b.price_cents-center*a.price_cents) <= max(8,.035*center*a.price_cents)
                    for a,b in pairs)/len(pairs)
        return dict(status='observed_snapshot_average', anchor_count=len(pairs),
                    mean_price_ratio=mean(ratios), mean_markup_percent=100*(mean(ratios)-1),
                    median_price_ratio=center,
                    mean_delta_cents=mean([b.price_cents-a.price_cents for a,b in pairs]),
                    markup_stddev_percentage_points=100*pstdev(ratios),
                    consistent_ratio=len(pairs)>=minimum and share>=.85,
                    fulfillment_verified=all(comparable(a,b) for a,b in pairs),
                    anchor_pairs=[[a.id,b.id] for a,b in pairs])
    comparisons=[]
    for i,right in enumerate(rights):
        scoped=[(a,b) for a,b in eligible if b.source==right.source and
                price_scope(a,b)==price_scope(left,right)]
        local=[(a,b) for a,b in scoped if norm(a.category)==norm(left.category)
               and norm(b.category)==norm(right.category)] if left.category and right.category else []
        comparisons.append(dict(candidate_index=i, restaurant=summary(scoped,6),
                                category_pair=summary(local,4)))
    return dict(direction='candidate source price divided by left source price',
                basis='Accepted identity anchors and unique same-name pairs within matching categories can supply price evidence. '
                      'The reference excludes the left item and every shortlisted candidate.',
                caveat='Descriptive snapshot averages, not guaranteed current markup policies. Unknown fulfillment remains unverified. '
                       'Inconsistent or sparse averages are weak context, not an expected price rule. '
                       'Price agreement cannot establish item identity or override explicit variant differences.',
                comparisons=comparisons)


def match_menus(left: list[Item], right: list[Item], judge: Callable | None = None,
                max_judgments=20):
    if not left or not right: raise ValueError('Both menus must contain items')
    if len({x.restaurant_id for x in left+right}) != 1:
        raise ValueError('Match exactly one confirmed restaurant location at a time')
    if len({x.source for x in left}) != 1 or len({x.source for x in right}) != 1 or left[0].source == right[0].source:
        raise ValueError('Each menu must have one distinct source identifier')
    restaurant_id = left[0].restaurant_id
    sources = [left[0].source, right[0].source]
    popularity = []
    def without_popularity_shelves(items):
        regular = [x for x in items if norm(x.category) != 'most ordered']
        for item in items:
            if norm(item.category) != 'most ordered':
                continue
            equivalent = [x for x in regular if x.id == item.id]
            if not equivalent:
                equivalent = [x for x in regular if norm(x.name) == norm(item.name) and
                              x.price_cents == item.price_cents]
            popularity.append(dict(item=asdict(item),
                                   linked_item_ids=[equivalent[0].id] if len(equivalent) == 1 else []))
        return regular
    left = without_popularity_shelves(left)
    right = without_popularity_shelves(right)
    for side in (left,right):
        if len({x.id for x in side}) != len(side): raise ValueError('Duplicate source item IDs; deduplicate by ID before matching')
    if max_judgments < 0: raise ValueError('max_judgments must be nonnegative')
    identities = {id(x): identity(x) for x in left+right}
    section_keys = {id(x): (norm(x.category), identities[id(x)][0]) for x in left + right}
    ln, rn = Counter(identities[id(x)][0] for x in left), Counter(identities[id(x)][0] for x in right)
    left_section_counts = Counter(section_keys[id(x)] for x in left)
    right_section_counts = Counter(section_keys[id(x)] for x in right)
    anchors = []
    price_anchors = []
    section_price_pairs = set()
    pairs = []
    for a in left:
        for b in right:
            an, aa = identities[id(a)]; bn, ba = identities[id(b)]
            bad = [k for k in aa.keys() & ba.keys() if aa[k] != ba[k]]
            name = similarity(an,bn)
            desc = similarity(a.description,b.description)
            if name < .55 and desc < .55: continue
            exact = bool(an) and an == bn
            # Identity anchors require agreement on known qualifiers.
            context_ok = (not a.description or not b.description or desc >= .55)
            category_ok = (not a.category or not b.category or similarity(a.category,b.category) >= .6 or desc >= .8)
            anchor = exact and ln[an] == rn[bn] == 1 and aa == ba and not bad and context_ok and category_ok
            if anchor: anchors.append((a,b))
            section_key = section_keys[id(a)]
            section_price_anchor = (
                exact and not bad and bool(section_key[0]) and section_key == section_keys[id(b)]
                and left_section_counts[section_key] == right_section_counts[section_key] == 1
            )
            if section_price_anchor:
                section_price_pairs.add((a.id, b.id))
            if anchor or section_price_anchor:
                price_anchors.append((a, b))
            score = .97 if anchor else .72*name + .16*desc + .07*similarity(option_text(a.options),option_text(b.options)) + .05*similarity(a.category,b.category)
            pairs.append(dict(left_id=a.id, right_id=b.id, score=score, name_score=name,
                              description_score=desc, conflicts=bad, anchor=anchor,
                              price=None, price_comparable=comparable(a,b), status='rejected' if bad else 'review'))
    cats = defaultdict(list)
    for a,b in price_anchors: cats[(section_keys[id(a)][0], section_keys[id(b)][0])].append((a,b))
    # Leave the evaluated pair out of its own price model (including anchors).
    left_by = {a.id:a for a in left}; right_by = {b.id:b for b in right}
    for p in pairs:
        if p['conflicts']: continue
        a,b = left_by[p['left_id']], right_by[p['right_id']]
        if not comparable(a,b): continue
        scope = price_scope(a, b)
        independent = [
            (x, y) for x, y in price_anchors
            if x.id != a.id and y.id != b.id and comparable(x, y) and price_scope(x, y) == scope
        ]
        category = (section_keys[id(a)][0], section_keys[id(b)][0])
        local = [(x, y) for x, y in independent if (section_keys[id(x)][0], section_keys[id(y)][0]) == category]
        model = fit_price(local,4) if all(category) else None
        level = 'category'
        if model is None:
            global_model = fit_price(independent,6)
            # Never impose a global markup on an unrepresented or inconsistent category.
            if global_model and len(local) >= 2 and all(abs(y.price_cents-global_model['factor']*x.price_cents) <= max(8,.05*global_model['factor']*x.price_cents) for x,y in local if comparable(x,y)):
                model=global_model;level='restaurant'
        if model:
            expected=a.price_cents*model['factor']; delta=abs(b.price_cents-expected)
            outside=delta>max(10,expected*model['tolerance_fraction'])
            p['price']=dict(**model,level=level,expected_cents=round(expected),actual_cents=b.price_cents,outlier=outside)
            # Price can demote a candidate; agreement is never sufficient to promote it.
            if outside:
                p['score']-=.22
                p['price_conflict']=True
    def competitors(p):
        return [q for q in pairs if not q['conflicts'] and q is not p and
                (q['left_id']==p['left_id'] or q['right_id']==p['right_id'])]
    # Decide jointly: ties or competition on either source remain unlinked.
    for p in pairs:
        if p['conflicts']: continue
        other=max([q['score'] for q in competitors(p)],default=0)
        if p['anchor'] and not p.get('price_conflict') and p['score']-other>=.08:
            p['status']='accepted';p['method']='unique_identity'
    calls=0
    if judge:
        reference_ids = section_price_pairs | {
            (p['left_id'], p['right_id']) for p in pairs if p['anchor'] and p['status'] == 'accepted'
        }
        reference_pairs = [(a, b) for a, b in price_anchors if (a.id, b.id) in reference_ids]
        # Batch all candidate questions for one item into a single Jev request.
        prioritized=sorted(left,key=lambda a:(-max([p['score'] for p in pairs if p['left_id']==a.id and p['status']=='review'],default=0),a.id))
        for a in prioritized:
            candidates=[p for p in pairs if p['left_id']==a.id and p['status']=='review']
            if any(p['left_id']==a.id and p['status']=='accepted' for p in pairs): continue
            if not candidates or calls>=max_judgments: continue
            candidates=sorted(candidates,key=lambda p:(-p['score'],p['right_id']))[:5]
            calls+=1
            previous_scores={p['right_id']:p['score'] for p in candidates}
            try:
                rights=[right_by[p['right_id']] for p in candidates]
                if hasattr(judge,'judge_with_price_reference'):
                    reference=price_reference(a,rights,reference_pairs)
                    for p in candidates:p['jev_price_reference']=reference
                    result=judge.judge_with_price_reference(a,rights,reference)
                else:
                    result=judge(a,rights)
                for p in candidates:
                    evidence=result.get(p['right_id'])
                    if evidence is None: continue
                    p['jev']=evidence
                    s=evidence['same_item']; v=evidence['same_variant']
                    if not all(not isinstance(n,bool) and isinstance(n,(float,int)) and math.isfinite(n) and 0<=n<=1 for n in (s,v)):
                        raise ValueError('Invalid Jev probabilities')
                    p['score']=min(s,v) - (.22 if p.get('price_conflict') else 0)
                    if s<.1 or v<.1: p['status']='rejected'
            except Exception as e:
                # Consume failed attempts too, leave decisions reviewable; no credential/body logs.
                for p in candidates:
                    p['judge_error']=type(e).__name__
                    p.pop('jev',None)
                    p['score']=previous_scores[p['right_id']]
                    p['status']='review'
        for p in pairs:
            if p['status']!='review' or 'jev' not in p or p.get('price_conflict'): continue
            other=max([q['score'] for q in competitors(p) if q['status']!='rejected'],default=0)
            if p['score']>=.97 and p['score']-other>=.08:
                p['status']='accepted';p['method']='jev_identity_and_variant'
    # Validate one-to-one links; collisions remain review, never a greedy forced assignment.
    accepted=[p for p in pairs if p['status']=='accepted']
    for p in accepted:
        if any(q is not p and (q['left_id']==p['left_id'] or q['right_id']==p['right_id']) for q in accepted):
            p['status']='review';p['method']='assignment_collision'
    accepted=[p for p in pairs if p['status']=='accepted']
    return dict(version=VERSION,restaurant_id=restaurant_id,
                sources=sources,popularity_observations=popularity,
                price_models=dict(global_model=fit_price(price_anchors,6),categories=[dict(categories=list(k),model=fit_price(v,4)) for k,v in cats.items()]),
                price_anchors=[[a.id,b.id] for a,b in price_anchors],
                anchors=[[a.id,b.id] for a,b in anchors],judgment_requests=calls,
                matches=accepted,candidates=pairs,
                unmatched_left=[a.id for a in left if not any(p['left_id']==a.id for p in accepted)],
                unmatched_right=[b.id for b in right if not any(p['right_id']==b.id for p in accepted)])
