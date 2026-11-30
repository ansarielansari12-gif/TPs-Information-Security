"""Paired Chrome capability probe. The loopback receiver discards every payload."""

import argparse
import json
import threading
from contextlib import ExitStack, contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from tempfile import TemporaryDirectory

from src.features.extract_canvas_features import write_jsonl
from src.runner import local_chromium as chrome
from src.validation.freeze import digest
from third_party_external.pipeline import checked_frozen
from v3.pilot import build_monitor

HOME = Path(__file__).resolve().parent
PRELUDE = """
const canvas=document.createElement("canvas");
canvas.width=40; canvas.height=32;
const ctx=canvas.getContext("2d");
ctx.fillStyle="#983454"; ctx.fillRect(0,0,40,32);
const image=()=>ctx.getImageData(0,0,40,32);
const blob=()=>new Promise(resolve=>canvas.toBlob(resolve));
const digest=bytes=>crypto.subtle.digest("SHA-256",bytes);
const send=body=>fetch("/sink",{method:"POST",body}).then(r=>r.ok);
"""
CASES = {
    "render_probe_digest": ("return (await digest(image().data)).byteLength===32;", "digest_completed"),
    "benign_checksum": ("return (await digest(await (await blob()).arrayBuffer())).byteLength===32;",
                        "materialize_bytes digest_completed"),
    "reused_pixels": ("const p=image(); p.data[0]=12; ctx.putImageData(p,0,0); return p.data[0]===12;",
                      "image_data_reused"),
    "download": ('const u=URL.createObjectURL(await blob()); const a=document.createElement("a");'
                 'a.href=u; a.download="sample.png"; document.body.append(a);'
                 'a.onclick=e=>e.preventDefault(); a.click(); URL.revokeObjectURL(u); return true;',
                 "object_url_created download_activation"),
    "image_upload": ("return await send(await blob());", "fetch_invoked"),
    "digest_upload": ("return await send(await digest(image().data));", "digest_completed fetch_invoked"),
    "xhr_upload": ('const b=await blob(); return await new Promise(resolve=>{const x=new XMLHttpRequest();'
                   'x.open("POST","/sink"); x.onload=()=>resolve(x.status===204); x.send(b);});',
                   "xhr_send_invoked"),
    "beacon_upload": ('return navigator.sendBeacon("/sink",await blob());', "beacon_queued"),
    "unrelated_digest": ("image(); return (await digest(new Uint8Array([3,2,1]))).byteLength===32;", ""),
    "copied_pixels": ("return (await digest(new Uint8Array(image().data))).byteLength===32;", ""),
    "unrelated_upload": ("image(); return await send(new Uint8Array([1,4,7]));", ""),
    "data_url": ("return canvas.toDataURL().startsWith('data:image/png');", None),
}


@contextmanager
def serve():
    pages = {}

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            if self.path not in pages:
                self.send_error(404)
                return
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.end_headers()
            self.wfile.write(pages[self.path].encode())

        def do_POST(self):
            length = int(self.headers.get("Content-Length", 0))
            if self.path != "/sink" or not 0 < length < 128_000:
                self.send_error(400)
                return
            self.rfile.read(length)
            self.send_response(204)
            self.end_headers()

        def log_message(self, *_):
            pass

    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
        worker = threading.Thread(target=server.serve_forever, daemon=True)
        worker.start()
        try:
            yield f"http://127.0.0.1:{server.server_port}", pages
        finally:
            server.shutdown()
            worker.join()


def run(output, chrome_path, cases=None, monitor_source=None):
    checked_frozen()
    output.mkdir(exist_ok=False)
    path = (output / "monitor.js").resolve()
    addon = (HOME / "flow_instrumentation.js").read_text(encoding="utf-8")
    source = monitor_source or build_monitor().rstrip().removesuffix("})();") + addon + "\n})();\n"
    path.write_bytes(source.encode())
    results = []
    with ExitStack() as stack:
        address, pages = stack.enter_context(serve())
        profile = Path(stack.enter_context(TemporaryDirectory(dir=output.resolve())))
        version, driver = stack.enter_context(chrome.browser(chrome_path, profile))
        original = chrome.MONITOR
        chrome.MONITOR = path
        try:
            for name, (body, operations) in (cases or CASES).items():
                expected = set() if operations is None else {"readback", *operations.split()}
                for mode in ("auto", "click"):
                    run_id = f"{name}-{mode}"
                    trigger = "go()" if mode == "auto" else "document.querySelector('button').onclick=go"
                    page = (PRELUDE + "\nasync function exercise() {" + body + "}\n"
                            + "const go=()=>exercise().then(ok=>window.pilotOutcome={ok});" + trigger)
                    pages[f"/{run_id}"] = "<!doctype html><button>Run</button><script>" + page + "</script>"
                    args = dict(ready="window.pilotOutcome", selector="button" if mode == "click" else None)
                    control, _ = driver.capture(address + "/" + run_id, run_id, instrumented=False, **args)
                    treated, events = driver.capture(address + "/" + run_id, run_id, **args)
                    flows = [e for e in events if e["event_type"] == "canvas_flow"]
                    actual = {e["flow_operation"] for e in flows}
                    if control != {"ok": True} or treated != control or actual != expected:
                        raise AssertionError((run_id, control, treated, sorted(expected), sorted(actual)))
                    if name == "digest_upload" and not any(
                        e["flow_operation"] == "fetch_invoked" and e["data_stage"] == "digest" for e in flows
                    ):
                        raise AssertionError("Digest object provenance was lost")
                    parents = {(e["document_id"], e["canvas_id"], e["flow_source_id"])
                               for e in flows if e["flow_operation"] == "readback"}
                    assert all((e["document_id"], e["canvas_id"], e["flow_source_id"]) in parents for e in flows)
                    write_jsonl(output / f"{run_id}.jsonl", (e | {"schema_version": 3} for e in events))
                    results.append({"run_id": run_id, "behavior_preserved": True,
                                    "operations": sorted(actual), "n_flow_events": len(flows)})
        finally:
            chrome.MONITOR = original
    (output / "summary.json").write_text(json.dumps({
        "browser_version": version, "paired_runs": len(results), "monitor_sha256": digest(path),
        "classification_performed": False, "cases": results,
    }, indent=2) + "\n", encoding="utf-8")
    print(f"{len(results)} paired capability cases passed in Chrome {version}")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, default=HOME / "pilot_evidence")
    parser.add_argument("--chrome", type=Path, default=Path("C:/Program Files/Google/Chrome/Application/chrome.exe"))
    args = parser.parse_args()
    run(args.output, args.chrome)
