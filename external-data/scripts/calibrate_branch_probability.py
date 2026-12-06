"""Fit and evaluate an offline same-branch model from the four local catalogs."""

import argparse
from bisect import insort
from collections import Counter, defaultdict
import csv
import gzip
import hashlib
import json
import math
from pathlib import Path
import tempfile

from branch_probability_data import (
    CHAINS,
    OUTPUT,
    SOURCE_FILES,
    candidate_pairs,
    contact_counts,
    jsonlines,
    load_catalogs,
    metres,
)
from branch_probability_model import BINS, bin_values, fit_model, measures, probability, signal_evidence
from branch_probability_audit import (
    calibrate_population,
    marginal_table,
    read_review,
    selection_key,
    stratum,
    uncertainty,
)
from compare_overture_osm import OUT as RULE_SCREEN
from menu_capture_storage import atomic_json, atomic_write
from restaurant_name_matching import FREQUENCIES
import branch_exact_names as exact

EXACT_REVIEW = Path(__file__).resolve().parents[1] / "branch-matching/exact-name-pair-review.csv"

# Cases the user already examined. Keep all of these venues out of model development.
# A blank judgment means the user did not confirm the pairing; it is for inspection only.
REVIEW = [
    ("overture:13243719-118c-4fd9-b8d8-b15126678bd3", "osm:way/442983057", 1),  # Family Treats
    ("overture:cb4a5cb1-f653-420c-ae5c-a1e50f282ed8", "osm:node/2751418392", None),  # Gracie See Pastaria
    ("overture:d5478446-f4bf-4676-bafd-b68a3e0b9afc", "osm:way/800738162", None),  # Rawan’s Pizza
    ("overture:4c7ed43c-01d0-400a-91e6-9edc078dd7d0", "osm:node/4801752022", None),  # China Star Palace
    ("overture:b7210504-690c-42dc-acb7-131e8f8449a4", "osm:node/2364578210", None),  # Grille 39
    ("overture:91a9fb8a-3a29-4fef-b4d3-8c752f7a4edf", "osm:way/732354098", None),  # Zukin's Rib Shack
    ("overture:11ff42b6-09d7-43b0-9e44-3ece45986e68", "osm:way/636162990", None),  # Agave Grill & Bar
    ("overture:0b6b1181-008b-4452-bac0-b44effa5fa42", "osm:way/1128102173", None),  # Mr. Pizza
    ("overture:443e0a24-3e5d-4bc9-b52f-60cccc33a212", "osm:node/11423153479", None),  # Sin Limite Taqueria
    (
        "overture:460b49fa-2869-4f73-8489-7cb9f13c7cf1",
        "osm:node/7012964543",
        None,
    ),  # Fiorelli's Restaurant Collection
    ("overture:cdd2aff5-1a62-4bfb-b21c-0a60fecdb13e", "osm:way/437061943", 1),  # Motz's Burgers
    ("overture:7bf80127-4653-43e6-b7b1-36b578035384", "osm:way/146687811", 1),  # Magdaleno Ristorante
    ("overture:295b3d3f-c35e-4e2f-89f1-86854ae14c52", "osm:way/675240461", 1),  # Billy’s Fish & Chicken
    ("overture:fb477ef5-a64b-417b-ac44-770897320154", "osm:node/7580537625", 1),  # Taza Fresh Grill
    (
        "overture:c250e39b-4bd8-4d11-af2e-b3b501b9e72f",
        "osm:way/764186829",
        1,
    ),  # Fat Daddy's Hot Chicken and Waffles
    ("overture:681fb4d2-62ea-41a2-ac80-4fdb9973ef2b", "osm:node/10313877456", 1),  # Little Caesars Pizza
    ("overture:684c6fc0-7d99-45e4-90a4-8781c92eeda1", "osm:way/683440447", None),  # Luna Bar & Bistro
    ("overture:949a5d40-b45a-478c-b5dd-b97becea4490", "osm:way/315559944", 0),  # Pizza Hut Express
    ("overture:5e9319ce-d86c-491e-b3e9-ff399c853c80", "osm:node/7581353095", 0),  # Ramsey's Coney Island
]


