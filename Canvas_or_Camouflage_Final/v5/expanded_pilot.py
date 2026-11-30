"""Exercise the new provenance paths and explicit unsupported cases."""

import argparse
from pathlib import Path

from v3.pilot import build_monitor
from v5.pilot import CASES, HOME, run

ADDITIONAL = {
    "benign_buffer_slice_checksum": ("const b=image().data.buffer.slice(0); return (await digest(b)).byteLength===32;",
                                    "observed_slice digest_completed"),
    "probe_view_slice_checksum": ("return (await digest(image().data.slice())).byteLength===32;",
                                 "observed_slice digest_completed"),
    "probe_data_url_blob": ("const b=await (await fetch(canvas.toDataURL())).blob();"
                           "return (await digest(await b.arrayBuffer())).byteLength===32;",
                           "data_url_response response_blob materialize_bytes digest_completed"),
    "benign_serialized_upload": ("return await send(JSON.stringify(canvas.toDataURL()));",
                                 "primitive_serialized fetch_invoked"),
    "serialized_probe_bytes": ("const s=JSON.stringify(canvas.toDataURL());"
                               "return (await digest(new TextEncoder().encode(s))).byteLength===32;",
                               "primitive_serialized text_encoded digest_completed"),
    "custom_hash_gap": ("const bytes=image().data; let h=2166136261;"
                        "for(const b of bytes){h=Math.imul(h^b,16777619)} return Number.isInteger(h);", ""),
    "nested_serialization_gap": ("return await send(JSON.stringify({frame:canvas.toDataURL()}));", ""),
    "unrelated_string_upload": ("canvas.toDataURL(); return await send('unrelated text');", ""),
}


def monitor_text():
    base = build_monitor().rstrip().removesuffix("})();")
    additions = [(HOME / name).read_text(encoding="utf-8")
                 for name in ("flow_instrumentation.js", "flow_extensions.js")]
    return base + chr(10).join(additions) + chr(10) + "})();" + chr(10)


if __name__ == "__main__":
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--output", type=Path, default=HOME / "expanded_evidence")
    cases = CASES | ADDITIONAL | {"data_url": (CASES["data_url"][0], "")}
    run(p.parse_args().output, Path("C:/Program Files/Google/Chrome/Application/chrome.exe"),
        cases=cases, monitor_source=monitor_text())
