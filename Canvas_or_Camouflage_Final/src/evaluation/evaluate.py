"""Evaluate frozen detectors, export errors and draw a fixed crawl audit sample."""

import argparse
import json
import random
from collections import Counter, defaultdict
from pathlib import Path

from src.detectors.logistic import materialize, probabilities
from src.detectors.rules import MAIN_DETECTORS, RULES, SANITY_REFERENCES, context_score
from src.evaluation.metrics import adjusted_precision, cluster_intervals, metrics
from src.features.extract_canvas_features import extract, read_jsonl, write_jsonl
from src.runner.browser import monitor_hash
from src.validation.freeze import check_controlled, digest, load_frozen


def predict(rows, receipt, models):
    columns = ("run_id", "family_id", "frame_id", "document_id", "canvas_id")
    predictions = [{**{key: row[key] for key in columns}, "label": row.get("label")}
                   for row in rows]
    if rows:
        for row, item in zip(rows, predictions, strict=True):
            contextual = materialize(row, receipt["settings"]["D"]["window_ms"])
            item.update({name: int(rule(contextual)) for name, rule in RULES.items()})
            item["C_score"] = context_score(contextual)
        for name, setting in receipt["settings"].items():
            scores = probabilities(models[name], rows, setting["columns"], setting["window_ms"])
            for item, score in zip(predictions, scores, strict=True):
                item[name] = int(score >= setting["threshold"])
                item[f"{name}_score"] = float(score)
    return predictions


def aggregate(predictions, names):
    by_run = defaultdict(list)
    for item in predictions:
        by_run[item["run_id"]].append(item)
    return [{"run_id": run_id, "family_id": items[0]["family_id"],
             "label": (None if any(item["label"] is None for item in items)
                       else max(item["label"] for item in items)),
             **{name: max(item[name] for item in items) for name in names}}
            for run_id, items in by_run.items()]


def summarize(predictions, names):
    labeled = [item for item in predictions if item["label"] in (0, 1)]
    return {name: metrics([item["label"] for item in labeled], [item[name] for item in labeled])
            for name in names}


def write_report(output, mode, summary):
    lines = [f"# {mode.capitalize()} evaluation", "",
             f'- Attempted runs: {summary["attempted_runs"]}',
             f'- Successful runs: {summary["successful_runs"]}',
             f'- Successful runs without extraction: {len(summary["no_observed_extraction"])}',
             f'- Extracted canvases: {summary["extracted_canvases"]}',
             f'- Pages with extraction: {summary["pages_with_extraction"]}', ""]
    fields = ("tp", "fp", "tn", "fn", "precision", "recall", "f1", "fpr", "balanced_accuracy")
    for unit in ("canvas", "page"):
        results = summary.get(f"{unit}_metrics")
        lines.extend([f"## {unit.capitalize()} results", ""])
        if results is None:
            lines.extend(["| Detector | Positive flags |", "| --- | ---: |"])
            lines.extend(f"| {name} | {value} |"
                         for name, value in summary[f"positive_{unit}_flags"].items())
        else:
            lines.extend(["| Detector | " + " | ".join(fields) + " |",
                          "| --- | " + " | ".join(["---:"] * len(fields)) + " |"])
            for name, result in results.items():
                values = [result[field] for field in fields]
                formatted = ["—" if value is None else
                             f"{value:.1%}" if isinstance(value, float) else str(value)
                             for value in values]
                lines.append(f"| {name} | " + " | ".join(formatted) + " |")
        lines.append("")
    (output / "report.md").write_text("\n".join(lines), encoding="utf-8")


def crawl_sample(pages, output):
    rng = random.Random(7121)
    selected = []
    for flag in (0, 1):
        group = sorted(item["run_id"] for item in pages if item["D"] == flag)
        selected.extend(rng.sample(group, min(10, len(group))))
    (output / "manual_audit.json").write_text(json.dumps([
        {"run_id": run_id, "reviewer_1": None, "reviewer_2": None,
         "adjudicated_label": None, "evidence": ""}
        for run_id in sorted(selected)
    ], indent=2) + "\n", encoding="utf-8")