class Groups:
    def __init__(self, n):
        self.parents = list(range(n))

    def root(self, i):
        while i != self.parents[i]:
            self.parents[i] = self.parents[self.parents[i]]
            i = self.parents[i]
        return i

    def join(self, i, j):
        a, b = sorted((self.root(i), self.root(j)))
        self.parents[b] = a


def anchor(v):
    """Conservative links to a witness. Never assign a training label from the pair's own anchor."""
    if v["pin"] > 250 or v["name_agreement"] < 0.55:
        return False
    if v["number"] is not None and v["number"] < 1:
        return False
    if v["street"] is not None and v["street"] < 0.8:
        return False
    exact_address = v["street"] == v["number"] == 1
    contact = v["phone"] == "unique" or v["website"] == "unique_page"
    return (contact and (exact_address or v["name_agreement"] >= 0.80)) or (
        v["name_agreement"] >= 0.93 and exact_address and v["pin"] <= 100 and v["phone"] != "different"
    )


def distinct(a, b, counts, pages):
    """Two witness IDs must also identify distinct places; duplicate IDs alone prove nothing."""
    v = measures(a, b, counts, pages)
    different_street = (
        v["number"] is not None and v["street"] is not None and (v["number"] < 1 or v["street"] < 0.8)
    )
    if v["phone"] in ("unique", "shared") or v["website"] == "unique_page":
        return False
    return (v["name_agreement"] < 0.5 and (v["phone"] == "different" or different_street)) or (
        different_street and v["pin"] > 250 and v["phone"] == "different"
    )


def witness_label(i, j, records, links, roots, bad, phones, pages, distinct_cache):
    if roots[i] in bad or roots[j] in bad:
        return None
    witnesses = []
    for source in ("google", "foursquare", "osm", "overture"):
        if source in (records[i].source, records[j].source):
            continue
        a, b = links.get((i, source)), links.get((j, source))
        if a is None or b is None:
            continue
        if a == b:
            witnesses.append((1, source, a, b))
        elif roots[a] != roots[b]:
            key = tuple(sorted((a, b)))
            if key not in distinct_cache:
                distinct_cache[key] = distinct(records[a], records[b], phones, pages)
            if distinct_cache[key]:
                witnesses.append((0, source, a, b))
    if not witnesses or len({row[0] for row in witnesses}) != 1:
        return None
    return witnesses[0]  # prefer Google when available


def data_split(key):
    value = int.from_bytes(hashlib.sha256(("branch-v1:" + key).encode()).digest()[:8], "big") / 2**64
    return "train" if value < 0.60 else "calibration" if value < 0.80 else "test"


def diagnostics(rows):
    if not rows:
        return {}
    total = sum(w for _, _, w in rows)

    def summary(items):
        size = sum(w for _, _, w in items)
        return dict(
            pairs=len(items),
            same=sum(y for _, y, _ in items),
            different=sum(1 - y for _, y, _ in items),
            mean_prediction=sum(p * w for p, _, w in items) / size,
            observed_fraction=sum(y * w for _, y, w in items) / size,
        )

    reliability = defaultdict(list)
    for p, y, w in rows:
        label = next(
            label
            for cutoff, label in (
                (0.1, "under 10%"),
                (0.5, "10–50%"),
                (0.9, "50–90%"),
                (0.99, "90–99%"),
                (2, "99%+"),
            )
            if p < cutoff
        )
        reliability[label].append((p, y, w))
    return dict(
        **summary(rows),
        brier=sum(w * (p - y) ** 2 for p, y, w in rows) / total,
        reliability={k: summary(v) for k, v in reliability.items()},
    )


def candidates_with_review(records):
    index = {r.key: i for i, r in enumerate(records)}
    return {
        (index[osm], index[overture]): label
        for overture, osm, label in REVIEW
        if osm in index and overture in index
    }


