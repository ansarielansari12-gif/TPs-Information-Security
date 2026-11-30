"""Fit and assess unfrozen D0/D candidates on the fresh controlled campaign."""

import argparse
import json
from pathlib import Path

import joblib

from src.detectors.logistic import FEATURE_SETS, fit, materialize
from src.detectors.rules import RULES
from src.evaluation.metrics import cluster_intervals, family_metrics, metrics
from src.features.extract_canvas_features import join_manifest, read_jsonl, write_jsonl
from src.validation.freeze import check_controlled, digest
from src.validation.lofo import nested, select


def run(features, manifest, output):
    rows = list(join_manifest(read_jsonl(features), read_jsonl(manifest)))
    check_controlled(rows, "development")
    output.mkdir(parents=True, exist_ok=False)
    truth = [row["label"] for row in rows]
    settings, models, summaries = {}, {}, {}
    records = [{key: row[key] for key in
                ("run_id", "family_id", "frame_id", "document_id", "canvas_id", "label")}
               for row in rows]
    for name, rule in RULES.items():
        # Fixed 500 ms for this development comparison. Final C uses D's frozen window.
        flags = [int(rule(materialize(row, 500))) for row in rows]
        summaries[name] = metrics(truth, flags)
        for record, flag in zip(records, flags, strict=True):
            record[name] = flag
    for name in ("D0", "D"):
        columns = FEATURE_SETS[name]
        print(f"Running nested LOFO for {name}", flush=True)
        scores, predicted = nested(rows, columns)
        flags = predicted.tolist()
        summaries[name] = {**metrics(truth, flags), "held_out_families": family_metrics(rows, flags)}
        for record, flag, score in zip(records, flags, scores, strict=True):
            record.update({name: flag, f"{name}_score": float(score)})
        c, window, threshold = select(rows, columns)
        settings[name] = {"columns": columns, "c": c, "window_ms": window, "threshold": threshold}
        models[name] = fit(rows, columns, c, window)
    write_jsonl(output / "development_predictions.jsonl", records)
    joblib.dump(models, output / "candidate_models.joblib")
    summary = {"status": "development_candidates", "browser": rows[0]["browser_version"],
               "backends": sorted({row.get("backend", "playwright") for row in rows}),
               "n_canvases": len(rows), "n_families": len({row["family_id"] for row in rows}),
               "monitor_sha256": rows[0]["monitor_sha256"],
               "features_sha256": digest(features), "manifest_sha256": digest(manifest),
               "settings": settings, "comparisons": summaries,
               "family_bootstrap_95": cluster_intervals(records, tuple(summaries))}
    (output / "summary.json").write_text(json.dumps(summary, indent=2) + "\n", encoding="utf-8")
    print(f"Candidate models and held-out results saved in {output}", flush=True)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("features", type=Path)
    parser.add_argument("manifest", type=Path)
    parser.add_argument("output", type=Path)
    args = parser.parse_args()
    run(args.features, args.manifest, args.output)
