const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const vm = require("node:vm");

// Controllable system clock to verify zero timer drift even with irregular ticks.
let fakeNow = 1000000;
Date.now = () => fakeNow;

const elements = new Map();
const DEFAULTS = {
  inputGreenA: "15",
  inputYellowA: "3",
  inputAllRedAfterA: "2",
  inputGreenB: "15",
  inputYellowB: "3",
  inputAllRedAfterB: "2",
};
function getEl(id) {
  if (!elements.has(id)) {
    const classes = new Set();
    const listeners = {};
    elements.set(id, {
      value: DEFAULTS[id] ?? "3",
      textContent: "",
      disabled: false,
      style: {},
      classList: {
        add(name) { classes.add(name); },
        remove(name) { classes.delete(name); },
        contains(name) { return classes.has(name); },
      },
      addEventListener(type, fn) {
        if (!listeners[type]) listeners[type] = [];
        listeners[type].push(fn);
      },
      dispatchEvent(type) {
        (listeners[type] || []).forEach((fn) => fn());
      },
      setAttribute() {},
    });
  }
  return elements.get(id);
}

global.document = { getElementById: getEl };
global.app = {
  currentStep: 3,
  selectedSourceType: "mp4",
  player: { video: { currentTime: 0, duration: 100 } },
  onSignalPhaseChanged() {},
};
global.setInterval = () => 1;
global.clearInterval = () => {};
let savedTimeline;
global.fetch = async (_url, options) => {
  if (!options) return { ok: true, json: async () => ({ connected: false }) };
  savedTimeline = JSON.parse(options.body);
  return { ok: true };
};

vm.runInThisContext(fs.readFileSync(path.join(__dirname, "../web/static/js/signal-fsm.js"), "utf8"));
vm.runInThisContext(fs.readFileSync(path.join(__dirname, "../web/static/js/signal.js"), "utf8"));

function setInputs(gA, yA, arA, gB, yB, arB) {
  getEl("inputGreenA").value = String(gA);
  getEl("inputYellowA").value = String(yA);
  getEl("inputAllRedAfterA").value = String(arA);
  getEl("inputGreenB").value = String(gB);
  getEl("inputYellowB").value = String(yB);
  getEl("inputAllRedAfterB").value = String(arB);
}

