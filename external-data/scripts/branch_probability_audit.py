"""Population calibration and validation on stratified offline judgments, including unresolved pairs."""

from collections import Counter, defaultdict
import csv
import hashlib
import math

import numpy as np
from scipy.optimize import minimize
from scipy.special import expit

from branch_probability_model import BINS, JOINT, signal_evidence


def stratum(v):
    # The saved judgments and their sampling weights came from these text-agreement strata.
    if v["name_agreement"] < 0.50 and v["phone"] in ("unique", "shared"):
        return "01-weak-name-with-phone"
    if v["name_agreement"] < 0.50 and v["number"] == v["street"] == 1 and v["pin"] <= 100:
        return "02-weak-name-at-address"
    if v["name_agreement"] >= 0.85 and v["pin"] <= 75 and (v["street"] is None or v["number"] is None):
        return "03-strong-name-missing-address"
    if v["phone"] in ("unique", "shared"):
        return "04-other-shared-phone"
    if v["name_agreement"] >= 0.75:
        return "05-other-strong-name"
    if v["name_agreement"] >= 0.45:
        return "06-other-moderate-name"
    if v["pin"] <= 25:
        return "07-near-weak-name"
    return "08-background"


def selection_key(a, b):
    return hashlib.blake2b(("audit-v1" + a.key + b.key).encode(), digest_size=8).digest()


def read_review(path, records):
    index = {r.key: i for i, r in enumerate(records)}
    result = {}
    with path.open() as f:
        for r in csv.DictReader(f):
            pair = (index[r["left_id"]], index[r["right_id"]])
            if pair in result:
                raise ValueError("Repeated audit pair")
            result[pair] = r
    return result


def population_fit(x, y, w):
    # Inverse selection weights restore the mix of easy and hard candidates.
    # Normalize to the count actually reviewed before regularization.
    w = w * len(w) / w.sum()
    prior = ((y * w).sum() + 0.5) / (w.sum() + 1)
    base = math.log(prior / (1 - prior))

    def objective(beta):
        logits = base + x @ beta
        return (
            np.sum(w * (np.logaddexp(0, logits) - y * logits)) + 0.5 * (beta @ beta),
            x.T @ (w * (expit(logits) - y)) + beta,
        )

    fit = minimize(
        objective, np.zeros(x.shape[1]), jac=True, method="L-BFGS-B", bounds=[(0, None)] * x.shape[1]
    )
    if not fit.success:
        raise RuntimeError(fit.message)
    return base, fit.x


def marginal_table(rows):
    table = defaultdict(lambda: defaultdict(Counter))
    for r in rows:
        for k, v in r["bins"].items():
            if k not in BINS:
                continue
            d = table[k][v]
            label = r["judgment"]
            d[label] += 1
            d["weighted_" + label] += r["weight"]
    for feature in table.values():
        for d in feature.values():
            yes, no, uk = (d["weighted_" + k] for k in ("same", "different", "unknown"))
            d["fraction_of_decided"] = yes / (yes + no) if yes + no else None
            d["unknown_sensitivity"] = [yes / (yes + no + uk), (yes + uk) / (yes + no + uk)]
    return table


def calibrate_population(reference_model, rows):
    from branch_probability_model import probability

    known = [r for r in rows if r["judgment"] != "unknown"]
    x = np.array([[signal_evidence(reference_model, k, r["bins"]) for k in JOINT] for r in known])
    y = np.array([r["judgment"] == "same" for r in known], dtype=int)
    w = np.array([r["weight"] for r in known])
    base, beta = population_fit(x, y, w)
    model = {
        **reference_model,
        "prior": float(expit(base)),
        "intercept": base,
        "weights": dict(zip(JOINT, beta)),
    }
    model["reference_fit"] = {k: reference_model[k] for k in ("prior", "weights", "calibration_slope")}
    del model["calibration_slope"]
    model["calibration"] = (
        "Inverse-selection-weighted independent offline review. Missing fields contribute zero log evidence."
    )
    # Leave the pair and any other reviewed pair involving either of its venues out.
    predictions, without_spelling = [], []
    for i, r in enumerate(known):
        keep = np.array([not bool(s["venues"] & r["venues"]) for s in known])
        for cols, results in [
            (np.ones(len(JOINT), dtype=bool), predictions),
            (np.array([k != "spelling" for k in JOINT]), without_spelling),
        ]:
            b, co = population_fit(x[keep][:, cols], y[keep], w[keep])
            results.append((float(expit(b + x[i, cols] @ co)), int(y[i]), float(w[i])))

    def brier(predictions):
        return sum(w * (p - label) ** 2 for p, label, w in predictions) / sum(w for _, _, w in predictions)

    if brier(without_spelling) <= brier(predictions):
        cols = np.array([k != "spelling" for k in JOINT])
        base, beta = population_fit(x[:, cols], y, w)
        model.update(prior=float(expit(base)), intercept=base, weights=dict(zip(np.array(JOINT)[cols], beta)))
        model["spelling_selected"] = False
    else:
        model["spelling_selected"] = True
    for r in rows:
        r["reference_score"] = probability(reference_model, r["bins"])
        r["population_score"] = probability(model, r["bins"])
    return model, predictions, without_spelling


def uncertainty(model, rows, example_bins):
    """Stratified pair bootstrap. This measures review-sample sensitivity only."""
    by_stratum = defaultdict(list)
    for i, r in enumerate(rows):
        by_stratum[r["stratum"]].append(i)

    def evidence_vector(bins):
        return [signal_evidence(model, k, bins) for k in model["weights"]]

    x = np.array([evidence_vector(r["bins"]) for r in rows])
    z = np.array([evidence_vector(b) for b in example_bins])
    y = np.array([dict(same=1, different=0, unknown=-1)[r["judgment"]] for r in rows])
    w = np.array([r["weight"] for r in rows])
    rng = np.random.default_rng(20261205)
    scores = []
    for _ in range(200):
        draw = np.concatenate([rng.choice(ids, len(ids), replace=True) for ids in by_stratum.values()])
        draw = draw[y[draw] >= 0]
        b, co = population_fit(x[draw], y[draw], w[draw])
        scores.append(expit(b + z @ co))
    return np.quantile(scores, [0.10, 0.90], axis=0).T.tolist()
