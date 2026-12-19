const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const { test } = require("node:test");
const { loadDashboardApp } = require("./support/dashboard_app_harness.cjs");

function harness() {
  return loadDashboardApp().hooks;
}

test("contain mapping accounts for horizontal letterboxing", () => {
  const hooks = harness();
  const rect = hooks.containRect(800, 480, 640, 480);
  assert.deepEqual({ ...rect }, { x: 80, y: 0, width: 640, height: 480 });
  const box = hooks.detectionCanvasBox({ x1: .25, y1: .25, x2: .75, y2: .75 }, rect);
  assert.deepEqual({ ...box }, { x: 240, y: 120, width: 320, height: 240 });
});

test("normalized boxes are clamped to visible content", () => {
  const hooks = harness();
  const box = hooks.detectionCanvasBox({ x1: -1, y1: -1, x2: 2, y2: 2 }, { x: 10, y: 20, width: 100, height: 50 });
  assert.deepEqual({ ...box }, { x: 10, y: 20, width: 100, height: 50 });
});

test("only fresh available detection payloads are drawable", () => {
  const hooks = harness();
  assert.equal(hooks.visionResultUsable({ available: true, stale: false, result: { detections: [] } }), true);
  assert.equal(hooks.visionResultUsable({ available: true, stale: true, result: { detections: [] } }), false);
  assert.equal(hooks.visionResultUsable({ available: false }), false);
});

test("dashboard fetches tracked people instead of raw body parts", () => {
  const source = fs.readFileSync(path.join(__dirname, "../static/app.js"), "utf8");
  const html = fs.readFileSync(path.join(__dirname, "../static/index.html"), "utf8");
  assert.match(source, /\/api\/vision\/tracks\/latest/);
  assert.match(source, /person_tracking: "人员跟踪"/);
  assert.match(source, /detection\.track_id/);
  assert.doesNotMatch(html, /class="head">头部|class="face">人脸|class="hand">手部/);
});

test("camera markup includes overlay and detection controls", () => {
  const html = fs.readFileSync(path.join(__dirname, "../static/index.html"), "utf8");
  for (const id of ["camera-stage", "detection-overlay", "vision-toggle", "vision-status", "vision-service-pill", "vision-processor-list"]) {
    assert.match(html, new RegExp(`id="${id}"`));
  }
  assert.match(html, /data-view="media">音视频流<\/button>/);
  assert.match(html, /data-view="video-services">Video Service<\/button>/);
  assert.match(html, /id="video-services"/);
});

test("vision service panel helpers format rates and BPU frequency", () => {
  const hooks = harness();
  assert.equal(hooks.visionProcessorSummary({ input_rate_hz: 9.96, output_rate_hz: 9.91 }), "10.0 → 9.9 Hz");
  assert.equal(hooks.visionFrequency(1000000000), "1.00 GHz");
  assert.equal(hooks.visionFrequency(null), "—");
});
