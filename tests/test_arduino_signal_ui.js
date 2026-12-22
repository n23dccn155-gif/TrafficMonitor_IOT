const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const vm = require("node:vm");

const DEFAULTS = {
  arduinoPort: "COM3",
  inputGreenA: "15",
  inputYellowA: "3",
  inputAllRedAfterA: "2",
  inputGreenB: "15",
  inputYellowB: "3",
  inputAllRedAfterB: "2",
};
const elements = new Map();
global.document = {
  getElementById(id) {
    if (!elements.has(id)) {
      const classes = new Set();
      elements.set(id, {
        value: DEFAULTS[id] ?? "3",
        textContent: "",
        style: {},
        classes,
        classList: {
          add(name) { classes.add(name); },
          remove(name) { classes.delete(name); },
        },
        setAttribute() {},
      });
    }
    return elements.get(id);
  },
};
global.app = { currentStep: 3, selectedSourceType: "live", onSignalPhaseChanged() {} };
global.setInterval = () => 1;
global.clearInterval = () => {};
const actions = [];
global.fetch = async (url, options) => {
  if (url === "/api/signal-timelines/") return { ok: true };
  if (!options) {
    return {
      ok: true,
      json: async () => ({
        connected: false,
        ports: [{ port: "COM7", description: "USB Serial Device" }],
      }),
    };
  }
  const payload = JSON.parse(options.body);
  actions.push(payload);
  const manual = payload.action === "connect" || payload.action === "manual";
  return {
    ok: true,
    json: async () => ({
      connected: true,
      port: "COM7",
      phase: manual ? "ALL_RED_AFTER_A" : "A_GREEN",
      remaining_ms: manual ? 0 : 15000,
      a_remaining_ms: manual ? 0 : 15000,
      b_remaining_ms: manual ? 0 : 20000,
      mode: manual ? "manual" : "auto",
      green_a: 15, yellow_a: 3, all_red_after_a: 2,
      green_b: 15, yellow_b: 3, all_red_after_b: 2,
      red_a: 22, red_b: 22, total_cycle_sec: 40, has_pending: false,
    }),
  };
};

vm.runInThisContext(fs.readFileSync(path.join(__dirname, "../web/static/js/signal-fsm.js"), "utf8"));
vm.runInThisContext(fs.readFileSync(path.join(__dirname, "../web/static/js/signal.js"), "utf8"));

async function main() {
  const panel = new SignalPanel();
  await new Promise((resolve) => setImmediate(resolve));
  assert.equal(document.getElementById("arduinoPort").value, "COM7");
  await panel.toggleHardware();
  assert.equal(actions[0].action, "connect");
  assert.deepEqual(actions[1], {
    action: "auto",
    apply_mode: "immediate",
    green_a: 15, yellow_a: 3, all_red_after_a: 2,
    green_b: 15, yellow_b: 3, all_red_after_b: 2,
  });
  assert.equal(panel.currentPhase, "A_GREEN");
  assert.equal(panel.aRemainingSec, 15);
  assert.equal(panel.bRemainingSec, 20);
  assert.equal(document.getElementById("bulbA_green_count").textContent, "15");
  assert.equal(document.getElementById("bulbB_red_count").textContent, "20");
  assert.equal(document.getElementById("derivedTotalCycle").textContent, "40s");
  assert.equal(panel.hardwareEnabled, true);

  panel.applyHardwareState({
    port: "COM7", phase: "ALL_RED_AFTER_A",
    remaining_ms: 3000, a_remaining_ms: 31000, b_remaining_ms: 3000, mode: "auto",
    green_a: 40, yellow_a: 2, all_red_after_a: 3,
    green_b: 20, yellow_b: 2, all_red_after_b: 6,
    red_a: 31, red_b: 51, total_cycle_sec: 73, has_pending: true,
  });
  assert.equal(document.getElementById("bulbA_red").classes.has("active"), true);
  assert.equal(document.getElementById("bulbB_red").classes.has("active"), true);
  assert.equal(document.getElementById("bulbA_red_count").textContent, "31");
  assert.equal(document.getElementById("bulbB_red_count").textContent, "3");
  assert.equal(document.getElementById("derivedTotalCycle").textContent, "73s");
  assert.equal(document.getElementById("pendingConfigNotice").style.display, "block");

  // Manual ALL_YELLOW: with board connected clicks reach Uno
  panel.setMode("manual");
  const base = actions.length;
  panel.onBulbClick("A", "yellow");
  assert.deepEqual(actions[base], { action: "manual", phase: "A_YELLOW" });
  panel.onBulbClick("B", "yellow");
  assert.deepEqual(actions[base + 1], { action: "manual", phase: "ALL_YELLOW" });

  // Web-only ALL_YELLOW flashes both yellow bulbs
  panel.hardwareEnabled = false;
  panel.currentPhase = "A_YELLOW";
  panel.onBulbClick("B", "yellow");
  assert.equal(panel.currentPhase, "ALL_YELLOW");
  assert.equal(document.getElementById("bulbA_yellow").classes.has("active"), true);
  assert.equal(document.getElementById("bulbB_yellow").classes.has("active"), true);
  assert.equal(document.getElementById("bulbA_yellow").classes.has("flashing"), true);
  assert.equal(document.getElementById("bulbB_yellow").classes.has("flashing"), true);
  assert.equal(document.getElementById("bulbA_red").classes.has("active"), false);
  assert.equal(document.getElementById("bulbB_red").classes.has("active"), false);

  panel.onBulbClick("A", "yellow");
  assert.equal(panel.currentPhase, "B_YELLOW");
  assert.equal(document.getElementById("bulbA_yellow").classes.has("flashing"), false);

  panel.setPhase("ALL_YELLOW");
  panel.onBulbClick("A", "green");
  assert.equal(panel.currentPhase, "A_GREEN");
  console.log("Arduino UI connect, FSM 6-state auto timing, and manual ALL_YELLOW OK");
}
main().catch((error) => { console.error(error); process.exitCode = 1; });
