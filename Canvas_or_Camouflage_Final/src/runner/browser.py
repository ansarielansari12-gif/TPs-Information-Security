"""Browser capture shared by controlled, external and crawl runs."""

import hashlib
import json
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
MONITOR = ROOT / "src/instrumentation/monitor.js"
SYNTHETIC = "https://controlled.example.test/"


def monitor_hash():
    return hashlib.sha256(MONITOR.read_bytes()).hexdigest()


def require_pilot(path):
    evidence = json.loads(path.read_text(encoding="utf-8"))
    expected = {(name, "main") for name in ("p1", "p2", "p3", "p4")}
    expected |= {("p1", "same-origin"), ("p1", "cross-origin")}
    passed = {(row["scenario_id"], row["placement"]) for row in evidence
              if row.get("execution_success") and row.get("monitor_sha256") == monitor_hash()
              and (path.parent / row["raw_events_file"]).is_file()}
    if expected != passed:
        raise ValueError("Pilot manifest must cover all fixture placements with the current monitor")


async def observe(browser, run_id, output, *, html=None, local_root=None, url=None,
                  selector=None, ready=None, observation_ms=1500):
    context = await browser.new_context(service_workers="block", accept_downloads=False)
    frames, events, errors = {}, [], []
    success = False
    response_status = None
    url = url or SYNTHETIC

    def collect(source, raw):
        if not isinstance(raw, dict):
            return
        frame = source["frame"]
        frame_id = frames.setdefault(frame, f"f{len(frames) + 1}")
        document_id = raw.pop("realm")
        events.append({**raw, "schema_version": 1, "frame_id": frame_id,
                       "document_id": document_id, "run_id": run_id})

    async def serve(route):
        from urllib.parse import unquote, urlsplit
        address = route.request.url
        if html is not None and address == SYNTHETIC:
            await route.fulfill(content_type="text/html; charset=utf-8", body=html)
        elif local_root is not None and address.startswith(SYNTHETIC):
            relative = unquote(urlsplit(address).path).lstrip("/")
            path = (local_root / relative).resolve()
            if path.is_relative_to(local_root.resolve()) and path.is_file():
                await route.fulfill(path=path)
            else:
                await route.abort()
        else:
            await route.abort()

    try:
        if html is not None or local_root is not None:
            await context.route("**/*", serve)
        await context.expose_binding("__canvasStudyEmit", collect)
        await context.add_init_script(path=MONITOR)
        page = await context.new_page()
        page.on("pageerror", lambda error: errors.append(type(error).__name__))
        response = await page.goto(url, wait_until="domcontentloaded", timeout=20000)
        response_status = response.status if response else None
        if response and not response.ok:
            raise RuntimeError(f"HTTP status {response.status}")
        if selector:
            await page.locator(selector).click(timeout=7000)
        if ready:
            await page.wait_for_function(ready, timeout=7000)
        else:
            import asyncio
            await asyncio.sleep(observation_ms / 1000)
        for frame in page.frames:
            if not frame.is_detached():
                try:
                    await frame.evaluate("() => window.__canvasStudyEmit?.(null)")
                except Exception:
                    if not frame.is_detached():
                        raise
        success = not errors if html is not None else True
    except Exception as error:
        errors.append(type(error).__name__)
    finally:
        await context.close()
    events.sort(key=lambda item: (item["time_origin_ms"] + item["timestamp_ms"],
                                  item["frame_id"], item["document_id"], item["sequence"]))
    filename = f"{run_id}.jsonl"
    (output / filename).write_text("".join(json.dumps(item) + "\n" for item in events),
                                   encoding="utf-8")
    return {"run_id": run_id, "raw_events_file": filename, "execution_success": success,
            "errors": errors, "http_status": response_status, "browser_version": browser.version,
            "monitor_sha256": monitor_hash()}
