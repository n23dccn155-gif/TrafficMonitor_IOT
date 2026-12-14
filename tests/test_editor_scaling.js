const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const vm = require("node:vm");

const ctx = {
  clearRect() {}, fillRect() {}, fillText() {}, drawImage() {},
  beginPath() {}, moveTo() {}, lineTo() {}, closePath() {},
  fill() {}, stroke() {}, arc() {}, setLineDash() {},
  set strokeStyle(_) {}, set fillStyle(_) {}, set lineWidth(_) {}, set font(_) {},
};

const canvas = {
  width: 800,
  height: 500,
  getContext: () => ctx,
  parentElement: { clientWidth: 800, clientHeight: 500 },
  addEventListener() {},
  getBoundingClientRect: () => ({ left: 0, top: 0, width: 800, height: 500 }),
};

const elements = new Map();
global.document = {
  getElementById(id) {
    if (id === "editorCanvas") return canvas;
    if (!elements.has(id)) {
      elements.set(id, { id, innerHTML: "", textContent: "", style: {}, classList: { toggle() {}, add() {}, remove() {} }, children: [], appendChild(c) { this.children.push(c); } });
    }
    return elements.get(id);
  },
  createElement(tag) {
    return { tagName: tag.toUpperCase(), style: {}, textContent: "" };
  },
  querySelectorAll() { return []; },
};
global.window = { addEventListener() {} };

let nextImageInstance = null;
global.Image = class {
  constructor() {
    nextImageInstance = this;
    this.naturalWidth = 1280;
    this.naturalHeight = 720;
    this._src = "";
  }
  set src(val) { this._src = val; }
  get src() { return this._src; }
};

vm.runInThisContext(fs.readFileSync(path.join(__dirname, "../web/static/js/scene-geometry.js"), "utf8"));
vm.runInThisContext(fs.readFileSync(path.join(__dirname, "../web/static/js/editor.js"), "utf8"));

const editor = new RoadConventionEditor("editorCanvas");
editor.snapshotImage = { naturalWidth: 1280, naturalHeight: 720 };
editor.referenceSize = [1280, 720];

// Load a preset saved at 640x360 while a 1280x720 snapshot is already loaded:
// points must scale up 2x to match the 1280x720 image.
editor.loadPreset({
  reference_size: [640, 360],
  roads: {
    A: {
      name: "Đường A",
      signal_group: "A",
      road_polygon: [[200, 0], [440, 0], [440, 360], [200, 360]],
      center_boundary: [[320, 10], [320, 350]],
      direction_regions: [],
      stop_lines: [
        { id: "stop_A1", direction_region_id: "A1", line: [[210, 120], [310, 120]] },
        { id: "stop_A2", direction_region_id: "A2", line: [[330, 240], [430, 240]] },
      ],
    },
    B: {
      name: "Đường B",
      signal_group: "B",
      road_polygon: [],
      center_boundary: [],
      direction_regions: [],
      stop_lines: [
        { id: "stop_B1", direction_region_id: "B1", line: [] },
        { id: "stop_B2", direction_region_id: "B2", line: [] },
      ],
    },
  },
  intersection_polygon: [],
});

assert.deepEqual(editor.referenceSize, [1280, 720]);
assert.deepEqual(editor.geometry.roads.A.road_polygon, [[400, 0], [880, 0], [880, 720], [400, 720]]);
assert.deepEqual(editor.geometry.roads.A.center_boundary, [[640, 20], [640, 700]]);

// Now simulate refreshSnapshot() returning a smaller 640x360 camera frame:
editor.refreshSnapshot();
nextImageInstance.naturalWidth = 640;
nextImageInstance.naturalHeight = 360;
nextImageInstance.onload();

assert.deepEqual(editor.referenceSize, [640, 360]);
assert.deepEqual(editor.geometry.roads.A.road_polygon, [[200, 0], [440, 0], [440, 360], [200, 360]]);
assert.deepEqual(editor.geometry.roads.A.center_boundary, [[320, 10], [320, 350]]);