async function main() {
  const panel = new SignalPanel();
  assert.equal(savedTimeline, undefined);
  assert.equal(panel.currentPhase, "A_GREEN");
  assert.equal(getEl("derivedTotalCycle").textContent, "40s");
  assert.equal(getEl("derivedRedA").textContent, "22s");
  assert.equal(getEl("derivedRedB").textContent, "22s");

  // 1) Live auto-calculation preview on input BEFORE clicking Apply Now:
  // Running lights remain on 15/3/2 (cycle 40s), while derived labels update immediately to 73/31/51!
  setInputs(40, 2, 3, 20, 2, 6);
  getEl("inputAllRedAfterB").dispatchEvent("input");
  assert.equal(getEl("derivedTotalCycle").textContent, "73s");
  assert.equal(getEl("derivedRedA").textContent, "31s");
  assert.equal(getEl("derivedRedB").textContent, "51s");
  assert.equal(getEl("applyTimedBtn").disabled, false);
  assert.equal(getEl("pendingConfigNotice").style.display, "block");
  // Running lights must NOT be affected until Apply Now is clicked
  assert.equal(panel.greenA, 15);
  assert.equal(getEl("bulbA_green_count").textContent, "15");
  // Repeated timer ticks must NOT overwrite the live preview back to 40s/22s/22s
  fakeNow += 1000;
  panel._tickTimedCycle(fakeNow);
  assert.equal(getEl("derivedTotalCycle").textContent, "73s");
  assert.equal(getEl("derivedRedA").textContent, "31s");
  assert.equal(getEl("derivedRedB").textContent, "51s");
  assert.equal(getEl("bulbA_green_count").textContent, "14");

  // Incomplete input clears derived preview and disables button without touching running lights
  getEl("inputGreenB").value = "";
  getEl("inputGreenB").dispatchEvent("input");
  assert.equal(getEl("derivedTotalCycle").textContent, "--");
  assert.equal(getEl("derivedRedA").textContent, "--");
  assert.equal(getEl("derivedRedB").textContent, "--");
  assert.equal(getEl("applyTimedBtn").disabled, true);
  assert.equal(getEl("timedValidationError").style.display, "none");

  // Out-of-range value displays validation error and disables button
  getEl("inputGreenB").value = "0";
  getEl("inputGreenB").dispatchEvent("input");
  assert.equal(getEl("derivedRedA").textContent, "--");
  assert.equal(getEl("timedValidationError").style.display, "block");
  assert.equal(getEl("applyTimedBtn").disabled, true);

  // Fill valid 6 inputs -> immediately re-computes & enables Apply Now
  getEl("inputGreenB").value = "20";
  getEl("inputGreenB").dispatchEvent("input");
  assert.equal(getEl("derivedTotalCycle").textContent, "73s");
  assert.equal(getEl("derivedRedA").textContent, "31s");
  assert.equal(getEl("derivedRedB").textContent, "51s");
  assert.equal(getEl("timedValidationError").style.display, "none");
  assert.equal(getEl("applyTimedBtn").disabled, false);

  // 1b) EXACT SPEC TEST CASE after clicking "Áp Dụng Ngay" (restart):
  // Immediately starts counting from A_GREEN (40s) and B_RED (45s)
  assert.equal(panel.applyTimedConfig("restart", fakeNow), true);
  assert.equal(getEl("derivedTotalCycle").textContent, "73s");
  assert.equal(getEl("derivedRedA").textContent, "31s");
  assert.equal(getEl("derivedRedB").textContent, "51s");
  assert.equal(getEl("pendingConfigNotice").style.display, "none");
  assert.equal(panel.currentPhase, "A_GREEN");
  assert.equal(getEl("bulbA_green_count").textContent, "40");
  assert.equal(getEl("bulbB_red_count").textContent, "45");

  // Clicking Apply Now mid-B_GREEN must hand off safely: B yellow -> all-red B -> A green.
  fakeNow += 50000;
  panel._tickTimedCycle(fakeNow);
  assert.equal(panel.currentPhase, "B_GREEN");
  assert.equal(panel.applyTimedConfig("restart", fakeNow), true);
  assert.equal(panel.currentPhase, "B_YELLOW");
  assert.equal(getEl("bulbB_yellow_count").textContent, "2");
  assert.equal(getEl("bulbA_red_count").textContent, "8");
  fakeNow += 8000;
  panel._tickTimedCycle(fakeNow);
  assert.equal(panel.currentPhase, "A_GREEN");
  assert.equal(getEl("bulbA_green_count").textContent, "40");
  assert.equal(getEl("bulbB_red_count").textContent, "45");

  // Simulate irregular timer jump (tab throttled!) straight to A_YELLOW (t=40s)
  fakeNow += 40000;
  panel._tickTimedCycle(fakeNow);
  assert.equal(panel.currentPhase, "A_YELLOW");
  assert.equal(getEl("bulbA_yellow_count").textContent, "2");
  assert.equal(getEl("bulbB_red_count").textContent, "5");

  // CRITICAL CHECK: A_YELLOW -> ALL_RED_AFTER_A at t=42s
  // Road A MUST show 31s Red; Road B MUST show exactly 3s Red (never stuck at 0, never negative).
  fakeNow += 2000;
  panel._tickTimedCycle(fakeNow);
  assert.equal(panel.currentPhase, "ALL_RED_AFTER_A");
  assert.equal(getEl("bulbA_red").classList.contains("active"), true);
  assert.equal(getEl("bulbB_red").classList.contains("active"), true);
  assert.equal(getEl("bulbA_red_count").textContent, "31");
  assert.equal(getEl("bulbB_red_count").textContent, "3");

  // Mid-clearance t=44.5s -> A=29s, B=1s (never 0!)
  fakeNow += 2500;
  panel._tickTimedCycle(fakeNow);
  assert.equal(getEl("bulbA_red_count").textContent, "29");
  assert.equal(getEl("bulbB_red_count").textContent, "1");

  // t=45s -> B_GREEN
  fakeNow += 500;
  panel._tickTimedCycle(fakeNow);
  assert.equal(panel.currentPhase, "B_GREEN");
  assert.equal(getEl("bulbA_red_count").textContent, "28");
  assert.equal(getEl("bulbB_green_count").textContent, "20");

  // t=65s -> B_YELLOW
  fakeNow += 20000;
  panel._tickTimedCycle(fakeNow);
  assert.equal(panel.currentPhase, "B_YELLOW");
  assert.equal(getEl("bulbA_red_count").textContent, "8");
  assert.equal(getEl("bulbB_yellow_count").textContent, "2");

  // CRITICAL CHECK: B_YELLOW -> ALL_RED_AFTER_B at t=67s
  // Road B MUST show 51s Red; Road A MUST show exactly 6s Red!
  fakeNow += 2000;
  panel._tickTimedCycle(fakeNow);
  assert.equal(panel.currentPhase, "ALL_RED_AFTER_B");
  assert.equal(getEl("bulbB_red_count").textContent, "51");
  assert.equal(getEl("bulbA_red_count").textContent, "6");

  // 2) pendingConfig: change during cycle applies smoothly ONLY at next cycle start (t=73s)
  setInputs(10, 2, 1, 8, 2, 1);
  assert.equal(panel.applyTimedConfig("next_cycle", fakeNow), true);
  assert.equal(getEl("pendingConfigNotice").style.display, "block");
  assert.equal(getEl("derivedTotalCycle").textContent, "73s");
  fakeNow += 5999; // t=72.999s
  panel._tickTimedCycle(fakeNow);
  assert.equal(panel.currentPhase, "ALL_RED_AFTER_B");
  assert.equal(getEl("derivedTotalCycle").textContent, "73s");
  fakeNow += 1; // t=73s -> new cycle!
  panel._tickTimedCycle(fakeNow);
  assert.equal(panel.currentPhase, "A_GREEN");
  assert.equal(getEl("pendingConfigNotice").style.display, "none");
  assert.equal(getEl("derivedTotalCycle").textContent, "24s");
  assert.equal(getEl("derivedRedA").textContent, "12s");
  assert.equal(getEl("derivedRedB").textContent, "14s");
  assert.equal(getEl("bulbA_green_count").textContent, "10");

  // 3) allRedAfter = 0 skips clearance phase cleanly
  setInputs(5, 2, 0, 4, 1, 0);
  assert.equal(panel.applyTimedConfig("immediate", fakeNow), true);
  const zeroEval = IntersectionFSM.evaluateOffset(panel.fsm.schedule, 7000);
  assert.equal(zeroEval.phase, "B_GREEN");
  assert.equal(zeroEval.roads.A.remainingSec, 5);
  assert.equal(zeroEval.roads.B.remainingSec, 4);

  // 4) Validation rejects green < 1, yellow < 1, allRed < 0, non-integers
  setInputs(0, 2, 0, 4, 1, 0);
  assert.equal(panel.applyTimedConfig("next_cycle", fakeNow), false);
  assert.equal(getEl("timedValidationError").style.display, "block");
  setInputs(5, 2, -1, 4, 1, 0);
  assert.equal(panel.applyTimedConfig("next_cycle", fakeNow), false);
  setInputs(5, 2, 0, 4, 1, 0);
  assert.equal(panel.applyTimedConfig("immediate", fakeNow), true);
  assert.equal(getEl("timedValidationError").style.display, "none");

  // 5) Extensible 3-phase FSM array test
  const fsm3 = new IntersectionFSM([
    { id: "A", green: 10, yellow: 2, allRedAfter: 2 },
    { id: "B", green: 8, yellow: 2, allRedAfter: 1 },
    { id: "C", green: 6, yellow: 2, allRedAfter: 3 },
  ], 0);
  assert.equal(fsm3.getDerived().totalCycleSec, 36);
  assert.deepEqual(fsm3.getDerived().redSec, { A: 24, B: 26, C: 28 });
  const ev24 = fsm3.evaluateAt(24000);
  assert.equal(ev24.phase, "ALL_RED_AFTER_B");
  assert.equal(ev24.roads.C.remainingSec, 1);
  assert.equal(ev24.roads.B.remainingSec, 26);

  // 6) generateTimelineChanges emits strictly sequential 6-state FSM (no concurrent green)
  setInputs(40, 2, 3, 20, 2, 6);
  panel.applyTimedConfig("immediate", fakeNow);
  const changes = panel.fsm.generateTimelineChanges(73000);
  assert.deepEqual(
    changes.slice(0, 6).map((c) => [c.at_video_ms, c.phase]),
    [
      [0, "A_GREEN"],
      [40000, "A_YELLOW"],
      [42000, "ALL_RED_AFTER_A"],
      [45000, "B_GREEN"],
      [65000, "B_YELLOW"],
      [67000, "ALL_RED_AFTER_B"],
    ]
  );

  // 7) Manual mode holds and ignores video time; ALL_YELLOW flashes & pauses live violations
  panel.setMode("manual");
  app.player.video.currentTime = 10;
  panel.setPhase("B_GREEN");
  app.player.video.currentTime = 30;
  assert.equal(panel.currentPhase, "B_GREEN");
  const sent = [];
  app.sendSignalConfig = (config) => sent.push(config);
  const button = getEl("manualAllYellowButton");
  panel.setServerDriven(true);
  panel.toggleAllYellow();
  assert.deepEqual(sent.at(-1), { mode: "manual", phase: "ALL_YELLOW" });
  assert.equal(button.textContent, "Bật lại xử lý vi phạm");
  panel.toggleAllYellow();
  assert.deepEqual(sent.at(-1), { mode: "manual", phase: "B_GREEN" });
  panel.applyServerState({ mode: "manual", phase: "ALL_YELLOW", remaining_ms: 0, warming_up: false });
  assert.equal(getEl("bulbA_yellow").classList.contains("flashing"), true);
  assert.equal(getEl("bulbB_yellow").classList.contains("flashing"), true);
  panel.setMode("timed");
  assert.deepEqual(sent.at(-1), {
    mode: "timed",
    apply_mode: "immediate",
    green_a: 40, yellow_a: 2, all_red_after_a: 3,
    green_b: 20, yellow_b: 2, all_red_after_b: 6,
  });

  // 8) TG1-TG5: tổng chu kỳ, tổng đỏ từng tuyến, mốc B xanh và đếm ngược qua hai chu kỳ.
  const TG = [
    ["TG1", 25, 3, 2, 29, 3, 2, 64, 36, 32],
    ["TG2", 25, 3, 0, 29, 3, 0, 60, 32, 28],
    ["TG3", 25, 3, 1, 29, 3, 4, 65, 37, 33],
    ["TG4", 25, 3, 0, 29, 3, 2, 62, 34, 30],
    ["TG5", 25, 3, 2, 29, 3, 0, 62, 34, 30],
  ];
  const tgPhases = (ga, ya, ra, gb, yb, rb) => [
    { id: "A", green: ga, yellow: ya, allRedAfter: ra },
    { id: "B", green: gb, yellow: yb, allRedAfter: rb },
  ];
  for (const [name, ga, ya, ra, gb, yb, rb, total, redA, redB] of TG) {
    const fsm = new IntersectionFSM(tgPhases(ga, ya, ra, gb, yb, rb), 0);
    const d = fsm.getDerived();
    assert.equal(d.totalCycleSec, total, name);
    assert.equal(d.redA, redA, name);
    assert.equal(d.redB, redB, name);
    const bGreenMs = (ga + ya + ra) * 1000;
    assert.notEqual(fsm.evaluateAt(bGreenMs - 1).phase, "B_GREEN", name);
    const evB = fsm.evaluateAt(bGreenMs);
    assert.equal(evB.phase, "B_GREEN", name);
    assert.equal(evB.roads.B.remainingSec, gb, name);
    assert.equal(evB.roads.A.remainingMs, (redA - ra) * 1000, name);
  }
  // TG4 và TG5 cùng tổng nhưng B xanh lần lượt tại 28s và 30s (không tráo/gộp đỏ chung).
  const tg4 = new IntersectionFSM(tgPhases(25, 3, 0, 29, 3, 2), 0);
  const tg5 = new IntersectionFSM(tgPhases(25, 3, 2, 29, 3, 0), 0);
  assert.equal(tg4.evaluateAt(28000).phase, "B_GREEN");
  assert.equal(tg5.evaluateAt(28000).phase, "ALL_RED_AFTER_A");
  assert.equal(tg5.evaluateAt(30000).phase, "B_GREEN");

  // 9) Restart khi B đang xanh: qua vàng B, đỏ chung B, rồi mới A xanh (không hai xanh).
  const h = new IntersectionFSM(tgPhases(5, 2, 1, 4, 1, 2), 0);
  assert.equal(h.evaluateAt(9000).phase, "B_GREEN");
  h.scheduleConfig(tgPhases(40, 2, 3, 20, 2, 6), 9000, "restart");
  let evH = h.evaluateAt(9000);
  assert.equal(evH.phase, "B_YELLOW");
  assert.equal(evH.roads.B.remainingSec, 2);
  assert.equal(evH.roads.A.remainingSec, 8);
  evH = h.evaluateAt(11000);
  assert.equal(evH.phase, "ALL_RED_AFTER_B");
  assert.equal(evH.roads.A.remainingSec, 6);
  assert.equal(evH.roads.B.remainingSec, 51);
  // Bấm restart lặp trong lúc chờ không được rút ngắn thời gian chờ.
  h.scheduleConfig(tgPhases(40, 2, 3, 20, 2, 6), 10000, "restart");
  assert.equal(h.evaluateAt(16999).phase, "ALL_RED_AFTER_B");
  evH = h.evaluateAt(17000);
  assert.equal(evH.phase, "A_GREEN");
  assert.equal(evH.roads.A.remainingSec, 40);
  assert.equal(evH.roads.B.remainingSec, 45);

  console.log("single-axis 6-state FSM, exact countdowns, pendingConfig, drift-free clock, and manual control OK");
}
main().catch((error) => { console.error(error); process.exitCode = 1; });
