"""Convert metadata-only object-flow events to candidate research features."""

from collections import defaultdict
from pathlib import Path

from src.features.extract_canvas_features import read_jsonl, write_jsonl

SEND = {"fetch_invoked", "xhr_send_invoked", "beacon_queued"}


def features(events):
    canvases = defaultdict(lambda: defaultdict(list))
    for event in events:
        if event["schema_version"] != 3:
            raise ValueError("V5 requires schema 3")
        if event["event_type"] == "canvas_flow":
            key = tuple(event[name] for name in ("run_id", "frame_id", "document_id", "canvas_id"))
            canvases[key][event["flow_source_id"]].append(event)
    for key, sources in canvases.items():
        operations = {event["flow_operation"] for rows in sources.values() for event in rows}
        if any(rows[0]["flow_operation"] != "readback" for rows in sources.values()):
            raise ValueError("Flow observations must follow their source readback")
        yield {
            **dict(zip(("run_id", "frame_id", "document_id", "canvas_id"), key, strict=True)),
            "tracked_readbacks": len(sources),
            "digest_completed": "digest_completed" in operations,
            "digest_then_network_api": any(
                event["flow_operation"] in SEND and event["data_stage"] == "digest"
                for rows in sources.values() for event in rows
            ),
            "image_to_network_api": any(
                event["flow_operation"] in SEND and event["data_stage"] != "digest"
                for rows in sources.values() for event in rows
            ),
            "download_activation": "download_activation" in operations,
            "image_data_reused": "image_data_reused" in operations,
        }


if __name__ == "__main__":
    parent = Path(__file__).resolve().parent
    runs = sorted((parent / "pilot_evidence").glob("*.jsonl"))
    write_jsonl(parent / "pilot_features.jsonl",
                (row for path in runs for row in features(read_jsonl(path))))
