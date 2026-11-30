"""Run local fixtures in Chromium with and without instrumentation."""

import argparse
import asyncio
import json
import uuid
from pathlib import Path

from src.runner.browser import monitor_hash

ROOT = Path(__file__).resolve().parents[2]
FIXTURES = ROOT / "scenarios" / "pilot"
MONITOR = ROOT / "src" / "instrumentation" / "monitor.js"
HOME = "https://pilot.example.test"
OTHER = "https://frame.other.test"
CASES = {
    "p1": ("benign", False, {"jpeg": True}),
    "p2": ("fingerprinting", False, {"png": True, "repeat": True}),
    "p3": ("benign", True, {"png": True, "returnsUndefined": True}),
    "p4": ("fingerprinting", True, {"width": 120, "height": 32, "imageData": True}),
}
EXTRACTION = {"toDataURL", "toBlob", "getImageData"}


def check(condition, message):
    if not condition:
        raise AssertionError(message)


async def execute(browser, scenario, instrumented, placement, run_id):
    context = await browser.new_context(service_workers="block")
    events, frames, errors = [], {}, []

    def collect(source, event):
        if event is None:
            return
        frame = source["frame"]
        frame_id = frames.setdefault(frame, f"f{len(frames) + 1}")
        document_id = event.pop("realm")
        events.append({
            "schema_version": 1, "run_id": run_id,
            "frame_id": frame_id, "document_id": document_id, **event,
        })

    fixture_url = (OTHER if placement == "cross-origin" else HOME) + f"/{scenario}"
    shell_url = HOME + "/host"

    async def route(request):
        if request.request.url == fixture_url:
            await request.fulfill(content_type="text/html; charset=utf-8",
                                  body=(FIXTURES / f"{scenario}.html").read_text(encoding="utf-8"))
        elif placement != "main" and request.request.url == shell_url:
            await request.fulfill(
                content_type="text/html",
                body=f'<canvas></canvas><script>document.querySelector("canvas").getContext("2d")'
                     f'.fillRect(0, 0, 1, 1)</script><iframe src="{fixture_url}"></iframe>',
            )
        else:
            await request.abort()

    try:
        await context.route("**/*", route)
        if instrumented:
            await context.expose_binding("__canvasStudyEmit", collect)
            await context.add_init_script(path=MONITOR)
        page = await context.new_page()
        page.on("pageerror", lambda error: errors.append(str(error)))
        await page.goto(fixture_url if placement == "main" else shell_url)
        frame = page.main_frame if placement == "main" else page.frame(url=fixture_url)
        check(frame is not None, "Expected fixture frame is missing")
        if CASES[scenario][1]:
            await frame.locator("#action").click()
        await frame.wait_for_function("window.pilotResult !== undefined")
        result = await frame.evaluate("window.pilotResult")
        if instrumented:
            # Acknowledge a binding call from each live document before closing it.
            await asyncio.gather(*(item.evaluate(
                "() => window.__canvasStudyEmit(null)") for item in page.frames))
        check(not errors, f"Unexpected page errors: {errors}")
    finally:
        await context.close()

    return result, sorted(events, key=lambda event: (
        event["time_origin_ms"] + event["timestamp_ms"], event["frame_id"],
        event["document_id"], event["sequence"],
    ))


