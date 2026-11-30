"""Fit on complete development data and record the immutable evaluation contract."""

import argparse
import hashlib
import json
import platform
from collections import Counter
from pathlib import Path

import joblib
import sklearn

from src.detectors.logistic import FEATURE_SETS, fit
from src.evaluation.metrics import family_metrics, metrics
from src.features.extract_canvas_features import join_manifest, read_jsonl
from src.runner.browser import ROOT, monitor_hash, require_pilot
from src.runner.controlled_runner import FIXTURE, render_page, variants
from src.validation.lofo import groups, nested, select


def digest(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def protocol_hashes():
    paths = [*ROOT.glob("src/**/*.py"), ROOT / "src/instrumentation/monitor.js",
             ROOT / "src/instrumentation/schema.md", ROOT / "scenarios/controlled.js",
             ROOT / "metadata/families.json", ROOT / "metadata/variants.json",
             ROOT / "FROZEN_EXPERIMENT.md", ROOT / "crawl/targets.json", ROOT / "requirements.txt"]
    return {path.relative_to(ROOT).as_posix(): digest(path) for path in sorted(paths)}


def check_controlled(rows, split):
    expected = {row["run_id"]: row for row in variants() if row["split"] == split}
    fixture = FIXTURE.read_text(encoding="utf-8")
    observed = set()
    canvases = set()
    versions = set()
    for row in rows:
        run_id = row["run_id"]
        if run_id not in expected:
            raise ValueError(f"Unexpected {split} run: {run_id}")
        if any(row.get(key) != expected[run_id][key]
               for key in ("split", "family_id", "variant_id", "label", "seed")):
            raise ValueError(f"Controlled provenance mismatch for {run_id}")
        if row.get("monitor_sha256") != monitor_hash() or not row.get("execution_success"):
            raise ValueError(f"Run has invalid monitor evidence: {run_id}")
        page_hash = hashlib.sha256(render_page(expected[run_id], fixture).encode("utf-8")).hexdigest()
        if row.get("page_sha256") != page_hash:
            raise ValueError(f"Wrong controlled fixture hash: {run_id}")
        versions.add(row["browser_version"])
        key = (run_id, row["frame_id"], row["document_id"], row["canvas_id"])
        if key in canvases:
            raise ValueError(f"Duplicate canvas: {key}")
        canvases.add(key)
        observed.add(run_id)
    if observed != set(expected) or len(versions) != 1:
        raise ValueError(f"Incomplete {split} coverage or mixed browsers: "
                         f"{list(sorted(set(expected) - observed))[:10]}")


def freeze(feature_file, pilot, output, *, permutations, manifest=None):
    from src.validation.audits import audit

    require_pilot(pilot)
    manifest = manifest or feature_file.with_name("manifest.jsonl")
    rows = list(join_manifest(read_jsonl(feature_file), read_jsonl(manifest)))
    check_controlled(rows, "development")
    groups(rows)
    if output.exists():
        raise FileExistsError(output)
    development = {}
    settings = {}
    models = {}
    for name, columns in FEATURE_SETS.items():
        print(f"Nested LOFO: {name}", flush=True)
        _, predictions = nested(rows, columns)
        development[name] = {**metrics([row["label"] for row in rows], predictions.tolist()),
                             "held_out_families": family_metrics(rows, predictions.tolist())}
        c, window, threshold = select(rows, columns)
        models[name] = fit(rows, columns, c, window)
        settings[name] = {"columns": list(columns), "c": c,
                          "window_ms": window, "threshold": threshold}
    print("Running development shortcut, correlation and permutation audits", flush=True)
    audits = audit(rows, permutations)
    output.mkdir(parents=True)
    bundle = output / "models.joblib"
    joblib.dump(models, bundle)
    receipt = {
        "status": "frozen", "development_sha256": digest(feature_file),
        "external_registration": "separate manifest snapshot before external capture",
        "development_manifest_sha256": digest(manifest),
        "pilot_manifest_sha256": digest(pilot), "bundle_sha256": digest(bundle),
        "development_families": dict(Counter(row["family_id"] for row in rows)),
        "browser_version": rows[0]["browser_version"],
        "python": platform.python_version(), "scikit_learn": sklearn.__version__,
        "settings": settings, "files": protocol_hashes(),
    }
    (output / "development.json").write_text(json.dumps({"lofo": development, "audits": audits},
                                                        indent=2, allow_nan=False), encoding="utf-8")
    (output / "freeze.json").write_text(json.dumps(receipt, indent=2), encoding="utf-8")


def load_frozen(path):
    receipt = json.loads((path / "freeze.json").read_text(encoding="utf-8"))
    bundle = path / "models.joblib"
    if (receipt.get("status") != "frozen" or receipt["files"] != protocol_hashes()
            or receipt["bundle_sha256"] != digest(bundle)
            or receipt["scikit_learn"] != sklearn.__version__):
        raise ValueError("Frozen model, source, or dependency verification failed")
    return receipt, joblib.load(bundle)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("features", type=Path)
    parser.add_argument("--pilot", type=Path, required=True)
    parser.add_argument("--manifest", type=Path)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--permutations", type=int, default=199)
    args = parser.parse_args()
    if args.permutations < 199:
        parser.error("At least 199 permutations are required")
    freeze(args.features, args.pilot, args.output, permutations=args.permutations,
           manifest=args.manifest)
