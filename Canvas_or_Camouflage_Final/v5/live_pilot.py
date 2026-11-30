"""Passive V5 deployment pilot. Outputs alert prevalence, without accuracy labels."""

import argparse
import asyncio
import json
from datetime import datetime, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
from time import perf_counter
from unittest.mock import patch
from urllib.parse import urlsplit

from src.features.extract_canvas_features import extract, read_jsonl, write_jsonl
from v5 import live_observer as observer
from v5.collect import CHROME, DATA
from v5.confirm import frozen
from v5.develop import read_pages


async def crawl(targets, output, *, observation_ms=2500, controls=False):
    from playwright.async_api import async_playwright

    lock = frozen()
    if lock["primary"] != "flow_rule" or lock["threshold"] != 2:
        raise ValueError("Unexpected frozen detector")
    hosts = [(urlsplit(target["url"]).hostname, target.get("selector")) for target in targets]
    if not controls and (len(hosts) != len(set(hosts)) or not all(host for host, _ in hosts) or any(
        urlsplit(t["url"]).scheme != "https" or urlsplit(t["url"]).username
        or urlsplit(t["url"]).query or urlsplit(t["url"]).fragment for t in targets)
    ):
        raise ValueError("Expected distinct HTTPS targets without credentials, query or fragment")
    output.mkdir(parents=True, exist_ok=False)
    write_jsonl(output / "targets.jsonl", targets)
    records = []
    async with async_playwright() as playwright:
        launch = {"executable_path": str(CHROME)} if CHROME.is_file() else {}
        browser = await playwright.chromium.launch(**launch)
        with patch.object(observer, "MONITOR", (DATA / "monitor.js").resolve()):
            for index, target in enumerate(targets, 1):
                run_id = f"live-{index:03}"
                started = datetime.now(timezone.utc).isoformat()
                timer = perf_counter()
                local = {}
                if controls:
                    local = {"local_root": observer.ROOT / "v5/final_validation/independent_subset/sources"
                             / target["library"], "ready": "window.done === true"}
                result = await observer.observe(browser, run_id, output, url=target["url"],
                                                observation_ms=observation_ms, diagnostics=True,
                                                selector=target.get("selector"), **local)
                elapsed = round((perf_counter() - timer) * 1000, 1)
                raw = output / result["raw_events_file"]
                events = read_jsonl(raw)
                # Origins are sufficient for deployment review. Strip any captured URL paths.
                for event in events:
                    for key in list(event):
                        if "url" in key.lower() and isinstance(event[key], str):
                            parts = urlsplit(event[key])
                            event[key] = (parts.scheme + "://" + parts.hostname
                                          if parts.scheme in {"http", "https"} and parts.hostname
                                          else None)
                write_jsonl(raw, events)
                meta = {"run_id": run_id, "family_id": run_id,
                        "mode": "click" if target.get("selector") else "auto",
                        "label": None, "events": raw.name}
                canvases = list(extract(events, meta)) if result["execution_success"] else []
                row = result | target | {"visited_utc": started, "duration_ms": elapsed,
                                         "events": len(events), "readback_canvases": len(canvases),
                                         "decisions": None, "mode": meta["mode"],
                                         "observation_ms": observation_ms}
                if canvases:
                    with TemporaryDirectory() as temp:
                        cohort = Path(temp) / "live"
                        cohort.mkdir()
                        write_jsonl(cohort / "coverage.jsonl", [meta | {"eligible": True}])
                        write_jsonl(cohort / raw.name, events)
                        scored, _ = read_pages(Path(temp), ("live",))
                    page = scored[0]
                    row["decisions"] = {k: page[k] for k in ("B1", "B2", "C")}
                    row["decisions"]["V5"] = int(page["flow_rule"] >= 2)
                    row["flow_evidence"] = {k: v for k, v in page["features"].items() if k.startswith("f_")}
                row["observation_status"] = ("failed" if not result["execution_success"] else
                                             "readback_observed" if canvases else "no_readback_observed")
                records.append(row)
                with (output / "visits.jsonl").open("a", encoding="utf-8") as stream:
                    print(json.dumps(row), file=stream)
        await browser.close()
    summary = {"planned": len(targets), "attempted": len(records),
               "successful": sum(r["execution_success"] for r in records),
               "readback_observed": sum(bool(r["readback_canvases"]) for r in records),
               "alerts": {k: sum((r["decisions"] or {}).get(k, 0) for r in records)
                          for k in ("B1", "B2", "C", "V5")}}
    (output / "summary.json").write_text(json.dumps(summary, indent=2), encoding="utf-8")
    print(summary)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("targets", type=Path)
    parser.add_argument("output", type=Path)
    parser.add_argument("--observation-ms", type=int, default=2500)
    parser.add_argument("--controls", action="store_true")
    args = parser.parse_args()
    if not 0 <= args.observation_ms <= 30000:
        parser.error("--observation-ms must be between 0 and 30000")
    if args.controls:
        targets = [{"url": f"{observer.SYNTHETIC}index.html?mode={mode}", "library": library,
                    "selector": "#run" if mode == "click" else None}
                   for library in ("stackblur-canvas", "get-browser-fingerprint")
                   for mode in ("auto", "click")]
    else:
        targets = json.loads(args.targets.read_text(encoding="utf-8-sig"))
    asyncio.run(crawl(targets, args.output, observation_ms=args.observation_ms, controls=args.controls))
