"""Rebuild a development-only comparison from the supplied archive's raw logs."""

import argparse
import csv
import hashlib
import io
import json
from pathlib import Path
from zipfile import ZipFile

import joblib
import sklearn

from src.detectors.logistic import FEATURE_SETS, fit, materialize
from src.detectors.rules import RULES
from src.evaluation.metrics import cluster_intervals, family_metrics, metrics
from src.features.extract_canvas_features import (
    extract, feature_record, join_manifest, write_jsonl,
)
from src.validation.lofo import groups, out_of_fold
from src.validation.audits import audit

PREFIX = "canvas-or-camouflage/"
C, WINDOW, THRESHOLD = 1, 500, 0.5
SCHEMA = {"toDataURL", "toBlob", "toBlob_result", "getImageData", "interaction",
          "fillText", "strokeText", "fillRect", "strokeRect", "drawImage", "save", "restore",
          "translate", "rotate", "scale", "canvas_resize", "draw_other", "addEventListener"}


def normalize(events, run_id):
    """Convert the archive schema without carrying output hashes or source URLs forward."""
    origins = {}
    pending = {}
    previous = 0
    for event in events:
        if event["run_id"] != run_id or event["schema_version"] != "1.0" or event["seq"] <= previous:
            raise ValueError(f"Unexpected archive event identity or ordering in {run_id}")
        previous = event["seq"]
        frame, kind = event["frame_id"], event["event_type"]
        if kind == "monitor_init":
            if frame in origins:
                raise ValueError(f"Replay supports one document per frame: {run_id}")
            origins[frame] = (event["time_origin"] + event["timestamp_ms"], event["timestamp_ms"])
            continue
        if kind not in SCHEMA:
            continue
        origin, start = origins[frame]
        row = {
            "schema_version": 1, "run_id": run_id, "frame_id": frame,
            "document_id": f"archive-{frame}", "main_frame": event["main_frame"],
            "frame_origin": event["frame_origin"], "event_type": kind, "sequence": event["seq"],
            "timestamp_ms": event["timestamp_ms"] - start, "time_origin_ms": origin,
        }
        if "canvas_id" in event:
            row.update({key: event[key] for key in ("canvas_id", "canvas_width", "canvas_height")})
        if kind == "interaction":
            row.update(event_type=event["interaction_type"], is_trusted=event["is_trusted"])
        elif kind in {"fillText", "strokeText"}:
            row.update(text_length=event["text_length"], distinct_character_count=event["distinct_chars"],
                       contains_non_ascii=event["contains_non_ascii"], current_font=event["font"],
                       current_color=event["color"])
        elif kind == "draw_other":
            row["event_type"] = event["method"]
        elif kind == "addEventListener":
            row.update(listener_type=event["listener_type"], target_type=event["target_type"])
        elif kind == "canvas_resize":
            row["event_type"] = "reset"
        elif kind == "toBlob_result":
            key = (frame, event["canvas_id"])
            row.update(event_type="toBlobComplete", readback_id=pending.pop(key),
                       output_mime=event["blob_type"], has_output=bool(event["blob_size"]))
        elif kind in {"toDataURL", "toBlob", "getImageData"}:
            row.update(canvas_in_dom=event["canvas_in_dom"], canvas_visible=event["canvas_visible"])
            if kind == "toDataURL":
                row.update(requested_mime=event["mime_requested"], output_mime=event["mime_returned"],
                           has_output=bool(event["mime_returned"]))
            elif kind == "toBlob":
                key = (frame, event["canvas_id"])
                if key in pending:
                    raise ValueError(f"Archive cannot pair overlapping Blob calls: {run_id}")
                pending[key] = event["seq"]
                row.update(readback_id=event["seq"], requested_mime=event["mime_requested"])
            else:
                row.update({key: event[key] for key in ("sx", "sy", "sw", "sh", "read_area")})
                row.update(read_width=abs(event["sw"]), read_height=abs(event["sh"]))
        yield row
    if pending:
        raise ValueError(f"Unpaired Blob request in {run_id}")


def archive_inputs(path, output):
    features, manifest = [], []
    with ZipFile(path) as archive:
        header = archive.read(PREFIX + "metadata/experiment_manifest.csv").decode("utf-8-sig")
        for capture in csv.DictReader(io.StringIO(header)):
            if capture["split"] != "development":
                continue
            run_id = capture["run_id"]
            if not run_id.startswith("dev_") or not all(c.isascii() and (c.isalnum() or c == "_") for c in run_id):
                raise ValueError("Unsafe or invalid archive run ID")
            if capture["execution_success"] != "True":
                raise ValueError(f"Archive reports a failed capture: {run_id}")
            raw_member = PREFIX + f"data/raw_events/{run_id}.jsonl"
            source = archive.read(raw_member)
            events = list(normalize((json.loads(line) for line in source.splitlines() if line), run_id))
            counts = list(extract(events, {"run_id": run_id}))
            if len(counts) != 1:
                raise ValueError(f"Archive expects a single labeled extraction per development run: {run_id}")
            manifest.append({
                "run_id": run_id, "family_id": capture["family_id"], "variant_id": capture["variant_id"],
                "label": {"benign": 0, "fingerprinting": 1}[capture["ground_truth"]],
                "ground_truth_reason": capture["ground_truth_reason"],
                "browser_version": capture["browser_version"], "execution_success": True,
                "split": "development", "dataset": "archive_development",
                "archive_member": raw_member, "original_log_sha256": hashlib.sha256(source).hexdigest(),
            })
            features.extend(map(feature_record, counts))
            write_jsonl(output / "normalized_events" / f"{run_id}.jsonl", events)
    write_jsonl(output / "manifest.jsonl", manifest)
    write_jsonl(output / "canvas_features.jsonl", features)
    return list(join_manifest(features, manifest))


