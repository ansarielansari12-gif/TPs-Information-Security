"""Summarize a completed, blinded crawl review against its fixed sample."""

import argparse
import json
from collections import Counter
from pathlib import Path

from src.features.extract_canvas_features import read_jsonl
from src.evaluation.metrics import wilson


def audit(results, reviewed):
    expected = {row["run_id"]
                for row in json.loads((results / "manual_audit.json").read_text(encoding="utf-8"))}
    labels = json.loads(reviewed.read_text(encoding="utf-8"))
    ids = [row["run_id"] for row in labels]
    if len(ids) != len(set(ids)) or set(ids) != expected:
        raise ValueError("Review file must cover the fixed sample exactly")
    pages = {row["run_id"]: row for row in read_jsonl(results / "page_predictions.jsonl")}
    results_by_stratum = {}
    for flag in (0, 1):
        counts = Counter("unreviewed" if row["adjudicated_label"] is None else row["adjudicated_label"]
                         for row in labels
                         if pages[row["run_id"]]["D"] == flag)
        if set(counts) - {0, 1, "ambiguous", "unreviewed"}:
            raise ValueError("Adjudicated labels must be 0, 1, ambiguous, or null")
        resolved = counts[0] + counts[1]
        sample_size = counts.total()
        results_by_stratum[f"D_{flag}"] = {
            "sample_size": sample_size, "fingerprinting": counts[1], "benign": counts[0],
            "ambiguous": counts["ambiguous"], "unreviewed": counts["unreviewed"],
            "fingerprinting_fraction_among_resolved": counts[1] / resolved if resolved else None,
            "wilson_95_among_resolved_sample": wilson(counts[1], resolved),
        }
    return results_by_stratum


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("results", type=Path)
    parser.add_argument("reviewed_copy", type=Path)
    args = parser.parse_args()
    print(json.dumps(audit(args.results, args.reviewed_copy), indent=2))
