const assert = require("node:assert/strict");
const fs = require("node:fs");
const vm = require("node:vm");
const path = require("node:path");

const strokes = [];
const boxes = [];
const labels = [];
let clears = 0;
let points = [];
let setDashCalls = [];
const ctx = {
  clearRect() { clears++; }, beginPath() { points = []; },
  moveTo(x, y) { points.push([x, y]); },
  lineTo(x, y) { points.push([x, y]); },
  closePath() {}, fill() {},
  stroke() { strokes.push({ points, color: this.strokeStyle }); },
  strokeRect(x, y, width, height) { boxes.push([x, y, width, height]); },
  fillRect() {}, fillText(value) { labels.push(value); }, arc() {},
  setLineDash(dash) { setDashCalls.push(dash); },
  measureText() { return { width: 20 }; },
};
const canvas = { width: 0, height: 0, getContext: () => ctx,
  parentElement: { getBoundingClientRect: () => ({ width: 800, height: 600 }) } };
const video = { videoWidth: 640, videoHeight: 480, currentTime: 0,
  addEventListener() {} };
const liveImg = { naturalWidth: 640, naturalHeight: 480 };
global.document = { getElementById(id) {
  return { mainVideo: video, overlayCanvas: canvas, liveMonitorImg: liveImg }[id];
} };
global.window = { addEventListener() {} };
global.requestAnimationFrame = () => {};
vm.runInThisContext(fs.readFileSync(path.join(__dirname, "../web/static/js/player.js"), "utf8"));

const player = new VideoCanvasPlayer("mainVideo", "overlayCanvas");
player.resizeCanvas();
player.setLiveMode(true);
player.setScene({
  reference_size: [1280, 960],
  roads: { A: { center_boundary: [[0, 0], [1280, 960]], stop_lines: [], direction_regions: [] } },
});
player._renderOverlay();
assert.deepEqual(strokes[0].points, [[0, 0], [800, 600]]);
assert.match(strokes[0].color, /0\.5\)/);
player.setLiveFrame({ processing_size: [320, 240], tracks: [{
  track_id: 1, vehicle_type: "car", bbox_xyxy: [32, 24, 64, 48],
}] });
assert.deepEqual(boxes.at(-1), [80, 60, 80, 60]);
const boxesBeforeMotion = boxes.length;
player.setLiveFrame({ processing_size: [320, 240], tracks: [{
  track_id: -2, track_source: "motion", vehicle_type: "motion_candidate",
  observation_kind: "detection", bbox_xyxy: [32, 24, 64, 48],
}] });
assert.equal(boxes.length, boxesBeforeMotion);
player.setLiveFrame({ processing_size: [320, 240], tracks: [], yolo_detections: [{
  vehicle_type: "car", class_confidence: 0.82, bbox_xyxy: [32, 24, 64, 48],
}] });
assert.deepEqual(boxes.at(-1), [80, 60, 80, 60]);
assert.ok(labels.some((label) => label.includes("YOLO car 82%")));
player.setLiveMediaSize(640, 480);
liveImg.naturalWidth = 0;
liveImg.naturalHeight = 0;
player.setLiveFrame({ frame_index: 7, segment_id: "seg0", processing_size: [320, 240], tracks: [] });
assert.deepEqual(strokes.at(-1).points, [[0, 0], [800, 600]]);
const clearsBefore = clears;
player.setLiveFrame({ frame_index: 7, segment_id: "seg0", processing_size: [320, 240], tracks: [] });
player.resizeCanvas();
assert.equal(clears, clearsBefore);

