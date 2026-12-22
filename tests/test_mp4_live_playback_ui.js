const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const vm = require("node:vm");

function makeElement(id) {
  const listeners = new Map();
  const classes = new Set();
  return {
    id,
    value: "0",
    min: "0",
    max: "10000",
    textContent: "",
    style: {},
    classList: {
      add(c) { classes.add(c); },
      remove(c) { classes.delete(c); },
      toggle(c, f) { const on = f === undefined ? !classes.has(c) : Boolean(f); if (on) classes.add(c); else classes.delete(c); return on; },
      contains(c) { return classes.has(c); },
    },
    setAttribute() {},
    addEventListener(type, fn) {
      if (!listeners.has(type)) listeners.set(type, []);
      listeners.get(type).push(fn);
    },
    dispatch(type) {
      for (const fn of listeners.get(type) || []) fn({ target: this });
    },
    getContext() {
      return {
        clearRect() {}, beginPath() {}, moveTo() {}, lineTo() {}, closePath() {},
        fill() {}, stroke() {}, strokeRect() {}, fillRect() {}, fillText() {},
        arc() {}, setLineDash() {}, measureText() { return { width: 20 }; },
      };
    },
    parentElement: { getBoundingClientRect: () => ({ width: 640, height: 480 }) },
    videoWidth: 640,
    videoHeight: 480,
    naturalWidth: 640,
    naturalHeight: 480,
    pause() {},
  };
}

const elements = new Map();
global.document = {
  addEventListener() {},
  getElementById(id) {
    if (!elements.has(id)) elements.set(id, makeElement(id));
    return elements.get(id);
  },
  querySelector() { return { prepend() {} }; },
  querySelectorAll() { return []; },
};
global.window = { addEventListener() {}, localStorage: { getItem() { return null; }, setItem() {} } };
global.requestAnimationFrame = () => {};
global.setInterval = () => 1;
global.clearInterval = () => {};
global.clearTimeout = () => {};

const playbackRequests = [];
global.fetch = async (url, options = {}) => {
  if (url === "/api/live/playback/") {
    const body = JSON.parse(options.body);
    playbackRequests.push(body);
    if (body.action === "seek") {
      return {
        ok: true,
        json: async () => ({
          playback: {
            filename: "demo.mp4",
            current_ms: body.position_ms,
            duration_ms: 20000,
            paused: false,
            ended: false,
            seek_epoch: 2,
          },
        }),
      };
    }
    if (body.action === "toggle_pause") {
      return {
        ok: true,
        json: async () => ({
          playback: {
            filename: "demo.mp4",
            current_ms: 4000,
            duration_ms: 20000,
            paused: true,
            ended: false,
            seek_epoch: 2,
          },
        }),
      };
    }
  }
  return { ok: true, json: async () => ({ status: "IDLE" }) };
};

vm.runInThisContext(fs.readFileSync(path.join(__dirname, "../web/static/js/player.js"), "utf8"));
vm.runInThisContext(fs.readFileSync(path.join(__dirname, "../web/static/js/app.js"), "utf8"));