def replay(archive, output):
    output.mkdir(parents=True, exist_ok=False)
    rows = archive_inputs(archive, output)
    labels = groups(rows)
    truth = [row["label"] for row in rows]
    results, models = {}, {}
    predictions = [{**{key: row[key] for key in ("run_id", "frame_id", "document_id", "canvas_id")}}
                   for row in rows]
    for name, detector in RULES.items():
        results[name] = record_scores(rows, truth, predictions, name,
                                      [int(detector(materialize(row, WINDOW))) for row in rows])
    for name, columns in FEATURE_SETS.items():
        scores = out_of_fold(rows, columns, C, WINDOW)
        results[name] = record_scores(rows, truth, predictions, name, scores)
        models[name] = fit(rows, columns, C, WINDOW)
    write_jsonl(output / "predictions_lofo.jsonl", predictions)
    write_jsonl(output / "errors_D.jsonl", (
        {**prediction, "family_id": row["family_id"], "label": row["label"],
         "reason": row["ground_truth_reason"], "features": materialize(row, WINDOW)}
        for row, prediction in zip(rows, predictions, strict=True)
        if prediction["D"] != row["label"]
    ))
    joblib.dump(models, output / "development_models.joblib")

    labeled = [item | {"family_id": row["family_id"], "label": row["label"]}
               for row, item in zip(rows, predictions, strict=True)]
    details = {
        "dataset": "archived development runs only", "archive_sha256": hashlib.sha256(archive.read_bytes()).hexdigest(),
        "capture_browsers": sorted({row["browser_version"] for row in rows}),
        "n_canvases": len(rows), "n_families": len(labels), "scikit_learn": sklearn.__version__,
        "settings": {"C": C, "interaction_window_ms": WINDOW, "threshold": THRESHOLD},
        "model_features": FEATURE_SETS, "comparisons": results,
        **audit(rows, 199),
        "family_bootstrap_95": cluster_intervals(labeled, tuple(results)),
    }
    (output / "summary.json").write_text(json.dumps(details, indent=2) + "\n", encoding="utf-8")
    write_report(output, details)


def record_scores(rows, truth, predictions, name, scores):
    predicted = [int(score >= THRESHOLD) for score in scores]
    for entry, flag, score in zip(predictions, predicted, scores, strict=True):
        entry[name] = flag
        entry[f"{name}_score"] = float(score)
    return {**metrics(truth, predicted), "held_out_families": family_metrics(rows, predicted)}


def write_report(output, details):
    lines = [
        "# Archived development replay", "",
        f'Replayed {details["n_canvases"]} extracted canvases from {details["n_families"]} families.',
        "The learned comparisons use leave-one-family-out predictions with C=1, a 500 ms interaction window and a 0.5 threshold.",
        "Rules were applied directly. Model files were fitted locally from the reconstructed features.",
        "This retrospective development comparison is separate from the 192-variant study and its sealed evaluation.", "",
        "| Detector | TP | FP | TN | FN | F1 | FPR | Balanced accuracy |",
        "| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |",
    ]
    for name, scores in details["comparisons"].items():
        label = "B1 (ML-CB Appendix A heuristic)" if name == "B1" else name
        lines.append(f'| {label} | {scores["tp"]} | {scores["fp"]} | {scores["tn"]} | {scores["fn"]} | '
                     f'{scores["f1"]:.3f} | {scores["fpr"]:.3f} | {scores["balanced_accuracy"]:.3f} |')
    d0, d = (details["comparisons"][name] for name in ("D0", "D"))
    delta = details["family_bootstrap_95"]["D_minus_D0"]["balanced_accuracy"]
    lines.extend([
        "", "## What the comparison shows", "",
        f'At the fixed threshold, false positives changed from {d0["fp"]} with D0 to {d["fp"]} with D. '
        f'False negatives changed from {d0["fn"]} to {d["fn"]}. '
        f'Balanced accuracy was {d0["balanced_accuracy"]:.3f} for D0 and {d["balanced_accuracy"]:.3f} for D.',
        f'The paired family bootstrap 95% interval for the balanced-accuracy difference (D − D0) '
        f'is [{delta[0]:+.3f}, {delta[1]:+.3f}].',
        "Each held-out family has one class. The per-family results give confusion counts and class-specific error rates.",
        "", "## Checks on the archived data", "",
        f'Family-label permutation p-value with 199 draws is {details["one_sided_monte_carlo_p"]:.3f}. '
        "Observed and shuffled scores use the same fixed-setting LOFO procedure.",
        f'{len(details["abs_correlation_gt_0_8"])} feature pairs exceeded the 0.8 absolute-correlation flag. '
        "Inspect the full matrix and the single-feature results in `summary.json`.",
        "The replay uses one canvas label per archived run, after verifying one extracted canvas per run. "
        "Timestamp origins and draw event names were reconciled through an explicit adapter. "
        "Input paths and output hashes were discarded during normalization.",
        "", "The archive supplies development evidence. Sealed, external, and crawl results remain pending.", "",
    ])
    (output / "REPORT.md").write_text("\n".join(lines), encoding="utf-8")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("archive", type=Path)
    parser.add_argument("output", type=Path)
    args = parser.parse_args()
    replay(args.archive, args.output)