def score_saved_pair(args):
    """Apply the saved fit to two IDs from the same source snapshots."""
    paths = {**SOURCE_FILES, "foursquare": args.foursquare}
    validation = json.loads((args.out / "validation.json").read_text())
    if validation.get("name_frequency_sha256") != hashlib.sha256(FREQUENCIES.read_bytes()).hexdigest():
        raise ValueError("Name scorer or frequency table differs from the saved fit. Refit the model.")
    for source, path in paths.items():
        if hashlib.sha256(path.read_bytes()).hexdigest() != validation["source_sha256"][source]:
            raise ValueError(f"{source} snapshot differs from the fitted population")
    for name in ("model.json", "excluded-chains.csv"):
        if hashlib.sha256((args.out / name).read_bytes()).hexdigest() != validation["artifact_sha256"][name]:
            raise ValueError(f"{name} does not match the validated fit")
    records = load_catalogs(paths, args.chains)
    index = {r.key: i for i, r in enumerate(records)}
    i, j = sorted(index[k] for k in args.score)
    a, b = records[i], records[j]
    with (args.out / "excluded-chains.csv").open() as f:
        chains = {r["source_id"] for r in csv.DictReader(f)}
    if a.key in chains or b.key in chains:
        return dict(probability=None, reason="chain outside fitted population")
    if a.upstream_fsq or b.upstream_fsq:
        return dict(probability=None, reason="Foursquare-derived Overture data outside fitted population")
    if a.source == b.source or (i, j) not in candidate_pairs(records):
        return dict(probability=None, reason="outside cross-catalog candidate population")
    model = json.loads((args.out / "model.json").read_text())
    if "exact_names" not in model:
        raise ValueError("This fit predates the catalog-specific name counts. Refit before scoring.")
    values = measures(a, b, contact_counts(records, "phones"), contact_counts(records, "pages"))
    bins = bin_values(values)
    inventory = exact.CatalogNames(records).compare(a, b)
    empirical = exact.estimate(model["exact_names"], a.name_key, inventory, values)
    if empirical:
        name, pin = empirical["name_only"], empirical["name_and_pin"]
        name_log_odds = math.log(name / (1 - name))
        contributions = dict(
            name=name_log_odds,
            pin=math.log(pin / (1 - pin)) - name_log_odds,
            address_and_contacts=empirical["additional_log_odds"],
        )
    else:
        contributions = {k: w * signal_evidence(model, k, bins) for k, w in model["weights"].items()}
    return dict(
        left=a.name,
        right=b.name,
        probability=empirical["probability"] if empirical else probability(model, bins),
        method="exact name cohort" if empirical else "joint model",
        catalog_name_evidence=inventory,
        exact_name_estimates=empirical,
        measurements=values,
        log_odds_contributions=contributions,
    )


