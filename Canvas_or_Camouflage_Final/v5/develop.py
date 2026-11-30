"""V5 grouped development, ablation and development-only model freeze."""

import hashlib
import json
from collections import Counter, defaultdict
from pathlib import Path

import joblib
import numpy as np
from sklearn.feature_extraction import DictVectorizer
from sklearn.linear_model import LogisticRegression
from sklearn.model_selection import StratifiedGroupKFold
from sklearn.pipeline import make_pipeline
from sklearn.preprocessing import StandardScaler

from src.detectors.logistic import materialize
from src.detectors.rules import RULES, context_score
from src.evaluation.metrics import cluster_intervals, family_metrics, metrics
from src.features.extract_canvas_features import extract, read_jsonl, write_jsonl
from v3.render_features import summarize
from v5.collect import DATA
from v5.features import features as data_flow
from v5.pilot import HOME

OUTPUT = HOME / "classification_development"
COHORTS = ("authored", "third_party", "new")
SETS = {
    "rendering_only": ("r_",), "context_only": ("r_", "c_"),
    "flow_only": ("f_",), "hybrid": ("r_", "c_", "f_"),
}
GRID = (.1, 1.)
CUTS = (.35, .5, .65)
FPR_BUDGET = .20
RECALL_LOSS = .10
IDS = ("frame_id", "document_id", "canvas_id")


