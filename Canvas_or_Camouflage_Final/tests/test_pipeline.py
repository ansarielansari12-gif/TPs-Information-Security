import hashlib
import json
import tempfile
import unittest
from collections import Counter
from pathlib import Path
from unittest.mock import patch

from src.detectors.logistic import FEATURE_SETS, matrix
from src.detectors.rules import b1, b2
from src.evaluation.evaluate import aggregate, evaluate, predict
from src.evaluation.metrics import adjusted_precision, cluster_intervals, metrics, wilson
from src.features.extract_canvas_features import CORE, extract, feature_record, join_manifest
from src.runner.browser import monitor_hash
from src.runner.controlled_runner import FIXTURE, ROOT, render_page, variants
from src.validation.audits import audit
from src.validation.freeze import check_controlled, freeze, load_frozen
from src.validation.lofo import groups, nested, splits


def event(kind, number, canvas="c1", **extra):
    info = {"schema_version": 1, "run_id": "test", "frame_id": "f1",
            "document_id": "d1", "sequence": number, "timestamp_ms": number * 10,
            "event_type": kind}
    if canvas is not None:
        info.update(canvas_id=canvas, canvas_width=64, canvas_height=32)
    return info | extra


def canvas_rows():
    return list(extract([
        event("click", 1, None, is_trusted=True),
        event("fillText", 2, distinct_character_count=10, current_color="#000"),
        event("fillRect", 3, "c2"),
        event("getImageData", 4, read_width=16, read_height=16,
              canvas_in_dom=True, canvas_visible=True),
        event("getImageData", 5, read_width=8, read_height=16,
              canvas_in_dom=True, canvas_visible=True),
        event("toDataURL", 6, "c2", frame_id="f2", document_id="d2", output_mime="image/png",
              has_output=True, canvas_in_dom=False, canvas_visible=False),
    ], {"run_id": "test"}))


def fake_development():
    """Synthetic feature rows exercise ML wiring and have no empirical meaning."""
    base = canvas_rows()[0]
    for variant in variants():
        if variant["split"] == "development":
            yield {**base, **variant, "execution_success": True,
                   "monitor_sha256": monitor_hash(), "browser_version": "fixture",
                   "page_sha256": fixture_hash(variant),
                   "features": {**base["features"],
                                "draw_before_readback": bool(variant["label"]),
                                "lossy_output": variant["variant_id"] % 2 == 0}}


def fixture_hash(variant):
    return hashlib.sha256(render_page(variant, FIXTURE.read_text(encoding="utf-8"))
                          .encode("utf-8")).hexdigest()