def run(args):
    paths = {**SOURCE_FILES, "foursquare": args.foursquare}
    records = load_catalogs(paths, args.chains)
    phones = contact_counts(records, "phones")
    pages = contact_counts(records, "pages")
    pairs = list(candidate_pairs(records))
    names = exact.CatalogNames(records)
    targeted = exact.read_targeted(EXACT_REVIEW)
    exact_rows = {}
    review = candidates_with_review(records)
    print(
        f"{len(records):,} listings, {len(pairs):,} candidate pairs. Linking independent witnesses.",
        flush=True,
    )
    edges = defaultdict(list)
    for i, j in pairs:
        a, b = records[i], records[j]
        if a.upstream_fsq or b.upstream_fsq:
            continue
        if anchor(measures(a, b, phones, pages)):
            edges[i, b.source].append(j)
            edges[j, a.source].append(i)
    groups = Groups(len(records))
    links = {}
    for (i, source), matches in edges.items():
        if len(matches) == 1 and edges[matches[0], records[i].source] == [i]:
            links[i, source] = matches[0]
            groups.join(i, matches[0])
    roots = [groups.root(i) for i in range(len(records))]
    members = defaultdict(list)
    for i, g in enumerate(roots):
        members[g].append(i)
    bad = {g for g, ids in members.items() if len({records[i].source for i in ids}) < len(ids)}
    chain_roots = {roots[i] for i, r in enumerate(records) if r.chain}
    reserved = {roots[i] for pair in review for i in pair}
    audit = {} if args.draw_review else read_review(args.audit, records)
    audit_roots = {roots[i] for pair in audit for i in pair}
    sample_counts = Counter()
    selections = defaultdict(list)
    audit_rows = []
    splits = {g: data_split(records[g].key) for g in members}
    args.out.mkdir(parents=True, exist_ok=True)
    withheld = reserved | audit_roots
    examples = defaultdict(list)
    reference_counts = defaultdict(lambda: defaultdict(Counter))
    distinct_cache = {}
    methods = Counter()
    all_labels = Counter()
    coverage = Counter()
    cohorts = Counter()
    with gzip.open(args.out / "reference-pairs.csv.gz", "wt", newline="") as out:
        writer = csv.writer(out)
        writer.writerow(
            ("left", "right", "label", "witness_source", "left_witness", "right_witness", "split")
        )
        for i, j in pairs:
            a, b = records[i], records[j]
            if roots[i] in chain_roots or roots[j] in chain_roots:
                coverage["chain_excluded"] += 1
                continue
            if a.upstream_fsq or b.upstream_fsq:
                coverage["foursquare_derived_overture_excluded"] += 1
                continue
            coverage["nonchain_candidate_pairs"] += 1
            if not (reserved & {roots[i], roots[j]}):
                values = measures(a, b, phones, pages)
                s = stratum(values)
                sample_counts[s] += 1
                sample = selections[s]
                rank = selection_key(a, b)
                if len(sample) < 24 or rank < sample[-1][0]:
                    insort(sample, (rank, (i, j)))
                    del sample[24:]
                if (i, j) in audit:
                    if s != audit[i, j]["stratum"]:
                        raise ValueError(f"Review stratum changed for {a.key}, {b.key}")
                    audit_rows.append(
                        {
                            **audit[i, j],
                            "bins": bin_values(values),
                            "venues": {roots[i], roots[j]},
                            "left_street": a.street,
                            "right_street": b.street,
                            "values": values,
                        }
                    )
            if args.draw_review:
                continue
            witness = witness_label(i, j, records, links, roots, bad, phones, pages, distinct_cache)
            if a.name_key == b.name_key:
                inventory = names.compare(a, b)
                v = measures(a, b, phones, pages)
                key = (a.key, b.key)
                manual = targeted.get(key, {})
                judgments = {
                    r["judgment"]
                    for r in (manual, audit.get((i, j), {}))
                    if r.get("judgment") in ("same", "different")
                }
                if witness:
                    judgments.add("same" if witness[0] else "different")
                if len(judgments) > 1:
                    raise ValueError(f"Conflicting exact-name judgments for {key}")
                label = int("same" in judgments) if judgments else None
                exact_rows[key] = dict(
                    name_key=a.name_key,
                    name=a.name,
                    group=inventory["group"],
                    inventory=inventory,
                    source_pair="/".join(inventory["sources"]),
                    band=exact.distance_band(v["pin"]),
                    values=v,
                    venues=(roots[i], roots[j]),
                    reserved_example=bool(reserved & {roots[i], roots[j]}),
                    label=label,
                    witness=witness[1] if witness else None,
                    review_group=manual.get("review_group"),
                    offline_judgment=audit.get((i, j), {}).get("judgment"),
                )
            if not witness:
                continue
            y, source, wa, wb = witness
            same_group = roots[i] == roots[j]
            assert same_group == bool(y)
            fold = splits[roots[i]] if splits[roots[i]] == splits[roots[j]] else "cross_split"
            if withheld & {roots[i], roots[j]}:
                fold = "review_reserved"
            writer.writerow((a.key, b.key, y, source, records[wa].key, records[wb].key, fold))
            all_labels[y] += 1
            methods[source] += 1
            bins = bin_values(measures(a, b, phones, pages))
            for signal, level in bins.items():
                if signal in BINS:
                    reference_counts[signal][level]["same" if y else "different"] += 1
            if fold not in ("train", "calibration", "test"):
                continue
            # Same-venue pairs enter a partition together (p); different venues enter independently (p²).
            # Restore the reference pool's class odds rather than calibrating to this split artifact.
            fraction = 0.60 if fold == "train" else 0.20
            weight = 1.0 if same_group else 1 / fraction
            examples[fold].append((bins, y, weight, a.source + " / " + b.source, source, (a.key, b.key)))
            cohorts[fold, y] += 1
    if args.draw_review:
        with args.draw_review.open("x") as f:
            writer = csv.writer(f)
            writer.writerow(
                (
                    "sample_id",
                    "stratum",
                    "left_id",
                    "right_id",
                    "left_name",
                    "right_name",
                    "judgment",
                    "review_basis",
                )
            )
            for s, selected in sorted(selections.items()):
                for n, (_, (i, j)) in enumerate(selected, 1):
                    a, b = records[i], records[j]
                    writer.writerow((s[:2] + "-" + str(n), s, a.key, b.key, a.name, b.name, "unknown", ""))
        return
    print("Reference pairs:", dict(all_labels), "splits:", dict(cohorts), flush=True)
    for fold in ("train", "calibration", "test"):
        if not {e[1] for e in examples[fold]} == {0, 1}:
            raise RuntimeError(f"Insufficient positives/negatives in {fold}")
    if {pair for picks in selections.values() for _, pair in picks} != audit.keys():
        raise ValueError(
            "Inputs changed the stratified review sample. Refresh the review before fitting population probabilities."
        )
    for r in audit_rows:
        r["weight"] = sample_counts[r["stratum"]] / len(selections[r["stratum"]])
    reference_model = fit_model([r[:3] for r in examples["train"]], [r[:3] for r in examples["calibration"]])
    model, with_spell, no_spell = calibrate_population(reference_model, audit_rows)
    if not targeted.keys() <= exact_rows.keys():
        raise ValueError(
            f"Reviewed pairs missing from exact-name population: {targeted.keys() - exact_rows.keys()}"
        )
    model["exact_names"] = exact.fit_exact(list(exact_rows.values()))
    cohort = {}
    cross_fitted = {}
    with (args.out / "exact-name-predictions.csv").open("w") as stream:
        writer = csv.writer(stream)
        writer.writerow(
            (
                "left",
                "right",
                "name",
                "source_pair",
                "name_group",
                "full_name_counts",
                "shared_word",
                "word_counts",
                "distance_m",
                "distance_band",
                "verdict",
                "witness",
                "targeted_review",
                "offline_review",
                "name_only",
                "name_and_pin",
                "all_evidence",
                "support_source",
                "fold",
            )
        )
        for key, row in exact_rows.items():
            inv = row["inventory"]
            cohort[key] = exact.estimate(model["exact_names"], row["name_key"], inv, row["values"])
            p = exact.estimate(model["exact_names"], row["name_key"], inv, row["values"], held_out=True)
            cross_fitted[key] = p
            writer.writerow(
                (
                    *key,
                    row["name"],
                    row["source_pair"],
                    row["group"],
                    inv["full_name_counts"],
                    inv["shared_word"],
                    inv["word_counts"],
                    row["values"]["pin"],
                    p["distance_band"],
                    row["label"],
                    row["witness"],
                    row["review_group"],
                    row["offline_judgment"],
                    p["name_only"],
                    p["name_and_pin"],
                    p["probability"],
                    p["support_source"],
                    model["exact_names"]["folds"][row["name_key"]],
                )
            )
    pop_eval = with_spell if model["spelling_selected"] else no_spell
    old_eval = pop_eval
    pop_eval = [
        (cross_fitted.get((r["left_id"], r["right_id"]), {}).get("probability", p), y, w)
        for r, (p, y, w) in zip((r for r in audit_rows if r["judgment"] != "unknown"), old_eval, strict=True)
    ]
    tested = iter(pop_eval)
    with (args.out / "offline-review-predictions.csv").open("w") as f:
        writer = csv.writer(f)
        writer.writerow(
            (
                "sample_id",
                "left",
                "right",
                "left_name",
                "right_name",
                "left_street",
                "right_street",
                "judgment",
                "basis",
                "held_out_probability",
                "fit_probability",
                "sampling_weight",
                "measurements",
            )
        )
        for row in audit_rows:
            held_out = next(tested)[0] if row["judgment"] != "unknown" else None
            writer.writerow(
                (
                    row["sample_id"],
                    row["left_id"],
                    row["right_id"],
                    row["left_name"],
                    row["right_name"],
                    row["left_street"],
                    row["right_street"],
                    row["judgment"],
                    row["review_basis"],
                    held_out,
                    cohort.get((row["left_id"], row["right_id"]), {}).get(
                        "probability", row["population_score"]
                    ),
                    row["weight"],
                    json.dumps(row["values"], sort_keys=True),
                )
            )
    atomic_json(args.out / "model.json", model)
    evaluated = defaultdict(list)
    for bins, y, w, source_pair, source, key in examples["test"]:
        p = cross_fitted.get(key, {}).get("probability", probability(model, bins))
        for k in ("all", source_pair, "witness: " + source):
            evaluated[k].append((p, y, w))
    diagnostics_by_group = {k: diagnostics(v) for k, v in evaluated.items()}
    holdout = []
    google_rows = {r["listing_id"]: r for r in jsonlines(paths["google"])}
    google_places = [r for r in records if r.source == "google"]
    for (i, j), label in review.items():
        a, b = records[i], records[j]
        v = measures(a, b, phones, pages)
        chain = roots[i] in chain_roots or roots[j] in chain_roots
        neighbors = sorted((min(metres(a, g), metres(b, g)), g.key) for g in google_places)
        local = []
        for dist, key in neighbors[:6]:
            if dist > 75:
                break
            row = google_rows[key.split(":", 1)[1]]
            local.append(
                dict(
                    name=row["name"], id=key, distance_m=round(dist, 1), categories=row.get("categories", [])
                )
            )
        eligible = not chain and not b.upstream_fsq
        holdout.append(
            dict(
                overture=b.name,
                osm=a.name,
                overture_id=b.key,
                osm_id=a.key,
                known_same=label,
                chain=chain,
                probability=cohort.get((a.key, b.key), {}).get(
                    "probability", probability(model, bin_values(v))
                )
                if eligible
                else None,
                exact_name_estimates=cohort.get((a.key, b.key)),
                catalog_name_evidence=names.compare(a, b),
                evidence=v,
                nearby_google=local,
            )
        )
    active = [r for r in holdout if r["probability"] is not None and not r["exact_name_estimates"]]
    for r, interval in zip(
        active, uncertainty(model, audit_rows, [bin_values(r["evidence"]) for r in active])
    ):
        r["review_sample_interval_80"] = interval
    # Score the same saved queue as the rule matcher. Keep every candidate in the queue.
    queue = {r["source_id"] for r in jsonlines(RULE_SCREEN / "candidates.jsonl")}
    top = {}
    queue_counts = Counter()
    for i, j in pairs:
        a, b = records[i], records[j]
        if a.source != "osm" or b.source != "overture" or b.key.split(":", 1)[1] not in queue:
            continue
        if roots[i] in chain_roots or roots[j] in chain_roots:
            continue
        if b.upstream_fsq:
            continue
        queue_counts[b.key] += 1
        v = measures(a, b, phones, pages)
        empirical = cohort.get((a.key, b.key))
        score = empirical["probability"] if empirical else probability(model, bin_values(v))
        if b.key not in top or score > top[b.key]["probability"]:
            top[b.key] = dict(
                overture_id=b.key,
                osm_id=a.key,
                overture=b.name,
                osm=a.name,
                probability=score,
                exact_name_estimates=empirical,
                catalog_name_evidence=names.compare(a, b),
                evidence=v,
                copied_foursquare_source=b.upstream_fsq,
            )
    for i, b in enumerate(records):
        if b.source != "overture" or b.key.split(":", 1)[1] not in queue:
            continue
        if b.key in top:
            top[b.key]["candidate_count"] = queue_counts[b.key]
        else:
            why = (
                "chain_excluded"
                if roots[i] in chain_roots
                else ("copied_foursquare_source" if b.upstream_fsq else "no_eligible_candidate")
            )
            top[b.key] = dict(overture_id=b.key, overture=b.name, probability=None, status=why)
    with (args.out / "queue-scores.jsonl").open("w") as f:
        for row in sorted(top.values(), key=lambda r: -(r["probability"] or 0)):
            print(json.dumps(row, ensure_ascii=False), file=f)
    assert len(top) == len(queue)
    source_counts = Counter(r.source for r in records)
    excluded = Counter(r.source for i, r in enumerate(records) if roots[i] in chain_roots)
    report = dict(
        source_counts=source_counts,
        chain_list_files=[p.name for p in sorted(args.chains.glob("*.csv"))],
        excluded_chain_records=excluded,
        candidate_pairs=len(pairs),
        eligibility=coverage,
        reference_same=all_labels[1],
        reference_different=all_labels[0],
        witnesses=methods,
        partitions={f: dict(same=cohorts[f, 1], different=cohorts[f, 0]) for f in examples},
        held_out=diagnostics_by_group,
        review_cases=holdout,
        current_queue=len(queue),
        scored_queue=len(queue_counts),
        exact_name_cohorts=exact.summarize(exact_rows, cross_fitted),
        population_review=dict(
            stratum_sizes=sample_counts,
            judgments=Counter(r["judgment"] for r in audit_rows),
            held_out=diagnostics(pop_eval),
            joint_model_held_out=diagnostics(old_eval),
            with_spelling=diagnostics(with_spell),
            without_spelling=diagnostics(no_spell),
            marginals=marginal_table(audit_rows),
            reference_marginal_counts=reference_counts,
            reference_only=diagnostics(
                [
                    (r["reference_score"], int(r["judgment"] == "same"), r["weight"])
                    for r in audit_rows
                    if r["judgment"] != "unknown"
                ]
            ),
        ),
        review_sha256=hashlib.sha256(args.audit.read_bytes()).hexdigest(),
        exact_review_sha256=hashlib.sha256(EXACT_REVIEW.read_bytes()).hexdigest(),
        name_frequency_sha256=hashlib.sha256(FREQUENCIES.read_bytes()).hexdigest(),
        source_sha256={k: hashlib.sha256(p.read_bytes()).hexdigest() for k, p in paths.items()},
        chain_sha256={p.name: hashlib.sha256(p.read_bytes()).hexdigest() for p in args.chains.glob("*.csv")},
    )
    with (args.out / "excluded-chains.csv").open("w") as f:
        writer = csv.writer(f)
        writer.writerow(("source_id", "name", "reason"))
        for i, r in enumerate(records):
            if roots[i] in chain_roots:
                writer.writerow((r.key, r.name, r.chain or "linked to excluded brand"))
    from branch_probability_report import write_report

    write_report(args.out, report, model)
    report["artifact_sha256"] = {
        p.name: hashlib.sha256(p.read_bytes()).hexdigest()
        for p in args.out.iterdir()
        if p.is_file() and p.name != "validation.json"
    }
    atomic_json(args.out / "validation.json", report)
    print("Validation:", json.dumps(diagnostics_by_group["all"]), flush=True)
    print(
        "Review:",
        [
            (r["overture"], round(r["probability"], 3) if r["probability"] is not None else "chain")
            for r in holdout
        ],
    )


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--out", type=Path, default=OUTPUT)
    parser.add_argument("--chains", type=Path, default=CHAINS)
    parser.add_argument("--foursquare", type=Path, default=SOURCE_FILES["foursquare"])
    parser.add_argument(
        "--audit",
        type=Path,
        default=RULE_SCREEN.parents[1] / "external-data/branch-matching/offline-pair-review.csv",
    )
    parser.add_argument(
        "--draw-review", type=Path, help="Create a new blank, deterministic review CSV for changed inputs."
    )
    parser.add_argument(
        "--score",
        nargs=2,
        metavar=("LEFT_ID", "RIGHT_ID"),
        help="Score two source-prefixed IDs with the saved model.",
    )
    args = parser.parse_args()
    if args.score:
        print(json.dumps(score_saved_pair(args), indent=2))
        parser.exit()
    out = args.out
    out.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=out.parent) as stage:
        args.out = Path(stage)
        run(args)
        if not args.draw_review:
            for path in sorted(args.out.iterdir(), key=lambda p: p.name == "validation.json"):
                atomic_write(out / path.name, path.read_bytes())
