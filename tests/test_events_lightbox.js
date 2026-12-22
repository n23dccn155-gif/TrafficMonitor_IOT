const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const vm = require("node:vm");

// Every innerHTML assignment is recorded so we can prove server strings never
// reach it (the renderer must use textContent instead).
const innerHTMLAssignments = [];

function createElement(tag = "div", id = null) {
  const classes = new Set();
  const el = {
    id,
    tagName: String(tag).toUpperCase(),
    textContent: "",
    className: "",
    style: {},
    children: [],
    src: "",
    href: "",
    download: "",
    listeners: {},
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
    appendChild(child) { el.children.push(child); return child; },
    addEventListener(name, handler) { el.listeners[name] = handler; },
    setAttribute() {},
    closest() { return null; },
  };
  Object.defineProperty(el, "innerHTML", {
    get() { return ""; },
    set(value) {
      innerHTMLAssignments.push(String(value));
      el.children.length = 0;
    },
  });
  return el;
}

const elements = new Map();
global.document = {
  getElementById(id) {
    if (!elements.has(id)) elements.set(id, createElement("div", id));
    return elements.get(id);
  },
  createElement(tag) { return createElement(tag); },
  querySelectorAll() { return []; },
};
global.window = { addEventListener() {} };

let patchRequest = null;
global.fetch = async (url, options = {}) => {
  if (options.method === "PATCH") {
    patchRequest = { url, body: JSON.parse(options.body) };
    return {
      ok: true,
      json: async () => ({ event_id: "ev1", review_status: patchRequest.body.review_status, review_note: "" }),
    };
  }
  return { ok: true, json: async () => ({ events: [] }) };
};

vm.runInThisContext(fs.readFileSync(path.join(__dirname, "../web/static/js/events.js"), "utf8"));

async function main() {
  const syncedPlayers = [];
  const seekPositions = [];
  const player = {
    liveMode: false,
    setViolationEvents(events) { syncedPlayers.push(events); },
    seek(positionMs) { seekPositions.push(positionMs); },
  };
  const manager = new ViolationEventsManager(player);

  const malicious = "<img src=x onerror=alert(1)>";
  const event = {
    event_id: "ev1",
    track_id: 42,
    vehicle_type: malicious,
    rule_type: "red_light",
    event_timestamp_ms: 1000,
    detected_at: "2026-12-20T17:15:42+00:00",
    created_at: "2026-12-20T17:15:45+00:00",
    reason: `<script>alert("xss")</script>`,
    full_image_path: "/media/evidence/ev1_full.jpg",
    crop_image_path: "/media/evidence/ev1_crop.jpg",
    review_status: "pending",
  };
  manager.events = [event];
  manager.activeEventId = event.event_id;

  manager.render();
  assert.equal(document.getElementById("latestTimestamp").textContent, "21/12/2026 00:15:42");
  const row = document.getElementById("violationHistoryList").children[0];
  assert.equal(row.children[1].children[0].textContent, "21/12/2026 00:15:42");
  row.listeners.click();
  assert.deepEqual(seekPositions, [1000]);
  assert.equal(violationTimeLabel({ created_at: event.created_at }), "Đã lưu 21/12/2026 00:15:45");

  manager.openLightbox();
  const img = document.getElementById("lightboxImg");
  const title = document.getElementById("lightboxTitle");
  const details = document.getElementById("lightboxDetails");

  // Panoramic image is the default view.
  assert.equal(img.src, "/media/evidence/ev1_full.jpg");
  assert.equal(document.getElementById("lightboxFullBtn").classList.contains("active"), true);

  // Server strings are inserted as text, never parsed as markup, and title is Vietnamese.
  assert.equal(title.textContent.startsWith("Bằng Chứng:"), true);
  assert.equal(title.textContent.includes("Vượt Đèn Đỏ"), true);
  assert.equal(title.textContent.includes("21/12/2026 00:15:42"), true);
  assert.equal(details.children[0].textContent, `<script>alert("xss")</script>`);
  assert.equal(details.children[1].textContent.includes(malicious), true);
  for (const value of innerHTMLAssignments) {
    assert.equal(value.includes("<img"), false, `innerHTML must not receive markup: ${value}`);
    assert.equal(value.includes("<script"), false, `innerHTML must not receive markup: ${value}`);
  }

  // Switch to the crop image.
  manager.setLightboxView("crop");
  assert.equal(img.src, "/media/evidence/ev1_crop.jpg");
  assert.equal(document.getElementById("lightboxCropBtn").classList.contains("active"), true);

  // Reviewing sends a PATCH and repaints the player immediately.
  await manager.reviewEvent(null, "dismissed");
  assert.deepEqual(patchRequest, {
    url: "/api/events/ev1/review/",
    body: { review_status: "dismissed" },
  });
  assert.equal(event.review_status, "dismissed");
  assert.equal(syncedPlayers.at(-1), manager.events);

  const legacyReason = "Xe cắt qua vạch dừng";
  event.reason = `${legacyReason} (ca thử theo đèn web)`;
  event.signal_source = "web_signal_mp4";
  manager.displayViolationInCard(event);
  manager.openLightbox();
  assert.equal(document.getElementById("latestReason").textContent, legacyReason);
  assert.equal(details.children[0].textContent, legacyReason);
  assert.equal(event.signal_source, "web_signal_mp4");

  // Missing image hides <img> and omits download link instead of setting href="".
  manager.events = [{
    event_id: "ev_no_img",
    track_id: 50,
    rule_type: "",
    event_timestamp_ms: 2000,
    review_status: "pending",
  }];
  manager.activeEventId = "ev_no_img";
  manager.openLightbox();
  assert.equal(img.style.display, "none");
  assert.equal(details.children.some((c) => c.tagName === "A"), false);

  console.log("events lightbox XSS-safe render and review PATCH OK");
}

main().catch((error) => {
  console.error(error);
  process.exitCode = 1;
});
