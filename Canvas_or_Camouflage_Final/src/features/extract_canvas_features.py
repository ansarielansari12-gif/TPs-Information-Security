"""Derive one model row per canvas with an observed extraction."""

import argparse
import json
from collections import defaultdict
from math import log1p
from pathlib import Path

READBACK = {"toDataURL", "toBlob", "getImageData"}
TEXT = {"fillText", "strokeText"}
DRAW = TEXT | {"fillRect", "strokeRect", "drawImage", "clearRect", "putImageData",
               "fill", "stroke", "reset"}
METHOD = "readback_method"
INTERACTION = "recent_interaction_before_readback"
TIME = "log_time_to_first_readback"
DRAWING = ("text_present", "text_has_10_distinct_characters", "text_uses_2plus_colors")
GEOMETRY = ("log_extracted_area", "tiny_canvas_or_region", "lossy_output", "hidden_or_off_dom")
PUBLISHED = (METHOD, *DRAWING, *GEOMETRY[:3], "save_or_restore_present")
CORE = (METHOD, "repeated_same_canvas_readback", "same_render_extracted_twice",
        *GEOMETRY, *DRAWING, "save_or_restore_present", "draw_before_readback", INTERACTION)
FEATURE_RECORD_FIELDS = ("run_id", "frame_id", "document_id", "canvas_id",
                         "interaction_delta_ms", "features")
RAW_DERIVED_FIELDS = (set(CORE) - {INTERACTION}) | {
    TIME, "b1_canvas_minimum_size", "b1_direct_listener", "b1_extraction",
}


def read_jsonl(path):
    with path.open(encoding="utf-8") as handle:
        return [json.loads(line) for line in handle if line.strip()]


def write_jsonl(path, rows):
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8") as handle:
        for row in rows:
            handle.write(json.dumps(row, allow_nan=False) + "\n")


def feature_record(row):
    return {key: row[key] for key in FEATURE_RECORD_FIELDS}


def join_manifest(rows, manifest):
    """Attach labels for evaluation and grouping without persisting them with features."""
    runs = {}
    for run in manifest:
        if run["run_id"] in runs:
            raise ValueError(f"Duplicate manifest run: {run['run_id']}")
        runs[run["run_id"]] = run
    for row in rows:
        if (set(row) != set(FEATURE_RECORD_FIELDS)
                or set(row["features"]) != RAW_DERIVED_FIELDS):
            raise ValueError("Unexpected columns in persisted canvas features")
        run = runs.get(row["run_id"])
        if not run or not run.get("execution_success"):
            raise ValueError(f"Missing successful manifest entry: {row['run_id']}")
        yield {**run, **row}


def extract(events, metadata):
    canvases = defaultdict(list)
    interactions = defaultdict(list)
    for event in events:
        if event["schema_version"] != 1 or event["run_id"] != metadata["run_id"]:
            raise ValueError("Raw event version or run ID differs from manifest")
        frame_doc = (event["frame_id"], event["document_id"])
        if "canvas_id" in event:
            canvases[(*frame_doc, event["canvas_id"])].append(event)
        elif event["event_type"] in {"click", "pointerdown", "keydown"} and event["is_trusted"]:
            interactions[frame_doc].append(event)

    for (frame, doc, canvas), records in canvases.items():
        records.sort(key=lambda event: event["sequence"])
        completions = {event["readback_id"]: event for event in records
                       if event["event_type"] == "toBlobComplete"}
        reads = []
        for event in records:
            if event["event_type"] not in READBACK or not event.get("has_output", True):
                continue
            if event["event_type"] == "toBlob":
                completion = completions.get(event.get("readback_id"))
                if not completion or not completion["has_output"]:
                    continue
                event = {**event, "output_mime": completion["output_mime"]}
            reads.append(event)
        if not reads:
            continue
        first, last = reads[0], reads[-1]
        preceding = [event for event in records if event["sequence"] < last["sequence"]]
        text = [event for event in preceding if event["event_type"] in TEXT]
        colors = {event["current_color"] for event in text if event["current_color"] is not None}
        flags = {event["event_type"] for event in records}
        widths = [(event.get("read_width", event["canvas_width"]),
                   event.get("read_height", event["canvas_height"])) for event in reads]
        methods = {event["event_type"] for event in reads}
        same_render = any(
            (left["canvas_width"], left["canvas_height"]) == (right["canvas_width"], right["canvas_height"])
            and not any(left["sequence"] < event["sequence"] < right["sequence"]
                        and event["event_type"] in DRAW for event in records)
            for left, right in zip(reads, reads[1:])
        )
        deltas = [read["timestamp_ms"] - interaction["timestamp_ms"]
                  for read in reads for interaction in interactions[(frame, doc)]
                  if interaction["sequence"] < read["sequence"]]
        region = [event for event in reads if event["event_type"] == "getImageData"]
        features = {
            METHOD: next(iter(methods)) if len(methods) == 1 else "multiple",
            "repeated_same_canvas_readback": len(reads) > 1,
            "same_render_extracted_twice": same_render,
            "log_extracted_area": log1p(max(w * h for w, h in widths)),
            "tiny_canvas_or_region": any(min(w, h) < 16 for w, h in widths),
            "lossy_output": any(event.get("output_mime") in {"image/jpeg", "image/webp"}
                                for event in reads),
            "hidden_or_off_dom": any(not event["canvas_visible"] or not event["canvas_in_dom"]
                                    for event in reads),
            "text_present": bool(text),
            "text_has_10_distinct_characters": any((event["distinct_character_count"] or 0) >= 10
                                                   for event in text),
            "text_uses_2plus_colors": len(colors) >= 2,
            "save_or_restore_present": bool(flags & {"save", "restore"}),
            "draw_before_readback": any(event["event_type"] in DRAW for event in preceding),
            "b1_canvas_minimum_size": all(min(event["canvas_width"], event["canvas_height"]) >= 16
                                          for event in reads),
            "b1_direct_listener": "addEventListener" in flags,
            "b1_extraction": "toDataURL" in methods or (
                len(region) == 1 and min(region[0]["read_width"], region[0]["read_height"]) >= 16),
            TIME: log1p(first["timestamp_ms"]),
        }
        yield {**metadata, "frame_id": frame, "document_id": doc, "canvas_id": canvas,
               "interaction_delta_ms": min(deltas, default=None), "features": features}


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("manifest", type=Path)
    parser.add_argument("output", type=Path)
    args = parser.parse_args()
    manifest = read_jsonl(args.manifest)
    write_jsonl(args.output, (feature_record(row) for run in manifest if run["execution_success"]
                              for row in extract(read_jsonl(args.manifest.parent / run["raw_events_file"]), run)))
