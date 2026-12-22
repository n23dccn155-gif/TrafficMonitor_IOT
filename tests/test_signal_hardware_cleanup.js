const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const vm = require("node:vm");

const elements = new Map();
global.document = {
  addEventListener() {},
  getElementById(id) {
    if (!elements.has(id)) {
      const classes = new Set();
      elements.set(id, {
        value: id === "arduinoPort" ? "COM3" : "5",
        textContent: "",
        style: {},
        classList: {
          add(name) { classes.add(name); },
          remove(name) { classes.delete(name); },
          toggle(name, force) {
            const on = force === undefined ? !classes.has(name) : Boolean(force);
            if (on) classes.add(name); else classes.delete(name);
            return on;
          },
          contains(name) { return classes.has(name); },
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
global.clearTimeout = () => {};

const actions = [];
let statusGets = 0;
global.fetch = async (url, options) => {
  if (!options) {
    statusGets++;
    return { ok: true, json: async () => ({ connected: false, ports: [] }) };
  }
  if (url === "/api/live/processing/" && options.method === "DELETE") {
    actions.push({ action: "delete_live" });
    return { ok: true, json: async () => ({ status: "IDLE" }) };
  }
  const payload = JSON.parse(options.body);
  actions.push(payload);
  if (payload.action === "auto") {
    return { ok: false, json: async () => ({ error: "bad timing" }) };
  }
  if (payload.action === "manual") {
    return {
      ok: true,
      json: async () => ({
        connected: true, port: "COM7", phase: "ALL_YELLOW", remaining_ms: 0,
        a_remaining_ms: 0, b_remaining_ms: 0,
        mode: "manual", green_a: 15, yellow_a: 3, all_red_after_a: 2,
        green_b: 15, yellow_b: 3, all_red_after_b: 2,
        red_a: 22, red_b: 22, total_cycle_sec: 40, has_pending: false,
      }),
    };
  }
  return { ok: true, json: async () => ({ connected: true, port: "COM7" }) };
};

vm.runInThisContext(fs.readFileSync(path.join(__dirname, "../web/static/js/signal-fsm.js"), "utf8"));
vm.runInThisContext(fs.readFileSync(path.join(__dirname, "../web/static/js/signal.js"), "utf8"));
vm.runInThisContext(fs.readFileSync(path.join(__dirname, "../web/static/js/app.js"), "utf8"));

async function main() {
  const panel = new SignalPanel();
  await new Promise((resolve) => setImmediate(resolve));

  // A failing AUTO config after connect must release the COM port.
  await panel.toggleHardware();
  assert.deepEqual(actions.map((item) => item.action), ["connect", "auto", "disconnect"]);
  assert.equal(panel.hardwareEnabled, false);

  // Manual mode normalizes an unknown phase to ALL_YELLOW before sending it.
  actions.length = 0;
  panel.mode = "manual";
  panel.currentPhase = "UNKNOWN";
  panel.serverDriven = false;
  await panel.toggleHardware();
  assert.deepEqual(actions[0], { action: "connect", port: "COM3" });
  assert.deepEqual(actions[1], { action: "manual", phase: "ALL_YELLOW" });

  // Disconnecting, then empty COM port blocks connect before any API call.
  panel.hardwareEnabled = false;
  actions.length = 0;
  elements.get("arduinoPort").value = "";
  await panel.toggleHardware();
  assert.equal(actions.length, 0);
  assert.match(elements.get("arduinoStatus").textContent, /cổng COM/);

  // Bluetooth COM ports must not be auto-selected as Arduino USB.
  global.fetch = async () => ({
    ok: true,
    json: async () => ({
      connected: false,
      ports: [
        { port: "COM4", description: "Standard Serial over Bluetooth link (COM4)" },
        { port: "COM9", description: "USB-SERIAL CH340 (COM9)" },
      ],
    }),
  });
  await panel.checkExistingHardware();
  assert.equal(elements.get("arduinoPort").value, "COM9");

  // pollHardware() must not poll GET /api/arduino/signal/ while serverDriven is active.
  statusGets = 0;
  global.fetch = async () => {
    statusGets++;
    return { ok: true, json: async () => ({ connected: true, port: "COM9", mode: "manual" }) };
  };
  panel.hardwareEnabled = true;
  panel.mode = "timed";
  panel.setServerDriven(true);
  await panel.pollHardware();
  assert.equal(statusGets, 0);

  // Leaving live mode via resetToSourceSelection() restores AUTO on Arduino and preserves timed mode.
  const application = new Application();
  application.selectedSourceType = "live";
  application.currentStep = 3;
  application.signalPanel = panel;
  actions.length = 0;
  const resetFetch = global.fetch;
  global.fetch = async (url, options) => {
    if (url === "/api/live/processing/" && options?.method === "DELETE") {
      actions.push({ action: "delete_live" });
      return { ok: true, json: async () => ({ status: "IDLE" }) };
    }
    const payload = JSON.parse(options.body);
    actions.push(payload);
    return {
      ok: true,
      json: async () => ({
        connected: true, port: "COM9", phase: "A_GREEN", remaining_ms: 15000,
        a_remaining_ms: 15000, b_remaining_ms: 18000,
        mode: "auto", green_a: panel.greenA, yellow_a: panel.yellowA, all_red_after_a: panel.allRedAfterA,
        green_b: panel.greenB, yellow_b: panel.yellowB, all_red_after_b: panel.allRedAfterB,
        red_a: panel.derivedRedA, red_b: panel.derivedRedB, total_cycle_sec: panel.derivedTotalCycle,
        has_pending: false,
      }),
    };
  };
  await application.resetToSourceSelection();
  global.fetch = resetFetch;
  assert.equal(panel.serverDriven, false);
  assert.equal(panel.mode, "timed");
  assert.deepEqual(actions.map((item) => item.action), ["delete_live", "auto"]);

  console.log("signal hardware error cleanup and manual phase normalization OK");
}

main().catch((error) => {
  console.error(error);
  process.exitCode = 1;
});