def sha(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def read_pages(directory=DATA, cohorts=COHORTS):
    pages, planned = [], []
    for cohort in cohorts:
        batch = directory / cohort
        for record in read_jsonl(batch / "coverage.jsonl"):
            row = {k: record[k] for k in ("run_id", "family_id", "mode", "label", "eligible")}
            row.update(cohort=cohort, family_id=f"{cohort}:{row['family_id']}",
                       run_id=f"{cohort}:{row['run_id']}")
            planned.append(row | {"failure": next((record[k] for k in
                ("error", "functional_error", "instrumented_error") if k in record), None)})
            if not record["eligible"]:
                continue
            events = read_jsonl(batch / record["events"])
            base = list(extract(events, record))
            render = {tuple(r[k] for k in IDS): r for r in summarize(events, record)}
            flows = {tuple(r[k] for k in IDS): r for r in data_flow(
                [{**item, "schema_version": 3} for item in events])}
            scores, vectors = [], []
            for canvas in base:
                key = tuple(canvas[k] for k in IDS)
                f, r, flow = materialize(canvas, 500), render[key], flows.get(key, {})
                f_score = context_score(f)
                digest = bool(flow.get("digest_completed"))
                # Add evidence in combination; do not treat mere extraction or upload as identification.
                scores.append({
                    "C": int(RULES["C"](f)), "B1": int(RULES["B1"](f)), "B2": int(RULES["B2"](f)),
                    "flow_rule": (f_score + 2 * int(flow.get("digest_then_network_api", False))
                                  + int(digest and (f["text_present"] or r["fractional_calls"] > 0))
                                  - int(flow.get("download_activation", False) or
                                        flow.get("image_data_reused", False))),
                })
                vector = {
                    "r_area": min(f["log_extracted_area"], 12) / 12,
                    "r_has_text": int(f["text_present"]),
                    "r_distinct": int(f["text_has_10_distinct_characters"]),
                    "r_multicolor": int(f["text_uses_2plus_colors"]),
                    "r_fractional": min(np.log1p(r["fractional_calls"]) / np.log(9), 1.),
                    "r_curve": int(r["curve_calls"] > 0),
                    "r_state": int(f["save_or_restore_present"]),
                    "c_hidden": int(f["hidden_or_off_dom"]),
                    "c_interaction": int(f["recent_interaction_before_readback"]),
                    "c_repeat": int(f["repeated_same_canvas_readback"]),
                    "c_lossy": int(f["lossy_output"]),
                    "c_tiny": int(f["tiny_canvas_or_region"]),
                    "c_method_" + f["readback_method"]: 1,
                    **{"f_" + k: int(flow.get(k, False)) for k in
                       ("digest_completed", "digest_then_network_api", "image_to_network_api",
                        "download_activation", "image_data_reused")},
                }
                vectors.append(vector)
            if not vectors:
                raise ValueError("An eligible run has no canvas evidence")
            keys = set().union(*(v.keys() for v in vectors))
            pages.append(row | {"features": {k: max(v.get(k, 0) for v in vectors) for k in sorted(keys)},
                                "tracked_canvases": len(flows), "canvases": len(base),
                                **{k: max(s[k] for s in scores) for k in scores[0]}})
    return pages, planned


def folds(rows, n, seed):
    y = [r["label"] for r in rows]
    groups = [r["family_id"] for r in rows]
    for train, test in StratifiedGroupKFold(n, shuffle=True, random_state=seed).split(rows, y, groups):
        assert not {groups[i] for i in train} & {groups[i] for i in test}
        yield train, test


def matrix(rows, name):
    return [{k: v for k, v in r["features"].items() if k.startswith(SETS[name])} for r in rows]


def fit(rows, name, regularization):
    families = Counter(r["family_id"] for r in rows)
    counts = Counter({r["family_id"]: r["label"] for r in rows}.values())
    weights = [len(rows) / (2 * counts[r["label"]] * families[r["family_id"]]) for r in rows]
    y = [r["label"] for r in rows]
    model = make_pipeline(DictVectorizer(sparse=False), StandardScaler(), LogisticRegression(
        C=regularization, max_iter=1000, solver="liblinear", random_state=913))
    model.fit(matrix(rows, name), y, logisticregression__sample_weight=weights)
    return model


def score(rows, flags):
    def stats(indices):
        return metrics([rows[i]["label"] for i in indices], [int(flags[i]) for i in indices])
    return {"pooled": stats(list(range(len(rows)))), **{
        name: stats([i for i, r in enumerate(rows) if r["cohort"] == name]) for name in COHORTS
    }}


def rank(result, reference):
    real = result["third_party"]
    if real["fpr"] is None or real["recall"] is None:
        raise ValueError("Grouped validation needs both third-party classes across its held-out folds")
    recall_floor = reference["third_party"]["recall"] - RECALL_LOSS
    return (max(0., recall_floor - real["recall"]) + max(0., real["fpr"] - FPR_BUDGET),
            -real["balanced_accuracy"], -result["pooled"]["balanced_accuracy"])


def choose(rows, name, seed):
    inner = list(folds(rows, 3, seed))
    reference = score(rows, [r["B2"] for r in rows])
    best = None
    for strength in GRID:
        predicted = np.empty(len(rows))
        for train, valid in inner:
            model = fit([rows[i] for i in train], name, strength)
            predicted[valid] = model.predict_proba(matrix([rows[i] for i in valid], name))[:, 1]
        for threshold in CUTS:
            candidate = (rank(score(rows, predicted >= threshold), reference)
                         + (abs(threshold - .5), strength), strength, threshold)
            if best is None or candidate < best:
                best = candidate
    return best[1:]


def feature_audit(rows):
    data = {}
    signals = ("digest_completed", "digest_then_network_api", "image_to_network_api",
               "download_activation", "image_data_reused")
    for cohort in COHORTS:
        for label in (0, 1):
            subset = [r for r in rows if r["cohort"] == cohort and r["label"] == label]
            data[f"{cohort}:{label}"] = {
                "pages": len(subset), "families": len({r["family_id"] for r in subset}),
                "untracked_pages": sum(not r["tracked_canvases"] for r in subset),
                "canvases": sum(r["canvases"] for r in subset),
                "tracked_canvases": sum(r["tracked_canvases"] for r in subset),
                "flow_prevalence_counts": {
                    field: sum(r["features"].get("f_" + field, 0) for r in subset) for field in signals},
                "digest_families": sorted({r["family_id"] for r in subset if r["features"]["f_digest_completed"]}),
                "nonfinite_features": sum(not np.isfinite(v) for r in subset for v in r["features"].values()),
            }
    return data


def main():
    rows, planned = read_pages()
    OUTPUT.mkdir(exist_ok=False)
    inner_parameters, predictions = {}, {}
    outer = list(folds(rows, 4, 913))
    for name in SETS:
        result = np.empty(len(rows), dtype=int)
        inner_parameters[name] = []
        for k, (train, test) in enumerate(outer):
            training = [rows[i] for i in train]
            strength, threshold = choose(training, name, 914 + k)
            model = fit(training, name, strength)
            result[test] = model.predict_proba(matrix([rows[i] for i in test], name))[:, 1] >= threshold
            inner_parameters[name].append({"C": strength, "threshold": threshold})
        predictions[name] = result.tolist()
    for name in ("C", "B1", "B2", "flow_rule"):
        predictions[name] = [int(row[name] >= (2 if name == "flow_rule" else 1)) for row in rows]
    comparison = {name: score(rows, flags) for name, flags in predictions.items()}
    primary = min(("flow_rule", "hybrid"),
                  key=lambda name: rank(comparison[name], comparison["B2"]))
    evaluated = [{key: row[key] for key in ("run_id", "family_id", "label", "cohort", "mode")} |
                 {name: flags[i] for name, flags in predictions.items()} for i, row in enumerate(rows)]
    write_jsonl(OUTPUT / "oof_predictions.jsonl", evaluated)
    write_jsonl(OUTPUT / "page_features.jsonl", rows)
    write_jsonl(OUTPUT / "planned_runs.jsonl", planned)
    paired_rows = [r | {"D": r[primary], "D0": r["B2"]} for r in evaluated if r["cohort"] == "third_party"]
    paired = cluster_intervals(paired_rows, ("D", "D0"))["D_minus_D0"]
    costs = {}
    for name in predictions:
        costs[name] = {}
        for cohort in COHORTS:
            positives = [r for r in planned if r["cohort"] == cohort and r["label"] == 1]
            detected = [r for r in evaluated if r["cohort"] == cohort and r["label"] == 1 and r[name]]
            costs[name][cohort] = {"detected_runs": len(detected), "planned_positive_runs": len(positives),
                                   "detected_groups": len({r["family_id"] for r in detected}),
                                   "planned_positive_groups": len({r["family_id"] for r in positives})}
    result = {
        "scope": "grouped development only",
        "planned": len(planned), "eligible": len(rows), "families": len({r["family_id"] for r in rows}),
        "comparisons": comparison, "outer_inner_settings": inner_parameters,
        "candidate": primary, "third_party_paired_candidate_minus_b2": paired,
        "family_metrics": {name: family_metrics(rows, flags) for name, flags in predictions.items()},
        "end_to_end": costs, "feature_audit": feature_audit(rows),
    }
    (OUTPUT / "summary.json").write_text(json.dumps(result, indent=2, allow_nan=False) + "\n", encoding="utf-8")
    # This binds a development-selected pipeline before a future independent confirmation.
    # Data and a registration of that fresh cohort are still needed before testing.
    setting = {"primary": primary, "threshold": 2, "status": "candidate_frozen_no_confirmation",
               "comparison_reference": "B2", "recall_loss_budget": RECALL_LOSS,
               "false_positive_budget": FPR_BUDGET,
               "claim_rule": "upper paired FPR difference < 0 and lower paired recall difference >= -0.10",
               "features_file_sha256": sha(OUTPUT / "page_features.jsonl"),
               "monitor_sha256": sha(DATA / "monitor.js"),
               "source_sha256": {name: sha(HOME / name) for name in
                                 ("develop.py", "features.py", "collect.py", "flow_extensions.js",
                                  "flow_instrumentation.js", "expanded_pilot.py")}}
    if primary == "hybrid":
        strength, threshold = choose(rows, "hybrid", 941)
        bundle = OUTPUT / "candidate.joblib"
        joblib.dump(fit(rows, "hybrid", strength), bundle)
        setting.update(threshold=threshold, C=strength, bundle_sha256=sha(bundle))
    (OUTPUT / "freeze.json").write_text(json.dumps(setting, indent=2) + "\n", encoding="utf-8")
    print(f"{len(rows)} usable development runs from {result['families']} families; selected {primary}")


if __name__ == "__main__":
    main()