def accept(scenario, placement, events, *, main_origin=HOME, cross_origin=OTHER):
    extraction = [record for record in events if record["event_type"] in EXTRACTION]
    expected = {
        "p1": ["toDataURL"], "p2": ["toDataURL", "toDataURL"],
        "p3": ["toBlob"], "p4": ["getImageData"],
    }
    check([item["event_type"] for item in extraction] == expected[scenario], "Incorrect readbacks")
    first = extraction[0]
    key = ("frame_id", "document_id", "canvas_id")
    identity = tuple(first[name] for name in key)
    check(all(tuple(item[name] for name in key) == identity for item in extraction),
          "Repeated readbacks use different identities")
    check(first["main_frame"] == (placement == "main"), "Incorrect frame role")
    check(first["frame_origin"] == (cross_origin if placement == "cross-origin" else main_origin),
          "Incorrect frame origin")
    host = [event for event in events if event["main_frame"]]
    if placement != "main":
        check(host and all(event["frame_id"] != first["frame_id"] for event in host),
              "Host and iframe share a frame ID")
    by_document = {}
    for item in events:
        prior = by_document.get(item["document_id"], (0, 0))
        check(item["sequence"] == prior[0] + 1 and item["timestamp_ms"] >= prior[1],
              "Missing or unordered document events")
        by_document[item["document_id"]] = item["sequence"], item["timestamp_ms"]
    check(first["canvas_in_dom"] == (scenario != "p2"), "Incorrect DOM state")
    check(first["canvas_visible"] == (scenario in {"p1", "p4"}), "Incorrect visibility")
    before = [event for event in events if event["document_id"] == first["document_id"]
              and event["sequence"] < first["sequence"]]
    canvas_events = [event for event in before if event.get("canvas_id") == first["canvas_id"]]
    drawn = {event["event_type"] for event in canvas_events}
    clicked = any(event["event_type"] == "click" and event["is_trusted"] for event in before)
    check(clicked == CASES[scenario][1], "Incorrect pre-readback interaction")
    if scenario == "p1":
        check({"save", "translate", "fillRect", "restore"} <= drawn, "Missing draw/state events")
        other_canvases = {event["canvas_id"] for event in before if event["event_type"] == "fillRect"}
        check(len(other_canvases) == 2, "Two canvases share an ID or lost a draw event")
        check(first["output_mime"] == "image/jpeg", "Wrong JPEG MIME")
    elif scenario == "p2":
        draws = [event for event in canvas_events if event["event_type"] in {"fillText", "strokeText"}]
        check([event["current_color"] for event in draws] == ["#123456", "#654321"],
              "Wrong text colors")
        check(all(event["text_length"] == 12 and event["distinct_character_count"] == 12
                  and event["contains_non_ascii"] and event["current_font"] == "16px Arial"
                  for event in draws), "Wrong text metadata")
    elif scenario == "p3":
        check(first["requested_mime"] == "image/png" and "fillRect" in drawn,
              "Incorrect Blob request or draw attribution")
        completed = [item for item in events if item["event_type"] == "toBlobComplete"]
        check(len(completed) == 1 and completed[0]["readback_id"] == first["readback_id"]
              and completed[0]["canvas_id"] == first["canvas_id"]
              and completed[0]["sequence"] > first["sequence"]
              and completed[0]["output_mime"] == "image/png" and completed[0]["has_output"],
              "Incorrect Blob completion")
    else:
        check(tuple(first[name] for name in ("sx", "sy", "sw", "sh", "read_area"))
              == (2, 3, 120, 32, 3840), "Incorrect region metadata")
        check("fillText" in drawn, "Missing draw before region readback")


async def main(args):
    from playwright.async_api import async_playwright

    output = args.output / uuid.uuid4().hex
    output.mkdir(parents=True)
    async with async_playwright() as playwright:
        browser = await playwright.chromium.launch(channel=args.channel)
        manifest = []
        try:
            for repetition in range(1, args.repetitions + 1):
                for scenario, (label, click, expected) in CASES.items():
                    placements = ("main", "same-origin", "cross-origin") if scenario == "p1" else ("main",)
                    for placement in placements:
                        run_id = f"{output.name}-{scenario}-{placement}-{repetition}"
                        baseline, _ = await execute(browser, scenario, False, placement, run_id)
                        result, events = await execute(browser, scenario, True, placement, run_id)
                        check(result == baseline == expected, "Unexpected behavior with monitor on/off")
                        accept(scenario, placement, events)
                        log = output / f"{run_id}.jsonl"
                        log.write_text("".join(json.dumps(event) + "\n" for event in events),
                                       encoding="utf-8")
                        manifest.append({
                            "run_id": run_id, "scenario_id": scenario,
                            "ground_truth": label, "split": "pilot", "placement": placement,
                            "repetition": repetition, "interaction_required": click,
                            "interaction_protocol": "click #action" if click else None,
                            "browser_version": browser.version, "execution_success": True,
                            "monitor_sha256": monitor_hash(),
                            "raw_events_file": log.name,
                        })
        finally:
            await browser.close()
    (output / "manifest.json").write_text(json.dumps(manifest, indent=2), encoding="utf-8")
    print(f"Passed {len(manifest)} instrumented pilot runs and their paired controls in {output}")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--channel", choices=("chrome", "msedge"))
    parser.add_argument("--output", type=Path, default=ROOT / "data" / "raw_events" / "pilot")
    parser.add_argument("--repetitions", type=int, default=3)
    options = parser.parse_args()
    if options.repetitions < 1:
        parser.error("--repetitions must be positive")
    asyncio.run(main(options))
