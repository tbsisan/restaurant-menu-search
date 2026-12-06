"""Evidence and probability scoring for non-chain branch candidates. Unknown fields have zero log evidence."""

from bisect import bisect_right
from difflib import SequenceMatcher
from functools import lru_cache
import math

from branch_probability_data import metres
from restaurant_address_matching import compare_streets
from restaurant_name_matching import compare_names, word_frequency

# The full address is reported as a marginal. Its street and number enter the joint model once each.
JOINT = ("name_agreement", "name_rarity", "spelling", "street", "number", "phone", "pin", "website")
EDGES = {
    "name": (0.25, 0.5, 0.75, 0.85, 0.93),
    "name_agreement": (0.25, 0.5, 0.75, 0.9, 0.999999),
    "spelling": (0.5, 0.75, 0.9, 0.999999),
    "street": (0.5, 0.85, 0.999999),
    "number": (0.5, 0.8, 0.999999),
    "address": (0.5, 0.8, 0.95, 0.999999),
    "pin": (5, 15, 30, 75, 150, 500, 1500),
}
BINS = {s: tuple(str(i) for i in range(len(edges) + 1)) for s, edges in EDGES.items()}
BINS.update(phone=("different", "shared", "unique"), website=("different", "domain", "page", "unique_page"))


@lru_cache(maxsize=65536)
def text_similarity(a, b):
    if not a or not b:
        return None
    if a == b:
        return 1.0
    a, b = sorted((a, b))
    return SequenceMatcher(None, a, b, autojunk=False).ratio()


@lru_cache(maxsize=65536)
def name_comparison(a, b, city):
    return compare_names(a, b, city)


def address_scores(a, b):
    x, y = a.addr, b.addr
    street = text_similarity(x.name, y.name) if x.name and y.name else None
    number = text_similarity(x.number, y.number) if x.number and y.number else None
    if number is not None and number < 1 and (x.unit or y.unit):
        if compare_streets(a.street, b.street).letter_as_unit:
            number = 1.0
    if street is not None:
        # Each populated qualifier can contradict an otherwise equal street. Missing qualifiers abstain.
        comparable = [
            (left, right)
            for left, right in ((x.street_type, y.street_type), (x.direction, y.direction), (x.unit, y.unit))
            if left and right
        ]
        if comparable:
            street *= 1 - sum(left != right for left, right in comparable) / (1 + len(comparable))
    full = (street + number) / 2 if street is not None and number is not None else None
    return street, number, full


def contact(a, b, attr, counts):
    x, y = getattr(a, attr), getattr(b, attr)
    if not x or not y:
        return None
    shared = x & y
    if shared:
        unique = any(counts[a.source, k] == counts[b.source, k] == 1 for k in shared)
        if attr == "phones":
            return "unique" if unique else "shared"
        return "unique_page" if unique else "page"
    if attr == "pages" and {u.split("/")[0] for u in x} & {u.split("/")[0] for u in y}:
        return "domain"
    return "different"


def measures(a, b, phones, pages):
    # Use the same city argument in either ordering.
    city = min(filter(None, (a.city, b.city)), default="")
    n1, n2 = sorted((a.name, b.name))
    name = name_comparison(n1, n2, city)
    street, number, address = address_scores(a, b)
    return dict(
        name=name.score,
        name_agreement=name.agreement,
        name_exact=name.exact,
        rarity_word=name.rarity_word or None,
        rarity_word_count=word_frequency(name.rarity_word) if name.rarity_word else None,
        spelling=text_similarity(a.name_key, b.name_key),
        street=street,
        number=number,
        address=address,
        pin=metres(a, b),
        phone=contact(a, b, "phones", phones),
        website=contact(a, b, "pages", pages),
    )


def bin_values(values):
    bins = {
        k: (str(bisect_right(EDGES[k], v)) if k in EDGES else v)
        for k, v in values.items() if k in BINS and v is not None
    }
    # For partial names, agreement already weights the shared words against the
    # unmatched ones. Apply the value-frequency adjustment to exact names only.
    if values.get("name_exact") and values.get("rarity_word_count") is not None:
        bins["name_rarity"] = -math.log1p(max(1, values["rarity_word_count"]))
    return bins


def signal_evidence(model, key, bins):
    if key == "name_rarity":
        center = model["exact_name_rarity_center"]
        return bins[key] - center if key in bins and center is not None else 0.0
    return model["log_ratios"][key].get(bins.get(key), 0.0)


def probability(model, bins):
    logit = model["intercept"]
    for key, weight in model["weights"].items():
        logit += weight * signal_evidence(model, key, bins)
    return 1 / (1 + math.exp(-max(-60, min(60, logit))))


def fit_model(examples, calibrate):
    import numpy as np
    from scipy.optimize import minimize, minimize_scalar

    counts = {k: {v: [0.0, 0.0] for v in levels} for k, levels in BINS.items()}
    raw = {k: {v: [0, 0] for v in levels} for k, levels in BINS.items()}
    rarity_total = rarity_weight = 0.0
    for bins, label, w in examples:
        if "name_rarity" in bins:
            rarity_total += w * bins["name_rarity"]
            rarity_weight += w
        for k, v in bins.items():
            if k not in BINS:
                continue
            counts[k][v][label] += w
            raw[k][v][label] += 1
    prior = sum(y * w for _, y, w in examples) / sum(w for _, _, w in examples)
    intercept = math.log(prior / (1 - prior))
    ratios = {}
    for k, rows in counts.items():
        totals = [sum(row[y] for row in rows.values()) for y in (0, 1)]
        ratios[k] = {}
        for v, (neg, pos) in rows.items():
            if min(totals) == 0 or neg + pos == 0:
                ratios[k][v] = 0.0
                continue
            # One pseudo-observation per bin per class prevents unbounded odds.
            ratios[k][v] = math.log(
                (pos + 1) / (totals[1] + len(rows)) / ((neg + 1) / (totals[0] + len(rows)))
            )

    evidence = dict(
        log_ratios=ratios,
        exact_name_rarity_center=rarity_total / rarity_weight if rarity_weight else None,
    )

    def arrays(rows):
        return (
            np.array([[signal_evidence(evidence, k, bins) for k in JOINT] for bins, _, _ in rows]),
            np.array([y for _, y, _ in rows]),
            np.array([w for _, _, w in rows]),
        )

    x, y, w = arrays(examples)

    def loss(beta):
        logits = intercept + x @ beta
        return np.sum(w * (np.logaddexp(0, logits) - y * logits)) + np.sum(beta**2)

    fit = minimize(loss, np.ones(len(JOINT)), method="L-BFGS-B", bounds=[(0, None)] * len(JOINT))
    if not fit.success:
        raise RuntimeError(fit.message)
    x, y, w = arrays(calibrate)
    weighted_evidence = x @ fit.x

    def cal_loss(slope):
        logits = intercept + slope * weighted_evidence
        return np.sum(w * (np.logaddexp(0, logits) - y * logits))

    scale = minimize_scalar(cal_loss, bounds=(0, 3), method="bounded")
    if not scale.success:
        raise RuntimeError("Calibration failed")
    return dict(
        prior=prior,
        intercept=intercept,
        weights=dict(zip(JOINT, fit.x * scale.x)),
        calibration_slope=scale.x,
        **evidence,
        observed_counts=raw,
        adjusted_counts=counts,
        edges=EDGES,
    )
