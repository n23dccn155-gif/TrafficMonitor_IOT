const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const vm = require("node:vm");

// --- Minimal DOM / canvas mock ---
const ctx = {
  clearRect() {}, beginPath() {}, moveTo() {}, lineTo() {}, closePath() {},
  stroke() {}, fill() {}, strokeRect() {}, fillRect() {}, fillText() {},
  arc() {}, setLineDash() {}, measureText() { return { width: 10 }; },
  set strokeStyle(_) {}, set lineWidth(_) {}, set fillStyle(_) {},
};

const canvas = { width: 800, height: 600, getContext: () => ctx };

const listeners = {};
const video = {
  videoWidth: 1280,
  videoHeight: 720,
  currentTime: 0,
  addEventListener(name, handler) { listeners[name] = handler; },
};

global.document = {
  getElementById(id) {
    if (id === "mainVideo") return video;
    if (id === "overlayCanvas") return canvas;
    return { id, style: {}, naturalWidth: 1280, naturalHeight: 720 };
  },
};
global.window = { addEventListener() {} };
global.requestAnimationFrame = () => {};

const calls = [];
global.fetch = async (url) => {
  const parsed = new URL(url, "http://localhost");
  calls.push({
    from_ms: Number(parsed.searchParams.get("from_ms")),
    to_ms: Number(parsed.searchParams.get("to_ms")),
  });
  return { json: async () => ({ found: true, frames: [] }) };
};

vm.runInThisContext(fs.readFileSync(path.join(__dirname, "../web/static/js/player.js"), "utf8"));

const flush = () => new Promise((resolve) => setTimeout(resolve, 0));

async function main() {
  const player = new VideoCanvasPlayer("mainVideo", "overlayCanvas");

  // Merge helper: overlapping and adjacent windows collapse into one interval.
  player.bufferedRanges = [];
  player._addBufferedRange(0, 8000);
  player._addBufferedRange(4000, 12000);
  player._addBufferedRange(12000, 15000);
  assert.deepEqual(player.bufferedRanges, [[0, 15000]]);
  assert.equal(player._isCovered(1000, 3000), true);
  assert.equal(player._isCovered(14000, 17000), false);

  // Simulate jumps: 0..8s -> 43..53s -> 18..28s -> continue past 28s.
  player.setRun("run_5");
  await flush();
  assert.deepEqual(calls.at(-1), { from_ms: 0, to_ms: 8000 });

  player.video.currentTime = 43;
  await player._checkBufferWindow(true);
  assert.deepEqual(calls.at(-1), { from_ms: 41000, to_ms: 51000 });

  player.video.currentTime = 18;
  await player._checkBufferWindow(true);
  assert.deepEqual(calls.at(-1), { from_ms: 16000, to_ms: 26000 });

  // The gap between 26s and 41s was never fetched. Playing past 28s must refill
  // it instead of assuming the previous window still applies.
  player.video.currentTime = 28;
  await player._checkBufferWindow();
  assert.deepEqual(calls.at(-1), { from_ms: 26000, to_ms: 36000 });

  // Already covered now: no extra network call.
  const count = calls.length;
  player.video.currentTime = 28;
  await player._checkBufferWindow();
  assert.equal(calls.length, count);

  console.log("player buffer gap-aware window fetch OK");
}

main().catch((error) => {
  console.error(error);
  process.exitCode = 1;
});