async function main() {
  // 1. Slider drag-release sends 0 requests on 'input' and exactly 1 request on 'change'.
  const app = new Application();
  app.selectedSourceType = "mp4";
  app.currentStep = 3;
  app._bindMp4PlaybackControls();

  const slider = document.getElementById("mp4SeekSlider");
  const timeLabel = document.getElementById("mp4PlaybackTime");
  const playBtn = document.getElementById("mp4PlayPauseBtn");

  app._applyMp4PlaybackState({
    filename: "demo.mp4", current_ms: 1000, duration_ms: 20000,
    paused: false, ended: false, seek_epoch: 1,
  });
  assert.equal(slider.value, "1000");
  assert.equal(playBtn.textContent, "⏸ Tạm dừng");

  // User drags across 3 intermediate positions -> preview label updates, 0 API requests sent.
  slider.dispatch("pointerdown");
  slider.value = "5000";
  slider.dispatch("input");
  slider.value = "9000";
  slider.dispatch("input");
  slider.value = "12500";
  slider.dispatch("input");
  assert.equal(playbackRequests.length, 0, "dragging slider must not spam backend");
  assert.equal(timeLabel.textContent, "00:12.5 / 00:20.0");

  // Stale poll during drag must not snap slider back.
  app._applyMp4PlaybackState({
    filename: "demo.mp4", current_ms: 1500, duration_ms: 20000,
    paused: false, ended: false, seek_epoch: 1,
  });
  assert.equal(slider.value, "12500");

  // Releasing slider dispatches 'change' -> exactly 1 seek request.
  slider.dispatch("change");
  await new Promise((r) => setImmediate(r));
  assert.equal(playbackRequests.length, 1);
  assert.deepEqual(playbackRequests[0], { action: "seek", position_ms: 12500 });

  // A stale poll response with older seek_epoch (1 < 2) must not pull slider backward.
  app._pendingSeekEpoch = 2;
  app._applyMp4PlaybackState({
    filename: "demo.mp4", current_ms: 1800, duration_ms: 20000,
    paused: false, ended: false, seek_epoch: 1,
  });
  assert.equal(slider.value, "12500");

  // Toggle pause updates button label.
  await app.toggleMp4Pause();
  assert.equal(playBtn.textContent, "▶ Tiếp tục");

  // Ended state shows replay label.
  app._applyMp4PlaybackState({
    filename: "demo.mp4", current_ms: 20000, duration_ms: 20000,
    paused: true, ended: true, seek_epoch: 2,
  });
  assert.equal(playBtn.textContent, "▶ Phát lại");

  // Starting an MP4 sends the existing web signal config and renders the same
  // server signal used for scoring, with no hardware control for this source.
  const originalFetch = global.fetch;
  const webSignal = { mode: "manual", phase: "B_GREEN" };
  const startApp = new Application();
  startApp.currentStep = 3;
  startApp.currentVideo = "demo.mp4";
  startApp.currentSceneId = "scene_demo";
  let startRequest;
  let renderedSignal;
  let syncMode;
  startApp.signalPanel = {
    serverConfig: () => webSignal,
    setServerDriven: (...args) => { syncMode = args; },
    applyServerState: (signal) => { renderedSignal = signal; },
  };
  startApp.eventsManager = { loadEvents() {} };
  startApp.startLivePreview = () => {};
  startApp.startLivePolling = () => {};
  try {
    global.fetch = async (url, options) => {
      assert.equal(url, "/api/live/processing/");
      startRequest = JSON.parse(options.body);
      return { ok: true, json: async () => ({ run_id: "mp4_1", signal: webSignal }) };
    };
    await startApp.startLiveProcessing();
    assert.deepEqual(startRequest, {
      source_type: "mp4", source_id: "demo.mp4", scene_config_id: "scene_demo", signal: webSignal,
    });
    assert.deepEqual(syncMode, [true, false]);
    assert.deepEqual(renderedSignal, webSignal);
  } finally {
    global.fetch = originalFetch;
  }

  // 2. Player paused freeze + segment_id violation isolation + lerp clear on segment change.
  const player = new VideoCanvasPlayer("mainVideo", "overlayCanvas");
  player.resizeCanvas();
  player.setLiveMode(true);

  const rawBox = [100, 100, 140, 140];
  const pausedLead = player._leadBbox(
    { bbox_xyxy: rawBox, velocity_px_per_ms: [0.6, 0.0], observation_kind: "detection" },
    { inference_ms: 150, frame_age_ms: 30, paused: true, processing_size: [640, 480] }
  );
  assert.deepEqual(pausedLead, rawBox, "paused frame must not lead bounding box forward");

  player.setViolationEvents([
    { event_id: "e1", track_id: 5, segment_id: "seg0", rule_type: "wrong_way", event_timestamp_ms: 1000, review_status: "pending" },
  ]);
  assert.equal(player._violationsFor({ track_id: 5 }, 2000, "seg0").length, 1);
  assert.equal(player._violationsFor({ track_id: 5 }, 2000, "seg1").length, 0, "new segment must not inherit old segment violation");

  player.setLiveFrame({
    frame_index: 1, segment_id: "seg0", processing_size: [640, 480],
    tracks: [{ track_id: 5, vehicle_type: "car", observation_kind: "detection", bbox_xyxy: [10, 10, 50, 50] }],
  });
  player.setLiveFrame({
    frame_index: 2, segment_id: "seg1", processing_size: [640, 480],
    tracks: [{ track_id: 5, vehicle_type: "car", observation_kind: "detection", bbox_xyxy: [200, 200, 240, 240] }],
  });
  assert.equal(player._hasActiveLerp(), false, "segment change after seek must snap immediately without cross-screen lerp");

  console.log("MP4-as-Live slider drag-release, playback buttons, and segment isolation OK");
}

main().catch((err) => {
  console.error(err);
  process.exitCode = 1;
});
