const assert = require("node:assert/strict");
const { readFileSync } = require("node:fs");
const { runInNewContext } = require("node:vm");
const { webcrypto } = require("node:crypto");

const records = [];
const png = { type: "image/png" };
class Target { addEventListener() {} }
class Canvas extends Target {
  width = 80;
  height = 40;
  isConnected = false;
  toDataURL() { return "data:image/jpeg;base64,private"; }
  toBlob(callback) {
    if (typeof callback !== "function") throw new TypeError("callback required");
    queueMicrotask(() => Reflect.apply(callback, this, [png]));
  }
}
class Context {
  constructor(canvas) { this.canvas = canvas; }
  fillStyle = "#123456";
  font = "16px Arial";
  fillText() {}
  strokeText() {}
  fillRect() {}
  getImageData() { return { width: 5, height: 4, data: [255] }; }
}

const window = new Target();
runInNewContext(readFileSync("src/instrumentation/monitor.js", "utf8"), {
  window, self: window, top: window, document: {}, performance, crypto: webcrypto,
  EventTarget: Target, HTMLCanvasElement: Canvas, CanvasRenderingContext2D: Context,
  location: { origin: "https://pilot.example.test" },
  __canvasStudyEmit: async (record) => records.push(record),
});

(async () => {
  const canvas = new Canvas();
  const ctx = new Context(canvas);
  ctx.fillText("Abcdefghij é");
  assert.equal(canvas.toDataURL(), "data:image/jpeg;base64,private");
  assert.throws(() => canvas.toBlob(null), TypeError);
  const returned = await new Promise((resolve) => {
    const result = canvas.toBlob(function (blob) {
      assert.equal(this, canvas);
      assert.equal(blob, png);
      resolve(result);
    }, "image/webp");
  });
  assert.equal(returned, undefined);
  assert.deepEqual(ctx.getImageData(2, 3, 5, 4).data, [255]);
  new Context(new Canvas()).fillRect();
  assert.deepEqual(records.map((record) => record.event_type),
    ["fillText", "toDataURL", "toBlob", "toBlobComplete", "getImageData", "fillRect"]);
  assert.deepEqual(records.map((record) => record.canvas_id), ["c1", "c1", "c1", "c1", "c1", "c2"]);
  assert.deepEqual(records.map((record) => record.sequence), [1, 2, 3, 4, 5, 6]);
  assert.equal(records[0].distinct_character_count, 12);
  assert.equal(records[0].current_color, "#123456");
  assert.equal(records[1].canvas_visible, false);
  assert.equal(records[2].readback_id, records[3].readback_id);
  assert.equal(records[2].requested_mime, "image/webp");
  assert.equal(records[3].output_mime, "image/png");
  assert.equal(records[4].read_area, 20);
  assert.ok(!JSON.stringify(records).includes("private"));
  assert.ok(!JSON.stringify(records).includes("Abcdefghij"));
  console.log("Monitor wrapper and privacy checks passed.");
})().catch((error) => { console.error(error); process.exitCode = 1; });
