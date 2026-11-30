"""Separate capture, registration and scoring for a future untouched V5 cohort."""

import argparse
import json
from pathlib import Path
from unittest.mock import patch

import joblib

from src.evaluation.metrics import cluster_intervals, family_metrics, metrics
from src.features.extract_canvas_features import read_jsonl, write_jsonl
from third_party_external import pipeline as external
from v5.collect import CHROME, DATA
from v5.develop import OUTPUT, matrix, read_pages, sha


def frozen():
    external.checked_frozen()
    lock = json.loads((OUTPUT / "freeze.json").read_text(encoding="utf-8"))
    for name, expected in lock["source_sha256"].items():
        if sha(OUTPUT.parent / name) != expected:
            raise ValueError(f"Frozen V5 executable differs: {name}")
    if (sha(DATA / "monitor.js") != lock["monitor_sha256"]
            or sha(OUTPUT / "page_features.jsonl") != lock["features_file_sha256"]):
        raise ValueError("Frozen monitor or development input differs")
    if lock["primary"] == "hybrid" and sha(OUTPUT / "candidate.joblib") != lock["bundle_sha256"]:
        raise ValueError("Frozen model differs")
    return lock


def sources(root):
    with patch.object(external, "SOURCE", root / "sources"), patch.object(
        external, "PROVENANCE", root / "provenance.json"
    ):
        entries, groups = external.preflight()
    known = json.loads(external.PROVENANCE.read_text(encoding="utf-8"))
    def repo(entry):
        return entry["repository"].lower().rstrip("/").removesuffix(".git")
    repositories = {repo(row) for row in known}
    prior_ids = {row["implementation_id"] for row in known}
    known_hashes = {value for row in known for name, value in row["upstream"].get("file_sha256", {}).items()
                    if name.endswith((".js", ".mjs"))}
    for row in entries:
        upstream = row.get("upstream", {})
        evidence = row.get("independent_lineage_review")
        if not evidence or not (upstream.get("version") or upstream.get("commit")):
            raise ValueError("Fresh entries need independent lineage evidence and an upstream pin")
        if repo(row) in repositories or row["implementation_id"] in prior_ids or any(
            value in known_hashes for name, value in upstream.get("file_sha256", {}).items()
            if name.endswith((".js", ".mjs"))
        ):
            raise ValueError(f"Known implementation overlap: {row['external_id']}")
    if set(groups.values()) != {0, 1}:
        raise ValueError("Both classes must be represented")
    return entries


def registration(root):
    lock = frozen()
    entries = sources(root)
    coverage = root / "confirmation" / "coverage.jsonl"
    rows = read_jsonl(coverage)
    planned = [(r["external_id"], mode, repeat, r["label"], r["implementation_id"])
               for r in entries for mode in r["modes"] for repeat in range(1, r["repeats_per_mode"] + 1)]
    if sorted(planned) != sorted((r["external_id"], r["mode"], r["repeat"], r["label"], r["family_id"]) for r in rows):
        raise ValueError("Coverage must account for the full declared source plan")
    if {r["label"] for r in rows if r["eligible"]} != {0, 1}:
        raise ValueError("Both classes must have observable runs")
    return {"primary": lock["primary"], "threshold": lock["threshold"], "v5_model_receipt": sha(OUTPUT / "freeze.json"),
            "evaluation_sha256": sha(Path(__file__)), "planned_runs": len(rows),
            "coverage_sha256": sha(coverage), "source_manifest_sha256": sha(root / "provenance.json"),
            "raw_events_sha256": {r["events"]: sha(root / "confirmation" / r["events"])
                                 for r in rows if r.get("events")}}


def evaluate(root):
    if json.loads((root / "registration.json").read_text()) != registration(root):
        raise ValueError("The registered data or evaluator changed")
    lock = frozen()
    primary = lock["primary"]
    rows, planned = read_pages(root, ("confirmation",))
    y = [r["label"] for r in rows]
    flags = {name: [r[name] for r in rows] for name in ("B1", "B2", "C")}
    flags["flow_rule"] = [int(r["flow_rule"] >= 2) for r in rows]
    if primary == "hybrid":
        model = joblib.load(OUTPUT / "candidate.joblib")
        flags["hybrid"] = [int(val >= lock["threshold"])
                           for val in model.predict_proba(matrix(rows, "hybrid"))[:, 1]]
    decisions = [{key: row[key] for key in ("run_id", "family_id", "label", "mode")} |
                 {name: values[i] for name, values in flags.items()} for i, row in enumerate(rows)]
    remap = [r | {"D": r[primary], "D0": r["B2"]} for r in decisions]
    paired = cluster_intervals(remap, ("D", "D0"))["D_minus_D0"]
    expected_groups = {r["family_id"] for r in planned}
    observed_groups = {r["family_id"] for r in decisions}
    summary = {
        "primary": primary, "planned": len(planned), "eligible": len(rows),
        "planned_groups": len(expected_groups), "eligible_groups": len(observed_groups),
        "unobservable_groups": sorted(expected_groups - observed_groups),
        "metrics": {name: metrics(y, predictions) for name, predictions in flags.items()},
        "family_metrics": {name: family_metrics(rows, predictions) for name, predictions in flags.items()},
        "paired_primary_minus_b2": paired,
        "criterion_met": (expected_groups == observed_groups and paired["fpr"][1] < 0
                          and paired["recall"][0] >= -lock["recall_loss_budget"]),
        "end_to_end": {name: {"detected_positive_runs": sum(r[name] for r in decisions if r["label"] == 1),
                                "planned_positive_runs": sum(r["label"] == 1 for r in planned)} for name in flags},
    }
    out = root / "results"
    out.mkdir(exist_ok=False)
    write_jsonl(out / "predictions.jsonl", decisions)
    (out / "summary.json").write_text(json.dumps(summary, indent=2, allow_nan=False) + chr(10), encoding="utf-8")


if __name__ == "__main__":
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("phase", choices=("capture", "register", "evaluate"))
    p.add_argument("root", type=Path)
    args = p.parse_args()
    root = args.root.resolve()
    if args.phase == "capture":
        frozen()
        sources(root)
        signed_models, _ = external.checked_frozen()
        with patch.object(external, "SOURCE", root / "sources"), patch.object(
            external, "PROVENANCE", root / "provenance.json"
        ), patch.object(external, "checked_frozen", return_value=(signed_models, DATA / "monitor.js")):
            external.validate(root / "confirmation", CHROME)
    elif args.phase == "register":
        receipt = registration(root)
        with (root / "registration.json").open("x", encoding="utf-8") as handle:
            handle.write(json.dumps(receipt, indent=2) + chr(10))
    else:
        evaluate(root)
