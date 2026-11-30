"""Page-level C error inventory from historical V3 diagnostics."""

import json
from collections import Counter, defaultdict
from pathlib import Path

from src.features.extract_canvas_features import read_jsonl, write_jsonl

ROOT = Path(__file__).resolve().parents[1]
AUDIT = ROOT / "diagnostics/v3_external"
HOME = ROOT / "v5"


def analyze():
    cases, summary = [], {}
    for cohort in ("sealed", "authored", "third_party"):
        pages = defaultdict(list)
        for row in read_jsonl(AUDIT / f"{cohort}_diagnostic_rows.jsonl"):
            pages[row["run_id"]].append(row)
        missed = Counter()
        positives = 0
        interaction_boundary = 0
        for run, canvases in pages.items():
            if canvases[0]["label"] != 1:
                continue
            positives += 1
            if any(row["C"] for row in canvases):
                continue
            family = canvases[0]["family_id"]
            missed[family] += 1
            # Arithmetic attribution of the unchanged rule, not a proposed threshold.
            best = max(sum(row["c_points"].values()) for row in canvases)
            near = any(sum(row["c_points"].values()) == 1 and row["c_points"]["interaction"] == -1
                       for row in canvases)
            interaction_boundary += near
            cases.append({"cohort": cohort, "run_id": run, "family_id": family,
                          "highest_c_score": best, "interaction_at_boundary": near,
                          "canvases": [{"identity": row["canvas"], "c_points": row["c_points"],
                                       "features": row["features"]} for row in canvases]})
        summary[cohort] = {"positive_runs": positives, "missed_runs": sum(missed.values()),
                           "missed_by_family": dict(missed),
                           "misses_with_interaction_at_score_boundary": interaction_boundary}
    write_jsonl(HOME / "c_false_negatives.jsonl", cases)
    (HOME / "c_analysis.json").write_text(json.dumps(summary, indent=2) + "\n", encoding="utf-8")
    print({key: (v["missed_runs"], v["positive_runs"], v["misses_with_interaction_at_score_boundary"])
           for key, v in summary.items()})


if __name__ == "__main__":
    analyze()
