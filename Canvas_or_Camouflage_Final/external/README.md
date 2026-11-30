# Independent implementation benchmark

The [provenance manifest](provenance.json) is the benchmark input. Enter 15–20 independently sourced, locally runnable implementations before running the final study. Pin each checkout to a full commit. Record the license and whether the visible demo or self-test uses extraction to examine rendering differences. Set `selector` to the documented action when required. A null selector means passive load. Use numeric `0` for benign, numeric `1` for fingerprinting-like and `ambiguous` where evidence is inconclusive.

Choose sources across API, size, visibility and interaction conditions. Group shared implementations under a common ID, including forks and multiple demos of the same library. Stage the checkouts under `external/sources`. Prefer a committed demo entry that runs without remote dependencies.

Each record needs `external_id`, `implementation_id`, `repository`, `commit`, `license`, `root`, `entry`, `selector`, `label` and `justification`. The root is relative to `external/sources`. The entry is relative to that checkout.

From the repository root, run `python -m src.runner.field_runner external --preflight` to verify the entries before external capture. The source leads below remain provisional until the checkouts and ground truth have been verified.

## Source leads

Verify the actual readback, shared ancestry, and reproducible staging before assigning benchmark membership. Additional leads from the review include ClientJS and an independent browser-fingerprint demo on the fingerprinting side, and Modernizr, an emoji-support checker, html2canvas, Cropper.js, Signature Pad and a Chart.js export demo on the benign side. Review the exact API at the selected revision, since a feature advertised as Canvas support may draw without extracting.

| Candidate | What to check |
| --- | --- |
| [FingerprintJS](https://github.com/fingerprintjs/fingerprintjs/blob/9a6c283cdeaee8905d5f085aef180c6ebbbf0e04/src/sources/canvas.ts) | Rendering entropy source. Commit cited by Luo et al. |
| [CreepJS](https://github.com/abrahamjuliot/creepjs) | Multiple Canvas rendering tests and readback paths |
| [CanvasBlocker](https://github.com/kkapsner/CanvasBlocker) | Test page Canvas readback and diagnostic purpose |
| [Picasso-like Canvas fingerprinting](https://github.com/antoinevastel/picasso-like-canvas-fingerprinting) | Seeded shape rendering and extraction |
| [Fingerprint Radar](https://github.com/ctkrug/fingerprint-radar) | Local Canvas entropy test and code ancestry |
| [Browser Fingerprint](https://github.com/raphaelmatori/browser-fingerprint) | Canvas component and code ancestry |
| [Konva export demo](https://konvajs.org/docs/data_and_serialization/Stage_Data_URL.html) | Image export, documented interaction, and auxiliary canvases |
| [Fabric.js StaticCanvas](https://www.fabricjs.com/api/classes/staticcanvas/) | Cropped image export and exact local demo entry |

For an implementation with multiple extracted canvases, the checker records the run as ambiguous at canvas level unless independently resolved. Demo purpose alone does not establish the purpose of every canvas on the page.