// Partial preset missing roads.B must normalize safely instead of throwing TypeError.
editor.loadPreset({
  reference_size: [640, 360],
  roads: {
    A: {
      road_polygon: [[200, 0], [440, 0], [440, 360], [200, 360]],
      center_boundary: [[320, 10], [320, 350]],
      stop_lines: [
        { id: "stop_A1", direction_region_id: "A1", line: [[210, 120], [310, 120]] },
        { id: "stop_A2", direction_region_id: "A2", line: [[330, 240], [430, 240]] },
      ],
    },
  },
});
assert.equal(editor.geometry.roads.B.signal_group, "B");
assert.equal(editor.geometry.roads.B.stop_lines.length, 2);

// Aspect-ratio change in img.onload must recompute derived allowed_direction vectors.
editor.clearAll();
editor.referenceSize = [1280, 720];
editor.geometry.roads.A.road_polygon = [[300, 50], [900, 50], [900, 670], [300, 670]];
editor.geometry.roads.A.center_boundary = [[450, 60], [750, 660]];
editor.geometry.roads.A.stop_lines[0].line = [[320, 200], [500, 200]];
editor.geometry.roads.A.stop_lines[1].line = [[700, 520], [880, 520]];
editor._recomputeDerivedGeometry();
const dirBefore = [...editor.geometry.roads.A.direction_regions[0].allowed_direction];
editor.refreshSnapshot();
nextImageInstance.naturalWidth = 640;
nextImageInstance.naturalHeight = 720;
nextImageInstance.onload();
const dirAfter = editor.geometry.roads.A.direction_regions[0].allowed_direction;
assert.ok(Math.abs(dirAfter[0] - dirBefore[0]) > 0.1, "allowed_direction should recompute on aspect ratio change");

// Auto-detect 4-corner mode: 4th click sends POST /api/scene-configs/auto-detect/, loads 8 parts,
// and strictly derives 4 direction_regions + intersection_polygon with zero errors.
editor.clearAll();
editor.referenceSize = [800, 600];
editor.snapshotImage = { naturalWidth: 800, naturalHeight: 600 };
let autoDetectPayload = null;
global.fetch = async (url, opts) => {
  assert.equal(url, "/api/scene-configs/auto-detect/");
  autoDetectPayload = JSON.parse(opts.body);
  return {
    ok: true,
    async json() {
      return {
        scene: {
          reference_size: [800, 600],
          roads: {
            A: {
              name: "Đường A", signal_group: "A",
              road_polygon: [[300, 60], [500, 60], [540, 540], [260, 540]],
              center_boundary: [[400, 75], [400, 525]],
              direction_regions: [],
              stop_lines: [
                { id: "stop_A1", direction_region_id: "A1", line: [[300, 220], [390, 220]] },
                { id: "stop_A2", direction_region_id: "A2", line: [[410, 380], [505, 380]] },
              ],
            },
            B: {
              name: "Đường B", signal_group: "B",
              road_polygon: [[120, 220], [680, 220], [700, 380], [100, 380]],
              center_boundary: [[135, 300], [665, 300]],
              direction_regions: [],
              stop_lines: [
                { id: "stop_B1", direction_region_id: "B1", line: [[290, 310], [290, 370]] },
                { id: "stop_B2", direction_region_id: "B2", line: [[510, 230], [510, 290]] },
              ],
            },
          },
          intersection_polygon: [],
        },
        diagnostics: { elapsed_ms: 42, detected_centerlines: { A: true, B: true }, detected_stop_lines: { stop_A1: true, stop_A2: true, stop_B1: true, stop_B2: true } },
      };
    },
  };
};

editor.startAutoDetectMode();
assert.equal(editor.currentTool, "auto_4_corners");
for (const [cx, cy] of [[160, 60], [640, 60], [720, 540], [80, 540]]) {
  editor._handleCanvasClick({ clientX: cx, clientY: cy });
}
Promise.resolve().then(() => new Promise((r) => setTimeout(r, 10))).then(() => {
  assert.ok(autoDetectPayload && autoDetectPayload.corners.length === 4, "4th click should call auto-detect API");
  const strictRes = editor._recomputeDerivedGeometry(true);
  assert.equal(strictRes.errors.length, 0);
  assert.equal(editor.geometry.roads.A.direction_regions.length, 2);
  assert.equal(editor.geometry.roads.B.direction_regions.length, 2);
  assert.ok(editor.geometry.intersection_polygon.length >= 4);
  console.log("editor geometry scaling across snapshot and preset resolutions OK");
});
