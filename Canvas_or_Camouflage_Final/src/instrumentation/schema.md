# Raw Canvas event schema v1

Pilot candidate. Freeze version 1 after the browser acceptance checks pass. Each UTF-8 JSONL file represents one run. Membership, labels, and interaction protocols belong in a separate manifest.

| Common field | Type and meaning |
| --- | --- |
| `schema_version` | Integer, 1 |
| `run_id` | String assigned by the runner |
| `frame_id` | String identifying a Playwright frame within this run |
| `document_id` | String identifying the executing realm across frame navigations |
| `frame_origin` | Origin string, including the literal `null` for opaque origins |
| `main_frame` | Boolean supplied by the executing realm |
| `sequence` | Positive integer local to the document |
| `timestamp_ms` | Nonnegative milliseconds since monitor initialization in that document |
| `time_origin_ms` | Epoch milliseconds corresponding to document monitor initialization |
| `event_type` | Case-sensitive API or interaction name |
| `canvas_id` | String, present for events attributed to a canvas |
| `canvas_width`, `canvas_height` | Integer bitmap dimensions at observation, present with `canvas_id` |

Group by `(run_id, frame_id, document_id, canvas_id)`. Canvas IDs are allocated with a WeakMap in each document. Cross-document transfer of a canvas object is outside pilot identity coverage. Order within the document by `sequence`. File order uses `time_origin_ms + timestamp_ms`, with frame, document and sequence as tie breakers. Cross-frame timestamps give approximate chronology.

| Event | Additional fields |
| --- | --- |
| Readback calls | `canvas_in_dom` and `canvas_visible`, booleans |
| `toDataURL` | `requested_mime`, `output_mime` and boolean `has_output` |
| `toBlob` | `requested_mime` and an integer `readback_id` local to the document |
| `toBlobComplete` | Matching `readback_id`, boolean `has_output`, and `output_mime` from the Blob type. Only a non-null completion establishes a sampled extraction |
| `getImageData` | `sx`, `sy`, `sw`, `sh` as integer input metadata or null, plus integer `read_width`, `read_height` and `read_area` from the returned object |
| `fillText`, `strokeText` | `text_length`, `distinct_character_count`, `contains_non_ascii`, `current_font`, `current_color` |
| `addEventListener` | `target_type` (canvas, window, document, element, other) and `listener_type` (allowlisted event name or other) |
| `click`, `pointerdown`, `keydown` | Boolean `is_trusted` |
| Drawing and state methods | Common fields only. Includes fillRect, strokeRect, drawImage, save, restore, translate, rotate, scale, clearRect, putImageData, fill, stroke, and reset where supported |

API call observations occur after successful synchronous return. Thrown calls produce no record. The Blob completion observation happens before the caller's callback, which receives the original receiver and arguments. A run can end with a pending Blob request. The MIME vocabulary is image/png, image/jpeg, image/webp, other (requested only), and null (unknown). Text lengths and distinct counts use Unicode code points per call. Text metadata for non-string arguments and concrete color metadata for gradients and patterns are null. The monitor stores no text strings, pixel arrays, data URLs, full frame URLs, or input key values. Listener registrations receive a canvas ID only for a directly attributable canvas target.

Visibility checks document attachment, computed display, visibility and opacity on the element, and a nonzero bounding box. It approximates visibility and can miss occlusion, ancestor opacity and offscreen placement. The pilot covers window-realm HTML canvases and 2D readbacks. Worker, OffscreenCanvas, and WebGL-specific readbacks are outside this coverage. Independent logs are needed to establish whether equivalent render content was observed. The absence of instrumented draws alone cannot establish pixel equality.