class PipelineTests(unittest.TestCase):
    def test_catalog_is_deterministic_and_complete(self):
        rows = list(variants())
        self.assertEqual(rows, list(variants()))
        self.assertEqual(len({item["seed"] for item in rows}), 192)
        self.assertEqual(len({item["run_id"] for item in rows}), 192)
        self.assertEqual(Counter(row["split"] for row in rows), {"development": 128, "sealed": 64})
        family_counts = Counter(row["family_id"] for row in rows)
        self.assertEqual(len(family_counts), 24)
        self.assertEqual(set(family_counts.values()), {8})
        self.assertEqual(Counter(row["family_id"] for row in rows if row["interaction_required"]),
                         {family: 4 for family in family_counts})
        stored = json.loads((ROOT / "metadata/variants.json").read_text(encoding="utf-8"))
        self.assertEqual(stored, rows)
        inventory = json.loads((ROOT / "scenarios/pages/inventory.json").read_text(encoding="utf-8"))
        self.assertEqual([item["run_id"] for item in inventory], [row["run_id"] for row in rows])
        for entry, row in zip(inventory, rows, strict=True):
            page = (ROOT / "scenarios/pages" / entry["page"]).read_bytes()
            self.assertEqual(hashlib.sha256(page).hexdigest(), entry["sha256"])
            self.assertEqual(entry["sha256"], fixture_hash(row))

    def test_manifest_join_and_blob_completion(self):
        manifest = {"run_id": "test", "family_id": "F01", "label": 1, "execution_success": True}
        request = event("toBlob", 1, readback_id=10, requested_mime="image/webp",
                        canvas_in_dom=True, canvas_visible=True)
        completion = event("toBlobComplete", 2, readback_id=10, has_output=True,
                           output_mime="image/png")
        self.assertEqual(list(extract([request], manifest)), [])
        row = feature_record(next(extract([request, completion], manifest)))
        self.assertFalse(row["features"]["lossy_output"])
        self.assertNotIn("family_id", row)
        self.assertNotIn("label", row)
        self.assertEqual(next(join_manifest([row], [manifest]))["label"], 1)
        with self.assertRaises(ValueError):
            list(join_manifest([row | {"label": 1}], [manifest]))

    def test_per_canvas_attribution_and_heuristic_edges(self):
        same, other = canvas_rows()
        self.assertEqual(len(CORE), 13)
        self.assertEqual(same["interaction_delta_ms"], 30)
        self.assertIsNone(other["interaction_delta_ms"])
        self.assertTrue(same["features"]["same_render_extracted_twice"])
        self.assertTrue(same["features"]["tiny_canvas_or_region"])
        self.assertFalse(other["features"]["draw_before_readback"])
        self.assertFalse(b1(same["features"]))  # requires a single region read
        self.assertTrue(b2(same["features"]))  # B2 dimensions are bitmap dimensions
        alternate = {**same["features"], "b1_extraction": True}
        self.assertTrue(b1(alternate))  # 10 characters suffice with one color
        self.assertFalse(b1({**alternate, "b1_direct_listener": True}))
        self.assertFalse(b2({**alternate, "lossy_output": True}))
        self.assertEqual(list(extract([event("fillRect", 1)], {"run_id": "test"})), [])

    def test_leakage_and_family_disjointness(self):
        rows = list(fake_development())
        check_controlled(rows, "development")
        self.assertEqual(len(groups(rows)), 16)
        for train, test in splits(rows):
            self.assertTrue({rows[i]["family_id"] for i in train}.isdisjoint(
                {rows[i]["family_id"] for i in test}))
            self.assertEqual(len(test), 8)
        for field in ("run_id", "family_id", "seed", "label", "interaction_delta_ms"):
            with self.assertRaises(ValueError):
                matrix(rows, (field,), 500)
        with self.assertRaises(ValueError):
            groups([rows[0] | {"split": "sealed"}])
        with self.assertRaises(ValueError):
            check_controlled(rows[:-1], "development")

    def test_model_path_audits_and_freeze_integrity(self):
        from src.features.extract_canvas_features import write_jsonl

        rows = list(fake_development())
        # Reduce the candidate grid for this integration test only.
        with (patch("src.validation.lofo.C_GRID", (1,)),
              patch("src.validation.lofo.WINDOWS", (500,)),
              patch("src.validation.freeze.require_pilot")):
            sample = [row for row in rows if row["family_id"] in
                      {"B01", "B02", "B03", "F01", "F02", "F03"}]
            self.assertEqual(len(nested(sample, CORE)[0]), 48)
            self.assertEqual(len(audit(sample, 1)["permutation_balanced_accuracy"]), 1)
            with tempfile.TemporaryDirectory() as temporary:
                root = Path(temporary)
                pilot = root / "pilot.json"
                pilot.write_text("[]", encoding="utf-8")
                features = root / "features.jsonl"
                write_jsonl(features, map(feature_record, rows))
                write_jsonl(root / "manifest.jsonl", rows)
                output = root / "freeze"
                # Full collection and pilot checking belong to the browser acceptance tests.
                with patch("src.validation.audits.audit", return_value={}):
                    freeze(features, pilot, output, permutations=1)
                receipt, models = load_frozen(output)
                self.assertEqual(set(models), set(FEATURE_SETS))
                predictions = predict(rows, receipt, models)
                self.assertEqual(len(predictions), 128)
                self.assertTrue(all(row["A"] == 1 and row["Dummy"] == 0 for row in predictions))
                self.assertEqual(len(aggregate(predictions, ("A", "D"))), 128)
                sealed = []
                for variant in variants():
                    if variant["split"] != "sealed":
                        continue
                    run_id = variant["run_id"]
                    filename = f"{run_id}.jsonl"
                    sealed.append({**variant, "execution_success": True, "browser_version": "fixture",
                                   "raw_events_file": filename, "monitor_sha256": monitor_hash(),
                                   "page_sha256": fixture_hash(variant)})
                    write_jsonl(root / filename, [
                        event("toDataURL", 1, run_id=run_id, output_mime="image/png",
                              has_output=True, canvas_in_dom=True, canvas_visible=True),
                    ])
                manifest = root / "sealed.jsonl"
                write_jsonl(manifest, sealed)
                evaluate("sealed", manifest, output, root / "evaluation")
                from src.features.extract_canvas_features import read_jsonl
                self.assertEqual(len(read_jsonl(root / "evaluation/canvas_predictions.jsonl")), 64)
                (output / "models.joblib").write_bytes(b"altered")
                with self.assertRaises(ValueError):
                    load_frozen(output)

    def test_grouped_intervals_keep_paired_predictions(self):
        rows = [{"family_id": str(label), "label": label, "D": label, "D0": label}
                for label in (0, 1) for _ in range(6)]
        intervals = cluster_intervals(rows, ("D", "D0"), draws=10)
        self.assertEqual(intervals["D_minus_D0"]["balanced_accuracy"], [0.0, 0.0])
        self.assertEqual(intervals["D"]["recall"], [1.0, 1.0])
        self.assertIsNone(wilson(0, 0))
        self.assertLess(wilson(2, 2)[0], 0.5)

    def test_page_or_and_base_rate_metrics(self):
        result = metrics([0, 0, 1, 1], [1, 0, 1, 0])
        self.assertEqual((result["fp"], result["tn"], result["tp"], result["fn"]), (1, 1, 1, 1))
        self.assertAlmostEqual(adjusted_precision(result)["0.01"], 0.01)
        cases = [{"run_id": "page", "family_id": "family", "label": label, "D": label}
                 for label in (0, 1)]
        self.assertEqual(aggregate(cases, ("D",))[0]["D"], 1)


if __name__ == "__main__":
    unittest.main()
