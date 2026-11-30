"""Run trusted local fixtures in desktop Chrome when Playwright is unavailable."""

import argparse
import hashlib
import json
import subprocess
import threading
import time
from contextlib import ExitStack, contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from tempfile import TemporaryDirectory
from urllib.request import urlopen
from uuid import uuid4

import websocket

from src.features.extract_canvas_features import write_jsonl
from src.runner.browser import MONITOR, ROOT, monitor_hash, require_pilot
from src.runner.controlled_runner import FIXTURE, render_page, variants


@contextmanager
def serve():
    pages = {}

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            page = pages.get(self.path)
            if page is None:
                self.send_error(404)
                return
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.end_headers()
            self.wfile.write(page.encode("utf-8"))

        def log_message(self, *_):
            pass

    class FixtureServer(ThreadingHTTPServer):
        def handle_error(self, request, client_address):
            import sys
            if not isinstance(sys.exception(), (ConnectionResetError, BrokenPipeError)):
                super().handle_error(request, client_address)

    with FixtureServer(("127.0.0.1", 0), Handler) as server:
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            yield f"http://127.0.0.1:{server.server_port}", pages
        finally:
            server.shutdown()
            thread.join()


class CDP:
    def __init__(self, socket):
        self.socket = socket
        self.counter = 0
        self.messages = []

    def call(self, method, **params):
        self.counter += 1
        self.socket.send(json.dumps({"id": self.counter, "method": method, "params": params}))
        while True:
            message = json.loads(self.socket.recv())
            if message.get("id") == self.counter:
                if "error" in message:
                    raise RuntimeError(message["error"])
                return message.get("result", {})
            self.messages.append(message)

    def evaluate(self, expression):
        result = self.call("Runtime.evaluate", expression=expression, returnByValue=True)
        if "exceptionDetails" in result:
            raise RuntimeError(result["exceptionDetails"])
        return result["result"].get("value")

    def wait(self, expression):
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline:
            if value := self.evaluate(expression):
                return value
            time.sleep(0.015)
        raise TimeoutError(expression)

    def capture(self, url, run_id, *, ready, selector=None, instrumented=True):
        self.messages.clear()
        self.call("Runtime.enable")
        self.call("Page.enable")
        script = None
        if instrumented:
            self.call("Runtime.addBinding", name="__canvasLocalBinding")
            shim = ("globalThis.__canvasStudyEmit = async event => "
                    "globalThis.__canvasLocalBinding(JSON.stringify(event));\n")
            script = self.call("Page.addScriptToEvaluateOnNewDocument",
                               source=shim + MONITOR.read_text(encoding="utf-8"))["identifier"]
        try:
            self.call("Page.navigate", url=url)
            self.wait(f"location.href === {json.dumps(url)} && document.readyState !== 'loading'")
            if selector:
                bounds = self.wait(f"""(() => {{
                  const button = document.querySelector({json.dumps(selector)});
                  if (!button) return null;
                  const rect = button.getBoundingClientRect();
                  return [rect.x + rect.width / 2, rect.y + rect.height / 2];
                }})()""")
                x, y = bounds
                self.call("Input.dispatchMouseEvent", type="mouseMoved", x=x, y=y)
                for kind in ("mousePressed", "mouseReleased"):
                    self.call("Input.dispatchMouseEvent", type=kind, x=x, y=y, button="left", clickCount=1)
            result = self.wait(ready)
            self.evaluate("true")
            syntax_errors = [message for message in self.messages
                             if message.get("method") == "Runtime.exceptionThrown"]
            if syntax_errors:
                raise RuntimeError(syntax_errors[0])
        finally:
            if script is not None:
                self.call("Page.removeScriptToEvaluateOnNewDocument", identifier=script)
        contexts = {}
        events = []
        for message in self.messages:
            method = message.get("method")
            params = message.get("params", {})
            if method == "Runtime.executionContextCreated":
                context = params["context"]
                contexts[context["id"]] = context.get("auxData", {}).get("frameId")
            elif method == "Runtime.bindingCalled" and params["name"] == "__canvasLocalBinding":
                record = json.loads(params["payload"])
                frame = contexts.get(params["executionContextId"])
                if not frame:
                    raise ValueError("Missing frame for binding event")
                document = record.pop("realm")
                events.append({**record, "run_id": run_id, "schema_version": 1,
                               "frame_id": frame, "document_id": document})
        events.sort(key=lambda event: (event["time_origin_ms"] + event["timestamp_ms"],
                                       event["frame_id"], event["document_id"], event["sequence"]))
        return result, events