// Coasted live tracks ("prediction") must draw with solid borders (no dashed flicker)
// and smooth lerp transitions must track consecutive frame updates without breaking.
setDashCalls = [];
player.setLiveFrame({
  frame_index: 8, segment_id: "seg0", processing_size: [320, 240],
  tracks: [{
    track_id: 99, vehicle_type: "car", observation_kind: "prediction",
    bbox_xyxy: [32, 24, 64, 48], ground_point_xy: [48, 48],
  }],
});
assert.ok(labels.some((label) => label.includes("ID:99 car")));
assert.ok(setDashCalls.every((dash) => dash.length === 0));
player.setLiveFrame({
  frame_index: 9, segment_id: "seg0", processing_size: [320, 240],
  tracks: [{
    track_id: 99, vehicle_type: "car", observation_kind: "detection",
    bbox_xyxy: [64, 24, 96, 48], ground_point_xy: [80, 48],
  }],
});
assert.equal(player._hasActiveLerp(), true);

// Lead Prediction: detection with inference_ms + velocity shifts forward, bounded and clamped;
// prediction (coasted) tracks must NOT shift forward.
const leadDetection = player._leadBbox(
  { bbox_xyxy: [100, 100, 140, 140], velocity_px_per_ms: [0.5, 0.0], observation_kind: "detection" },
  { inference_ms: 200, processing_size: [320, 240] }
);
assert.ok(leadDetection[0] > 100 && leadDetection[2] > 140, "moving detection should lead forward");
const clampedRight = player._leadBbox(
  { bbox_xyxy: [290, 100, 320, 140], velocity_px_per_ms: [1.0, 0.0], observation_kind: "detection" },
  { inference_ms: 200, processing_size: [320, 240] }
);
assert.equal(clampedRight[2], 320);
const staticPrediction = player._leadBbox(
  { bbox_xyxy: [100, 100, 140, 140], velocity_px_per_ms: [0.5, 0.0], observation_kind: "prediction" },
  { inference_ms: 200, processing_size: [320, 240] }
);
assert.deepEqual(staticPrediction, [100, 100, 140, 140]);

// Visual-tracked prediction must also lead forward using total lag (inference + frame_age + result_age)
const visualPrediction = player._leadBbox(
  { bbox_xyxy: [100, 100, 140, 140], velocity_px_per_ms: [0.5, 0.0], observation_kind: "prediction", visual_tracked: true },
  { inference_ms: 100, frame_age_ms: 40, result_age_ms: 30, processing_size: [320, 240] }
);
assert.ok(visualPrediction[0] > 140 && visualPrediction[2] > 180, "visual_tracked prediction should lead with full lag");

// Scene overlay toggle: hiding scene lines must skip Road A/B, center line, stop lines, and intersection,
// while still drawing vehicle boxes and ID labels normally; showing restores all scene strokes immediately.
player.setScene({
  reference_size: [1280, 960],
  intersection_polygon: [[400, 300], [800, 300], [800, 600], [400, 600]],
  roads: {
    A: {
      center_boundary: [[600, 0], [600, 960]],
      stop_lines: [{ id: "stop_A1", line: [[400, 300], [600, 300]] }],
      direction_regions: [{ id: "A1", polygon: [[400, 0], [600, 0], [600, 960], [400, 960]] }],
    },
  },
});
player.setLiveFrame({
  frame_index: 10, segment_id: "seg0", processing_size: [320, 240],
  tracks: [{ track_id: 7, vehicle_type: "car", observation_kind: "detection", bbox_xyxy: [32, 24, 64, 48] }],
});
const strokesBeforeHide = strokes.length;
const boxesBeforeHide = boxes.length;
const labelsBeforeHide = labels.length;
player.setShowSceneOverlay(false);
assert.equal(strokes.length, strokesBeforeHide, "hidden scene overlay must not draw road/center/stop/intersection strokes");
assert.equal(boxes.length, boxesBeforeHide + 1, "vehicle bbox must still draw when scene overlay is hidden");
assert.ok(labels.slice(labelsBeforeHide).some((label) => label.includes("ID:7 car")));

const strokesBeforeShow = strokes.length;
player.setShowSceneOverlay(true);
assert.equal(strokes.length, strokesBeforeShow + 4, "showing scene overlay must restore road, intersection, center, and stop strokes");

console.log("live overlay mapping, opacity and detection boxes OK");