def evaluate(mode, manifest_path, freeze_path, output):
    receipt, models = load_frozen(freeze_path)
    manifest = read_jsonl(manifest_path)
    if not manifest or any(row["split"] != mode for row in manifest):
        raise ValueError("Expected one final evaluation split")
    if len({row["run_id"] for row in manifest}) != len(manifest):
        raise ValueError("Duplicate run IDs")
    if mode in {"external", "crawl"}:
        input_hash = digest(manifest_path.parent / "input.json")
        if any(row["input_sha256"] != input_hash for row in manifest):
            raise ValueError("Field input snapshot differs from preregistered capture input")
    rows = []
    no_extraction = []
    ambiguous_external = []
    for run in manifest:
        if not run["execution_success"]:
            continue
        if run["monitor_sha256"] != monitor_hash() or run["browser_version"] != receipt["browser_version"]:
            raise ValueError(f"Unfrozen capture configuration for {run['run_id']}")
        extracted = list(extract(read_jsonl(manifest_path.parent / run["raw_events_file"]), run))
        if not extracted:
            no_extraction.append(run["run_id"])
        if mode == "external" and len(extracted) > 1:
            # A demo-level label cannot identify which of several canvases caused the extraction.
            ambiguous_external.append(run["run_id"])
            for row in extracted:
                row["label"] = None
        rows.extend(extracted)
    if mode == "sealed":
        check_controlled(rows, mode)
    names = (*RULES, *models)
    predictions = predict(rows, receipt, models)
    pages = aggregate(predictions, names)
    summary = {
        "main_detectors": MAIN_DETECTORS,
        "sanity_references": SANITY_REFERENCES,
        "ablations": [name for name in models if name not in MAIN_DETECTORS],
        "attempted_runs": len(manifest),
        "successful_runs": sum(row["execution_success"] for row in manifest),
        "failed_runs": [row["run_id"] for row in manifest if not row["execution_success"]],
        "no_observed_extraction": no_extraction,
        "multi_canvas_external_without_labels": ambiguous_external,
        "extracted_canvases": len(predictions), "pages_with_extraction": len(pages),
        "families_with_extraction": dict(Counter(row["family_id"] for row in pages)),
        "positive_canvas_flags": {name: sum(item[name] for item in predictions) for name in names},
        "positive_page_flags": {name: sum(item[name] for item in pages) for name in names},
    }
    if mode != "crawl":
        summary["canvas_metrics"] = summarize(predictions, names)
        summary["page_metrics"] = summarize(pages, names)
        summary["canvas_family_bootstrap_95"] = cluster_intervals(predictions, names)
        summary["page_family_bootstrap_95"] = cluster_intervals(pages, names)
        summary["assumed_prevalence_precision"] = {
            name: adjusted_precision(result) for name, result in summary["canvas_metrics"].items()
        }
        families = defaultdict(list)
        for item in predictions:
            families[item["family_id"]].append(item)
        summary["canvas_metrics_by_family"] = {
            family: summarize(items, names) for family, items in sorted(families.items())
        }
    output.mkdir(parents=True, exist_ok=False)
    write_jsonl(output / "canvas_predictions.jsonl", predictions)
    write_jsonl(output / "page_predictions.jsonl", pages)
    write_jsonl(output / "errors.jsonl", (
        {"prediction": item, "features": row["features"],
         "interaction_delta_ms": row["interaction_delta_ms"],
         "ground_truth_reason": row.get("reason", row.get("justification")),
         "errors": [name for name in names if item[name] != item["label"]]}
        for row, item in zip(rows, predictions, strict=True)
        if item["label"] in (0, 1) and any(item[name] != item["label"] for name in names)
    ))
    if mode == "crawl":
        crawl_sample(pages, output)
    (output / "summary.json").write_text(json.dumps(summary, indent=2, allow_nan=False), encoding="utf-8")
    write_report(output, mode, summary)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("mode", choices=["sealed", "external", "crawl"])
    parser.add_argument("manifest", type=Path)
    parser.add_argument("--freeze", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    evaluate(args.mode, args.manifest, args.freeze, args.output)
