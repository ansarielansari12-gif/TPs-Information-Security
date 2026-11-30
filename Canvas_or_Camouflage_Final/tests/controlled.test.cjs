// Check all parameterized fixtures in an isolated JavaScript environment.
// Real rendering, browser interactions and frame coverage belong to the browser pilot.
const assert = require("node:assert/strict");
const fs = require("node:fs");
const vm = require("node:vm");

const variants = JSON.parse(fs.readFileSync("metadata/variants.json", "utf8"));
const source = fs.readFileSync("scenarios/controlled.js", "utf8");

async function run(row) {
  const calls = [];
  let start;
  const canvas = {
    toBlob(callback) { calls.push("blob"); callback({}); },
    toDataURL() { calls.push("url"); },
  };
  const ctx = { canvas, createLinearGradient: () => ({ addColorStop() {} }),
    getImageData() { calls.push("pixels"); return { data: new Uint8ClampedArray(4) }; },
  };
  for (const method of ["fillRect", "fillText", "save", "stroke", "restore", "beginPath",
    "moveTo", "lineTo", "strokeRect", "strokeText", "translate", "rotate", "scale",
    "bezierCurveTo", "ellipse", "putImageData"]) {
    ctx[method] = () => {};
  }
  canvas.getContext = () => ctx;
  const fixture = {
    setTimeout: (callback) => queueMicrotask(callback),
    config: row,
    document: {
      body: { append() {} }, createElement: () => canvas,
      querySelector: () => ({ addEventListener(_type, callback) { start = callback; } }),
    },
    window: {},
  };
  vm.runInNewContext(source, fixture);
  assert.equal(Boolean(start), fixture.config.interaction_required);
  if (start) start();
  await new Promise((resolve) => setImmediate(resolve));
  assert.equal(fixture.window.studyDone, true, row.run_id);
  assert.ok(calls.length, row.run_id);
}

(async () => {
  assert.equal(variants.length, 192);
  for (const variant of variants) await run(variant);
  console.log("All 192 variants reached a readback and completed in the fixture harness.");
})().catch((error) => { console.error(error); process.exitCode = 1; });