@contextmanager
def browser(executable, profile):
    flags = ["--headless", "--no-sandbox", "--disable-gpu", "--disable-background-networking",
             "--disable-component-update", "--disable-extensions", "--no-first-run",
             "--host-resolver-rules=MAP * ~NOTFOUND, EXCLUDE 127.0.0.1",
             "--remote-debugging-port=0", f"--user-data-dir={profile}", "about:blank"]
    with subprocess.Popen([str(executable), *flags], stdout=subprocess.DEVNULL,
                          stderr=subprocess.DEVNULL) as process:
        try:
            port_file = profile / "DevToolsActivePort"
            deadline = time.monotonic() + 15
            while not port_file.exists():
                if process.poll() is not None or time.monotonic() > deadline:
                    raise RuntimeError("Chrome did not start its local DevTools endpoint")
                time.sleep(.05)
            port = int(port_file.read_text().splitlines()[0])
            base = f"http://127.0.0.1:{port}"
            with urlopen(base + "/json/version", timeout=5) as stream:
                version = json.load(stream)["Browser"].split("/", 1)[1]
            with urlopen(base + "/json/list", timeout=5) as stream:
                target = next(item for item in json.load(stream) if item["type"] == "page")
            socket = websocket.create_connection(target["webSocketDebuggerUrl"], timeout=10, suppress_origin=True)
            try:
                yield version, CDP(socket)
            finally:
                socket.close()
        finally:
            process.terminate()
            process.wait(timeout=10)


def pilot(cdp, version, output, address, pages, other_address, other_pages):
    from src.runner.pilot import CASES, accept

    manifest = []
    for repeat in range(1, 4):
        for scenario, (_, interaction, expected) in CASES.items():
            placements = ("main", "same-origin", "cross-origin") if scenario == "p1" else ("main",)
            fixture = (ROOT / f"scenarios/pilot/{scenario}.html").read_text(encoding="utf-8")
            for placement in placements:
                token = uuid4().hex
                frame_path = f"/frame-{token}"
                origin, host = (other_address, other_pages) if placement == "cross-origin" else (address, pages)
                host[frame_path] = fixture
                url = origin + frame_path
                ready = "window.pilotResult"
                if placement != "main":
                    host[frame_path] += "<script>window.parent.postMessage(window.pilotResult, '*');</script>"
                    pages[f"/host-{token}"] = (
                        "<script>addEventListener('message', e => window.pilotResult = e.data)</script>"
                        '<canvas></canvas><script>document.querySelector("canvas").getContext("2d")'
                        f'.fillRect(0,0,1,1)</script><iframe src="{url}"></iframe>'
                    )
                    url = address + f"/host-{token}"
                run_id = f"{scenario}-{placement}-{repeat}"
                args = {"ready": ready, "selector": "#action" if interaction else None}
                control, _ = cdp.capture(url, run_id, instrumented=False, **args)
                result, events = cdp.capture(url, run_id, **args)
                if control != expected or result != expected:
                    raise AssertionError(f"Browser return values differ across pilot controls: {run_id}")
                accept(scenario, placement, events, main_origin=address, cross_origin=other_address)
                filename = f"{run_id}.jsonl"
                write_jsonl(output / filename, events)
                manifest.append({"run_id": run_id, "scenario_id": scenario, "placement": placement,
                                 "execution_success": True, "monitor_sha256": monitor_hash(),
                                 "browser_version": version, "raw_events_file": filename,
                                 "backend": "local-chromium-cdp"})
    (output / "manifest.json").write_text(json.dumps(manifest, indent=2) + "\n", encoding="utf-8")


def controlled(cdp, version, output, address, pages, split):
    fixture = FIXTURE.read_text(encoding="utf-8")
    manifest = []
    for row in variants():
        if row["split"] != split:
            continue
        run_id = row["run_id"]
        page = render_page(row, fixture)
        pages[f"/{run_id}"] = page
        _, events = cdp.capture(address + f"/{run_id}", run_id, ready="window.studyDone === true",
                                selector="#action" if row["interaction_required"] else None)
        filename = f"{run_id}.jsonl"
        write_jsonl(output / filename, events)
        manifest.append({**row, "page_sha256": hashlib.sha256(page.encode()).hexdigest(),
                         "monitor_sha256": monitor_hash(), "browser_version": version,
                         "backend": "local-chromium-cdp", "execution_success": True,
                         "raw_events_file": filename})
    write_jsonl(output / "manifest.jsonl", manifest)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("mode", choices=["pilot", "development", "sealed"])
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--pilot", type=Path)
    parser.add_argument("--freeze", type=Path)
    parser.add_argument("--chrome", type=Path,
                        default=Path("C:/Program Files/Google/Chrome/Application/chrome.exe"))
    args = parser.parse_args()
    if args.mode != "pilot":
        if not args.pilot:
            parser.error("Controlled capture requires --pilot")
        require_pilot(args.pilot)
    receipt = None
    if args.mode == "sealed":
        if not args.freeze:
            parser.error("Sealed capture requires --freeze")
        from src.validation.freeze import load_frozen
        receipt, _ = load_frozen(args.freeze)
    args.output.mkdir(parents=True, exist_ok=False)
    with ExitStack() as stack:
        address, pages = stack.enter_context(serve())
        other_address, other_pages = stack.enter_context(serve())
        profile = Path(stack.enter_context(TemporaryDirectory(dir=args.output.resolve())))
        version, cdp = stack.enter_context(browser(args.chrome, profile))
        if receipt and version != receipt["browser_version"]:
            raise ValueError("Browser differs from the frozen capture version")
        if args.mode == "pilot":
            pilot(cdp, version, args.output, address, pages, other_address, other_pages)
        else:
            controlled(cdp, version, args.output, address, pages, args.mode)
