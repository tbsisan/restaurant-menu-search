"""Estimate branch identity for exact normalized names in the two catalogs being compared."""

from bisect import bisect_left
from collections import Counter, defaultdict
import csv
import hashlib

import numpy as np
from scipy.optimize import minimize
from scipy.special import expit, logit

from restaurant_name_matching import DESCRIPTORS, FILLERS, name_words

DISTANCES = ("0–5 m", ">5–100 m", ">100–500 m", ">500 m")
GROUPS = ("unique_word", "unique_name", "repeated_name")
EXTRA_SIGNALS = (
    "street_agrees",
    "number_agrees",
    "street_conflict",
    "number_conflict",
    "unique_phone",
    "shared_phone",
    "different_phone",
    "unique_page",
    "shared_page",
    "shared_domain",
    "different_website",
)


class CatalogNames:
    def __init__(self, records):
        self.names = Counter((r.source, r.name_key) for r in records)
        self.words = Counter((r.source, w) for r in records for w in set(name_words(r.name)))

    def compare(self, a, b):
        a, b = sorted((a, b), key=lambda r: r.source)
        counts = [self.names[a.source, a.name_key], self.names[b.source, b.name_key]]
        shared = set(name_words(a.name)).intersection(name_words(b.name))
        shared -= FILLERS | DESCRIPTORS | set(name_words(a.city)) | set(name_words(b.city))
        candidates = [
            (self.words[a.source, w], self.words[b.source, w], w)
            for w in shared
            if len(w) >= 3 and w.isalpha()
        ]
        best = min(candidates, key=lambda v: (max(v[:2]), sum(v[:2]), v[2]), default=None)
        group = None
        if a.name_key == b.name_key:
            group = "repeated_name"
            if counts == [1, 1]:
                group = "unique_word" if best and best[:2] == (1, 1) else "unique_name"
        return dict(
            sources=[a.source, b.source],
            full_name_counts=counts,
            group=group,
            shared_word=best[2] if best else None,
            word_counts=list(best[:2]) if best else None,
        )


def read_targeted(path):
    with path.open() as f:
        result = {}
        for row in csv.DictReader(f):
            key = tuple(sorted((row["left_id"], row["right_id"])))
            if (
                key in result
                or row["judgment"] not in {"same", "different", "unknown"}
                or row["review_group"] not in {"close_holdout", "distant_review"}
                or not row["basis"]
            ):
                raise ValueError(f"Invalid targeted review: {key}")
            result[key] = row
    return result


def distance_band(distance):
    return bisect_left((5, 100, 500), distance)


def other_evidence(v):
    # Positive and conflicting observations can have different strengths. Unknown fields abstain.
    street, number = v["street"], v["number"]
    return [
        street == 1,
        number == 1,
        street is not None and street < 0.8,
        number is not None and number < 1,
        v["phone"] == "unique",
        v["phone"] == "shared",
        v["phone"] == "different",
        v["website"] == "unique_page",
        v["website"] == "page",
        v["website"] == "domain",
        v["website"] == "different",
    ]


def fit_distance_bands(bands):
    """Pool adjacent distance bands with equal or reversed empirical rates, then smooth once per pool."""
    blocks = []
    for i, (same, different) in enumerate(bands):
        if same + different == 0:
            continue
        blocks.append(([i], same, different))
        while len(blocks) >= 2:
            left, a, b = blocks[-2]
            right, c, d = blocks[-1]
            if a * (c + d) > c * (a + b) and (a + 0.5) / (a + b + 1) >= (c + 0.5) / (c + d + 1):
                break
            blocks[-2:] = [(left + right, a + c, b + d)]
    rates = {}
    support = [[] for _ in bands]
    for indices, same, different in blocks:
        for i in indices:
            rates[i] = (same + 0.5) / (same + different + 1)
            support[i] = indices
    # An entirely unsupported band interpolates between observed neighbors.
    if not rates:
        return [0.5] * len(bands), support
    indices = sorted(rates)
    return np.interp(range(len(bands)), indices, [rates[i] for i in indices]).tolist(), support


def fit_cells(rows, training):
    """Use all names for the distance mix, and only training judgments for the rates."""
    population = Counter((r["source_pair"], r["group"], r["band"]) for r in rows)
    local = defaultdict(Counter)
    by_name = defaultdict(Counter)
    for r in training:
        s, g, i = r["source_pair"], r["group"], r["band"]
        local[s, g, i][r["label"]] += 1
        by_name[s, g, i, r["name_key"]][r["label"]] += 1
    tables = {}
    for s, g in sorted({(r["source_pair"], r["group"]) for r in rows}):
        counts, sources, population_counts = [], [], []
        for i in range(len(DISTANCES)):
            population_counts.append(population[s, g, i])
            if not population_counts[-1]:
                counts.append([0, 0])
                sources.append("no eligible pairs")
                continue
            n = local[s, g, i]
            provenance = "source pair"
            if not n:
                # Borrow only when this source pair has no decisions. A name observed
                # across several other catalog pairs contributes one vote in total.
                pooled = defaultdict(Counter)
                for (source, group, band, name), labels in by_name.items():
                    if source != s and group == g and band == i:
                        pooled[name].update(labels)
                n = Counter()
                for labels in pooled.values():
                    for label, count in labels.items():
                        n[label] += count / labels.total()
                provenance = "other source pairs, one vote per normalized name"
            if not n:
                # Even a group absent in all training catalogs can occur at prediction time.
                for gg in GROUPS:
                    n.update(local[s, gg, i])
                provenance = "other exact names at this distance" if n else "no labeled observations"
            counts.append([n[1], n[0]])
            sources.append(provenance)
        rates, support = fit_distance_bands(counts)
        tables[s, g] = dict(
            name_only=sum(n * p for n, p in zip(population_counts, rates)) / sum(population_counts),
            name_and_pin=rates,
            training_counts=counts,
            support_source=sources,
            pooled_bands=support,
            population_by_distance=population_counts,
        )
    return tables


