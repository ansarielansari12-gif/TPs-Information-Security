"""Collect V5 evidence without classifier inference, on development cohorts only."""

import argparse
import json
import sys
from contextlib import ExitStack
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from src.features.extract_canvas_features import extract, write_jsonl
from src.runner import local_chromium as chrome
from src.runner.browser import ROOT
from src.validation.freeze import digest
from third_party_external import pipeline as external
from v5.expanded_pilot import monitor_text
from v5.pilot import HOME, PRELUDE, serve

DATA = HOME / "development_v5"
CHROME = Path("C:/Program Files/Google/Chrome/Application/chrome.exe")
# Development fixtures have intentionally mixed sinks within both classes.
TASKS = (
    ("image_integrity", 0, "const b=await blob(); return (await digest(await b.arrayBuffer())).byteLength===32;"),
    ("annotation_mask", 0, "const p=image(); p.data[0]=variant; ctx.putImageData(p,0,0); return true;"),
    ("photo_submission", 0, "return await send(await blob());"),
    ("serialized_image_export", 0, "return await send(JSON.stringify(canvas.toDataURL()));"),
    ("render_comparison", 1, "drawProbe(); return (await digest(image().data)).byteLength===32;"),
    ("render_digest_submission", 1, "drawProbe(); return await send(await digest(image().data));"),
    ("custom_raster_checksum", 1, "drawProbe(); let h=1; for (const b of image().data) h=Math.imul(h^b,33); return Number.isInteger(h);"),
    ("copy_probe", 1, "drawProbe(); return (await digest(new Uint8Array(image().data))).byteLength===32;"),
)


def collect_authored(output, monitor):
    folder = ROOT / "independent_canvas_benchmark"
    sys.path.insert(0, str(folder))
    try:
        from validate import server, verify_inputs
    finally:
        sys.path.pop(0)
    manifest, labels = verify_inputs()
    with server() as (origin):
        def jobs():
            for row in manifest:
                family = row["family_id"]
                yield {"run_id": row["variant_id"].replace("/", "--"), "family_id": family,
                       "label": int(labels[family]["label"] == "fingerprinting"),
                       "mode": "click", "url": f"{origin}/{row['entry']}", "selector": "#run",
                       "ready": "window.benchmarkResult?.ok === true"}
        collect(output, monitor, jobs(), authored=True)


def collect_new(output, monitor):
    with serve() as (origin, pages):
        jobs = []
        for family, label, body in TASKS:
            for variant in range(3):
                for mode in ("auto", "click"):
                    rid = f"{family}-{variant}-{mode}"
                    script = (
                        PRELUDE + f"const variant={variant};"
                        "function drawProbe(){ctx.strokeStyle='#233c70';ctx.lineWidth=1.65;"
                        "ctx.beginPath();ctx.ellipse(16.3+variant,14.5,10.3,6.2,.4,0,7);ctx.stroke();}"
                        + "async function work(){if(variant!==1)drawProbe();" + body.replace("drawProbe(); ", "") + "}"
                        + "const run=()=>work().then(ok=>window.studyDone=ok);"
                        + ("run();" if mode == "auto" else "document.querySelector('button').onclick=run;"))
                    pages["/" + rid] = "<!doctype html><button>Run</button><script>" + script + "</script>"
                    jobs.append({"run_id": rid, "family_id": family, "label": label, "mode": mode,
                                 "url": origin + "/" + rid, "selector": "button" if mode == "click" else None,
                                 "ready": "window.studyDone === true"})
        collect(output, monitor, jobs)


def collect(output, monitor, jobs, authored=False):
    output.mkdir(exist_ok=False)
    records = []
    with ExitStack() as stack, patch.object(chrome, "MONITOR", monitor):
        temp = Path(stack.enter_context(TemporaryDirectory(dir=output.resolve())))
        version, driver = stack.enter_context(chrome.browser(CHROME, temp))
        if authored:
            wait = driver.wait
            driver.wait = lambda expr: wait(f"window.benchmarkReady && ({expr})"
                                            if "document.querySelector" in expr else expr)
        for job in jobs:
            row = {key: job[key] for key in ("run_id", "family_id", "label", "mode")}
            row["browser_version"] = version
            try:
                _, events = driver.capture(job["url"], row["run_id"],
                                           ready=job["ready"], selector=job["selector"])
                canvases = list(extract(events, row))
                if not canvases:
                    raise ValueError("No usable Canvas readback")
                row.update(eligible=True, canvases=len(canvases), events=f"events/{row['run_id']}.jsonl")
                write_jsonl(output / row["events"], events)
            except (OSError, RuntimeError, ValueError) as error:
                row.update(eligible=False, error=str(error)[:300])
            records.append(row)
    write_jsonl(output / "coverage.jsonl", records)
    print(f"{output.name}: {sum(r['eligible'] for r in records)}/{len(records)} usable runs", flush=True)


def run(cohort):
    models, _ = external.checked_frozen()
    DATA.mkdir(exist_ok=True)
    monitor = (DATA / "monitor.js").resolve()
    text = monitor_text()
    validation = json.loads((HOME / "expanded_evidence/summary.json").read_text())
    import hashlib
    if validation["monitor_sha256"] != hashlib.sha256(text.encode()).hexdigest():
        raise ValueError("The expanded pilot must validate the current monitor")
    if monitor.exists() and monitor.read_bytes() != text.encode():
        raise ValueError("Another monitor has been recorded in this collection")
    monitor.write_bytes(text.encode())
    if cohort == "third_party":
        # Preserve the old registered artifacts. The snapshot below belongs only to development V5.
        external.preflight()
        with patch.object(external, "checked_frozen", return_value=(models, monitor)):
            external.validate(DATA / cohort, CHROME)
    elif cohort == "authored":
        collect_authored(DATA / cohort, monitor)
    else:
        collect_new(DATA / cohort, monitor)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("cohort", choices=["authored", "third_party", "new"])
    run(parser.parse_args().cohort)
