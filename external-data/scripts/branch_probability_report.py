"""Readable evidence tables for a completed offline linkage experiment."""

import csv

from branch_probability_model import BINS, EDGES


def band(signal, level):
    if signal not in EDGES:
        return level.replace("_", " ")
    i = int(level)
    edges = EDGES[signal]
    if i == len(edges):
        return f"{edges[-1]:g} or more"
    return f"under {edges[0]:g}" if i == 0 else f"{edges[i - 1]:g} to <{edges[i]:g}"


def pct(x):
    return "—" if x is None else f"{x:.1%}"


def write_report(out, report, model):
    audit = report["population_review"]
    stats = audit["held_out"]
    with (out / "signal-probabilities.csv").open("w") as f:
        w = csv.writer(f)
        w.writerow(
            (
                "signal",
                "range",
                "reference_same",
                "reference_different",
                "review_same",
                "review_different",
                "review_unknown",
                "weighted_fraction_same_among_decided",
                "all_unknown_different",
                "all_unknown_same",
            )
        )
        for signal, levels in BINS.items():
            for level in levels:
                ref = audit["reference_marginal_counts"].get(signal, {}).get(level, {})
                row = audit["marginals"].get(signal, {}).get(level, {})
                bounds = row.get("unknown_sensitivity", ["", ""])
                w.writerow(
                    (
                        signal,
                        band(signal, level),
                        ref.get("same", 0),
                        ref.get("different", 0),
                        row.get("same", 0),
                        row.get("different", 0),
                        row.get("unknown", 0),
                        row.get("fraction_of_decided", ""),
                        *bounds,
                    )
                )
    lines = [
        "# Downriver same-branch probability experiment",
        "",
        "A match means two listings describe the same public-facing operation at the same branch. "
        "Distinct tenants, departments and successor restaurants may share a street address or contact.",
        "",
        "## Evidence and sampling",
        "",
        f"The four saved catalogs supplied {sum(report['source_counts'].values()):,} named listings. "
        f"The independent reference set contains {report['reference_same']:,} same-branch and "
        f"{report['reference_different']:,} different-branch pairs. A third catalog supplied the reference for each comparison. "
        f"Google Maps was preferred when available and supplied {report['witnesses'].get('google', 0):,} such pairs.",
        "",
        "The offline reviewer sampled 24 pairs from each of eight evidence groups and inspected their saved fields, "
        "nearby Google listings, and Foursquare closure dates where available. The sampling probabilities are recorded in "
        "validation.json. Population estimates weight each group back to its size. Undecided judgments are excluded from fitting. "
        "The last two columns of signal-probabilities.csv show the effect of resolving every unknown in either direction.",
        "",
        f"The review recorded {audit['judgments']['same']} same, {audit['judgments']['different']} different, "
        f"and {audit['judgments']['unknown']} unresolved pairs. All linked venues involved in this sample and the earlier "
        "examples were reserved from reference training. The population check refits the calibration for each tested pair, "
        "holding out all reviews involving either linked venue.",
        "",
        "Exact normalized names use empirical probabilities for the two catalogs being compared. "
        "Other names use the joint model. Text agreement still defines the witness rules and review strata. The spelling experiment also compares "
        "normalized character sequences. The street score compares street names and supplied qualifiers. "
        "The number score compares the written house numbers, including unit-letter equivalence. "
        "The full-address summary averages street and number when both are comparable. The joint model "
        "uses the two components separately. Every missing comparison adds zero log evidence.",
        "",
        "Reference pairs estimate the evidence in each score range. A regularized joint fit on the review sample "
        "adjusts for correlations among the signals and selection bias in the easier reference pairs. "
        "Individual signal percentages cannot be multiplied. Formally these are local estimates conditional on the "
        "candidate search and on being able to judge a pair. They do not establish live business status.",
        "",
        "## Population check",
        "",
        "| Predicted range | Same | Different | Mean estimate | Observed, weighted |",
        "|---|---:|---:|---:|---:|",
    ]
    for label in ("under 10%", "10–50%", "50–90%", "90–99%", "99%+"):
        r = stats["reliability"].get(label)
        if r:
            lines.append(
                f"| {label} | {r['same']} | {r['different']} | {pct(r['mean_prediction'])} | {pct(r['observed_fraction'])} |"
            )
    lines += [
        "",
        f"Weighted leave-venue-out Brier scores were {audit['without_spelling']['brier']:.5f} with the rarity-weighted name metric "
        f"and {audit['with_spelling']['brier']:.5f} with additional spelling similarity. Lower is better. "
        f"The selected fit {'uses' if model['spelling_selected'] else 'omits'} the additional spelling signal.",
        "",
        "## Exact names across catalogs",
        "",
        f"The reviewed-sample Brier score is {stats['brier']:.5f} using the combined scorer, "
        f"compared with {audit['joint_model_held_out']['brier']:.5f} using the previous joint model alone.",
        "",
        "Counts include every eligible exact normalized name pair, at every separation. The name-only estimate "
        "averages the conditional rates over the observed distance mix in that name group. "
        "The address and contact adjustments are fitted among exact-name pairs. All 11 close review cases and "
        "their linked names were withheld from fitting. The two distant OSM–Overture cases remain unresolved.",
        "",
        "| OSM–Overture, one distinctive word unique in both | Same | Different | Unresolved |",
        "|---|---:|---:|---:|",
    ]
    cells = report["exact_name_cohorts"]["strata"]
    for row in cells:
        if row["source_pair"] == "osm/overture" and row["name_group"] == "unique_word":
            lines.append(f"| {row['distance']} | {row['same']} | {row['different']} | {row['unresolved']} |")
    lines += [
        "",
        "Cross-validated predictions and review provenance for every eligible exact pair are in "
        "exact-name-predictions.csv. Judgments are easier to establish at some distances. Sparse bands can "
        "borrow information from other catalogs. The saved score identifies the source of its support.",
        "",
        "## Previously reviewed pairs",
        "",
        "| Overture | OpenStreetMap | Name alone | Name and pins | All evidence | Joint-model review sensitivity, 10th–90th percentile |",
        "|---|---|---:|---:|---:|---|",
    ]
    for r in report["review_cases"]:
        interval = r.get("review_sample_interval_80", [])
        estimates = r.get("exact_name_estimates") or {}
        lines.append(
            f"| {r['overture']} | {r['osm']} | {pct(estimates.get('name_only'))} | "
            f"{pct(estimates.get('name_and_pin'))} | {pct(r['probability'])} | "
            + (
                " to ".join(map(pct, interval))
                if interval
                else "Exact-name model"
                if estimates
                else "Outside fitted population"
            )
            + " |"
        )
    lines += [
        "",
        "The sensitivity range resamples the review pairs within each stratum. It excludes uncertainty in the "
        "witness links, reviewer judgments, correlated restaurants and future catalog changes. Two businesses that share "
        "an address and phone can still be a difficult case. Nearby Google place IDs and categories for these examples "
        "are in validation.json.",
        "",
        f"The comparison file contains all {report['current_queue']} Overture discovery candidates. "
        f"{report['scored_queue']} have an eligible OSM comparison. The file records the reason for each withheld score. "
        "The production discovery queue remains available for comparison.",
        "",
    ]
    (out / "report.md").write_text("\n".join(lines))