def name_folds(rows):
    # Assign aliases linked to the same reference venue to the same fold, including
    # aliases from different catalog pairs. All occurrences of one name stay together.
    parents = {}

    def root(key):
        parents.setdefault(key, key)
        while parents[key] != key:
            parents[key] = parents[parents[key]]
            key = parents[key]
        return key

    owners = {}
    for r in rows:
        name = r["name_key"]
        for venue in r["venues"]:
            previous = owners.setdefault(venue, name)
            a, b = sorted([root(previous), root(name)])
            parents[b] = a
    groups = {r["name_key"]: root(r["name_key"]) for r in rows}
    reserved = {
        groups[r["name_key"]] for r in rows if r["review_group"] == "close_holdout" or r["reserved_example"]
    }
    folds = {
        name: int.from_bytes(hashlib.sha256(group.encode()).digest()[:4], "big") % 5
        for name, group in groups.items()
    }
    return folds, {name for name, group in groups.items() if group in reserved}


def fit_exact(rows):
    folds, reserved = name_folds(rows)
    fits = []
    for fold in (*range(5), None):
        training = [
            r
            for r in rows
            if folds[r["name_key"]] != fold and r["name_key"] not in reserved and r["label"] is not None
        ]
        cells = fit_cells(rows, training)
        # An offset keeps the measured name + distance odds when other fields are missing.
        # Fit only incremental address/contact effects among exact-name pairs.
        x = np.asarray([other_evidence(r["values"]) for r in training], dtype=float)
        y = np.asarray([r["label"] for r in training])
        offset = np.asarray(
            [logit(cells[r["source_pair"], r["group"]]["name_and_pin"][r["band"]]) for r in training]
        )

        def loss(beta):
            z = offset + x @ beta
            return np.sum(np.logaddexp(0, z) - y * z) + 0.5 * (beta @ beta), x.T @ (expit(z) - y) + beta

        conflicts = {"street_conflict", "number_conflict", "different_phone", "different_website"}
        bounds = [(None, 0) if signal in conflicts else (0, None) for signal in EXTRA_SIGNALS]
        fit = minimize(loss, np.zeros(len(EXTRA_SIGNALS)), jac=True, bounds=bounds, method="L-BFGS-B")
        if not fit.success:
            raise RuntimeError(fit.message)
        fits.append(
            dict(
                cells={s + "|" + g: data for (s, g), data in cells.items()}, additional_weights=fit.x.tolist()
            )
        )
    production = fits.pop()
    return dict(folds=folds, fits=fits, production=production, reserved_names=sorted(reserved))


def estimate(model, key, inventory, values, *, held_out=False):
    if inventory["group"] is None:
        return None
    fit = model["fits"][model["folds"][key]] if held_out else model["production"]
    cell = fit["cells"]["/".join(inventory["sources"]) + "|" + inventory["group"]]
    i = distance_band(values["pin"])
    pin = cell["name_and_pin"][i]
    correction = sum(x * b for x, b in zip(other_evidence(values), fit["additional_weights"], strict=True))
    return dict(
        name_only=cell["name_only"],
        name_and_pin=pin,
        probability=float(expit(logit(pin) + correction)),
        distance_band=DISTANCES[i],
        training_counts_in_band=cell["training_counts"][i],
        support_source=cell["support_source"][i],
        pooled_support=[
            dict(
                band=DISTANCES[j],
                same=cell["training_counts"][j][0],
                different=cell["training_counts"][j][1],
                source=cell["support_source"][j],
            )
            for j in cell["pooled_bands"][i]
        ],
        additional_log_odds=correction,
    )


def summarize(rows, predictions):
    strata = defaultdict(Counter)
    scores = defaultdict(list)
    for key, row in rows.items():
        s, g = row["source_pair"], row["group"]
        label = row["label"]
        verdict = {None: "unresolved", 1: "same", 0: "different"}[label]
        for band in ("all distances", DISTANCES[row["band"]]):
            strata[s, g, band][verdict] += 1
        if label is not None:
            for stage in ("name_only", "name_and_pin", "probability"):
                error = (predictions[key][stage] - label) ** 2
                scores["all decided", stage].append(error)
                if row["review_group"]:
                    scores[row["review_group"], stage].append(error)
    return dict(
        strata=[
            dict(
                source_pair=s,
                name_group=g,
                distance=band,
                same=n["same"],
                different=n["different"],
                unresolved=n["unresolved"],
            )
            for (s, g, band), n in sorted(strata.items())
        ],
        held_out=[
            dict(sample=k, estimate=stage, pairs=len(err), brier=sum(err) / len(err))
            for (k, stage), err in sorted(scores.items())
        ],
    )
