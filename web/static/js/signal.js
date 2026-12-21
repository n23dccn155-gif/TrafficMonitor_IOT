/**
 * Traffic Signal Controller & Visual Panel.
 * Single-Axis FSM (1 central system clock) built on an extensible Array of Phases:
 *   [{ id: "A", green: 15, yellow: 3, allRedAfter: 2 },
 *    { id: "B", green: 15, yellow: 3, allRedAfter: 2 }]
 *
 * For 2 roads (A & B), the FSM steps sequentially through 6 atomic states:
 *   A_GREEN -> A_YELLOW -> ALL_RED_AFTER_A -> B_GREEN -> B_YELLOW -> ALL_RED_AFTER_B
 * Zero-duration ALL_RED clearance states are skipped cleanly with no wasted tick.
 *
 * Red durations are NEVER configured independently; they are derived automatically:
 *   red[i] = totalCycle - (green[i] + yellow[i])
 *
 * Uses Date.now() delta time (never naive decrementing setInterval(1000)) to avoid
 * timer drift, and buffers live config changes in pendingConfig until the start of
 * the next cycle (with optional safe immediate apply).
 *
 * Manual Mode preserves direct bulb clicking and ALL_YELLOW (flashing both yellow
 * to suspend live violation evaluation while detection continues).
 */

const PHASE_TO_ROADS_MAP = {
  A_GREEN: ["GREEN", "RED"],
  A_YELLOW: ["YELLOW", "RED"],
  ALL_RED_AFTER_A: ["RED", "RED"],
  B_GREEN: ["RED", "GREEN"],
  B_YELLOW: ["RED", "YELLOW"],
  ALL_RED_AFTER_B: ["RED", "RED"],
  ALL_RED: ["RED", "RED"],
  ALL_YELLOW: ["YELLOW", "YELLOW"],
  // Legacy read-only mappings kept for backward compatibility.
  ALL_GREEN: ["GREEN", "GREEN"],
  A_GREEN_B_YELLOW: ["GREEN", "YELLOW"],
  A_YELLOW_B_GREEN: ["YELLOW", "GREEN"],
  BOTH_YELLOW: ["YELLOW", "YELLOW"],
};

function roadsForPhase(phase) {
  return PHASE_TO_ROADS_MAP[phase] || null;
}

const SIGNAL_LIMITS = {
  green: { min: 1, max: 300 },
  yellow: { min: 1, max: 30 },
  allRedAfter: { min: 0, max: 60 },
};

class IntersectionFSM {
  constructor(phases, nowMs = Date.now()) {
    this.schedule = IntersectionFSM.buildSchedule(phases);
    this.pendingSchedule = null;
    this.cycleStartMs = nowMs;
    this.stepIndex = 0;
    this.stepEndMs = nowMs + this.schedule.steps[0].durationMs;
    // Safe handoff before a forced restart: e.g. B_YELLOW -> ALL_RED_AFTER_B -> A_GREEN.
    // Entries are { phase, durationMs }; the first entry is the active one.
    this.prelude = null;
    this.preludeBoundaryMs = 0;
  }

  static stateRoad(stateName) {
    if (stateName.startsWith("ALL_RED_AFTER_")) return stateName.slice("ALL_RED_AFTER_".length);
    if (stateName.endsWith("_GREEN")) return stateName.slice(0, -"_GREEN".length);
    if (stateName.endsWith("_YELLOW")) return stateName.slice(0, -"_YELLOW".length);
    return null;
  }

  _buildSafePrelude(nextSchedule, nowMs) {
    const prevStep = this.schedule.steps[this.stepIndex];
    const firstStep = nextSchedule.steps[0];
    if (!prevStep || prevStep.stateName === firstStep.stateName) return null;
    const prevRoad = IntersectionFSM.stateRoad(prevStep.stateName);
    if (!prevRoad) return null;
    const isGreen = prevStep.stateName.endsWith("_GREEN");
    const isYellow = prevStep.stateName.endsWith("_YELLOW");
    if (!isGreen && !isYellow) return null;
    if (isGreen && prevRoad === firstStep.phaseId) return null;
    const cfgPhase = nextSchedule.phases.find((p) => p.id === prevRoad);
    if (!cfgPhase) return null;

    const prelude = [];
    if (isGreen) {
      if (cfgPhase.yellow > 0) prelude.push({ phase: `${prevRoad}_YELLOW`, durationMs: cfgPhase.yellow * 1000 });
    } else {
      let remainingMs = cfgPhase.yellow * 1000;
      if (prevStep.stateName === `${prevRoad}_YELLOW`) {
        const start = this.cycleStartMs + prevStep.startMs;
        const elapsed = Math.max(0, nowMs - start);
        remainingMs = Math.max(0, prevStep.durationMs - elapsed);
      }
      if (remainingMs > 0) prelude.push({ phase: prevStep.stateName, durationMs: remainingMs });
    }
    if (cfgPhase.allRedAfter > 0) {
      prelude.push({ phase: `ALL_RED_AFTER_${prevRoad}`, durationMs: cfgPhase.allRedAfter * 1000 });
    }
    return prelude.length ? prelude : null;
  }

  static validatePhases(phases) {
    if (!Array.isArray(phases) || phases.length < 2) {
      throw new Error("Danh sách pha đèn phải có ít nhất 2 hướng.");
    }
    const seen = new Set();
    return phases.map((item) => {
      if (!item || typeof item !== "object") {
        throw new Error("Cấu hình pha đèn không hợp lệ.");
      }
      const id = String(item.id || "").trim().toUpperCase();
      if (!id) throw new Error("Mỗi pha đèn phải có id hợp lệ.");
      if (seen.has(id)) throw new Error(`Trùng mã pha đèn: ${id}`);
      seen.add(id);

      const green = item.green;
      const yellow = item.yellow;
      const allRedAfter = item.allRedAfter !== undefined ? item.allRedAfter : item.all_red_after;

      if (!Number.isInteger(green) || green < SIGNAL_LIMITS.green.min || green > SIGNAL_LIMITS.green.max) {
        throw new Error(`Xanh (${id}) phải là số nguyên từ ${SIGNAL_LIMITS.green.min} đến ${SIGNAL_LIMITS.green.max}s.`);
      }
      if (!Number.isInteger(yellow) || yellow < SIGNAL_LIMITS.yellow.min || yellow > SIGNAL_LIMITS.yellow.max) {
        throw new Error(`Vàng (${id}) phải là số nguyên từ ${SIGNAL_LIMITS.yellow.min} đến ${SIGNAL_LIMITS.yellow.max}s.`);
      }
      if (
        !Number.isInteger(allRedAfter) ||
        allRedAfter < SIGNAL_LIMITS.allRedAfter.min ||
        allRedAfter > SIGNAL_LIMITS.allRedAfter.max
      ) {
        throw new Error(
          `Đỏ giải tỏa sau ${id} phải là số nguyên từ ${SIGNAL_LIMITS.allRedAfter.min} đến ${SIGNAL_LIMITS.allRedAfter.max}s.`
        );
      }
      return { id, green, yellow, allRedAfter };
    });
  }

  static buildSchedule(phases) {
    const validated = IntersectionFSM.validatePhases(phases);
    const steps = [];
    const greenStartMs = {};
    let cursorMs = 0;

    validated.forEach((p, phaseIndex) => {
      greenStartMs[p.id] = cursorMs;

      const gMs = p.green * 1000;
      steps.push({
        phaseIndex,
        phaseId: p.id,
        stateName: `${p.id}_GREEN`,
        roadColor: "GREEN",
        startMs: cursorMs,
        endMs: cursorMs + gMs,
        durationMs: gMs,
      });
      cursorMs += gMs;

      const yMs = p.yellow * 1000;
      steps.push({
        phaseIndex,
        phaseId: p.id,
        stateName: `${p.id}_YELLOW`,
        roadColor: "YELLOW",
        startMs: cursorMs,
        endMs: cursorMs + yMs,
        durationMs: yMs,
      });
      cursorMs += yMs;

      if (p.allRedAfter > 0) {
        const rMs = p.allRedAfter * 1000;
        steps.push({
          phaseIndex,
          phaseId: p.id,
          stateName: `ALL_RED_AFTER_${p.id}`,
          roadColor: "RED",
          startMs: cursorMs,
          endMs: cursorMs + rMs,
          durationMs: rMs,
        });
        cursorMs += rMs;
      }
    });

    const redMs = {};
    const redSec = {};
    for (const p of validated) {
      const rMs = cursorMs - (p.green + p.yellow) * 1000;
      redMs[p.id] = rMs;
      redSec[p.id] = rMs / 1000;
    }

    return {
      phases: validated,
      steps,
      totalCycleMs: cursorMs,
      totalCycleSec: cursorMs / 1000,
      greenStartMs,
      redMs,
      redSec,
    };
  }

  static evaluateOffset(schedule, elapsedMs) {
    const total = schedule.totalCycleMs;
    const offset = ((elapsedMs % total) + total) % total;
    let cur = schedule.steps[0];
    for (const step of schedule.steps) {
      if (offset >= step.startMs && offset < step.endMs) {
        cur = step;
        break;
      }
    }

    const roads = {};
    for (const p of schedule.phases) {
      if (p.id === cur.phaseId && (cur.roadColor === "GREEN" || cur.roadColor === "YELLOW")) {
        roads[p.id] = {
          phase: cur.roadColor,
          remainingMs: cur.endMs - offset,
          remainingSec: Math.ceil((cur.endMs - offset) / 1000),
        };
      } else {
        let remMs = ((schedule.greenStartMs[p.id] - offset) % total + total) % total;
        if (remMs === 0) remMs = total;
        roads[p.id] = {
          phase: "RED",
          remainingMs: remMs,
          remainingSec: Math.ceil(remMs / 1000),
        };
      }
    }

    return {
      phase: cur.stateName,
      step: cur,
      cycleElapsedMs: offset,
      totalCycleMs: total,
      roads,
    };
  }

  reset(nowMs = Date.now()) {
    this.pendingSchedule = null;
    this.prelude = null;
    this.cycleStartMs = nowMs;
    this.stepIndex = 0;
    this.stepEndMs = nowMs + this.schedule.steps[0].durationMs;
  }

  advance(nowMs = Date.now()) {
    const changed = [];
    for (;;) {
      if (this.prelude) {
        if (nowMs < this.preludeBoundaryMs) break;
        const boundaryMs = this.preludeBoundaryMs;
        this.prelude.shift();
        if (this.prelude.length) {
          const next = this.prelude[0];
          this.preludeBoundaryMs = boundaryMs + next.durationMs;
          changed.push({ atMs: boundaryMs, phase: next.phase });
        } else {
          // Handoff finished: start the new cycle atomically at the boundary.
          this.prelude = null;
          this.cycleStartMs = boundaryMs;
          this.stepIndex = 0;
          const step = this.schedule.steps[0];
          this.stepEndMs = boundaryMs + step.durationMs;
          changed.push({ atMs: boundaryMs, phase: step.stateName });
        }
        continue;
      }
      if (nowMs < this.stepEndMs) break;
      const boundaryMs = this.stepEndMs;
      if (this.stepIndex + 1 < this.schedule.steps.length) {
        this.stepIndex += 1;
      } else {
        if (this.pendingSchedule) {
          this.schedule = this.pendingSchedule;
          this.pendingSchedule = null;
        }
        this.stepIndex = 0;
        this.cycleStartMs = boundaryMs;
      }
      const step = this.schedule.steps[this.stepIndex];
      this.stepEndMs = boundaryMs + step.durationMs;
      changed.push({ atMs: boundaryMs, phase: step.stateName });
    }
    return changed;
  }

  scheduleConfig(nextPhases, nowMs = Date.now(), applyMode = "next_cycle") {
    const nextSchedule = IntersectionFSM.buildSchedule(nextPhases);
    this.advance(nowMs);

    if (applyMode === "next_cycle") {
      this.pendingSchedule = nextSchedule;
      return { applied: false, pending: true };
    }

    // A safe handoff is already running: swap the target schedule but keep the
    // remaining yellow/all-red wait, so repeated applies never shorten it.
    if (this.prelude) {
      this.schedule = nextSchedule;
      this.pendingSchedule = null;
      return { applied: true, pending: false, handoff: true };
    }

    if (applyMode === "restart") {
      const prelude = this._buildSafePrelude(nextSchedule, nowMs);
      this.schedule = nextSchedule;
      this.pendingSchedule = null;
      if (prelude) {
        this.prelude = prelude;
        this.preludeBoundaryMs = nowMs + prelude[0].durationMs;
        this.cycleStartMs = nowMs;
        this.stepIndex = 0;
        this.stepEndMs = nowMs;
        return { applied: true, pending: false, handoff: true };
      }
      this.cycleStartMs = nowMs;
      this.stepIndex = 0;
      this.stepEndMs = nowMs + nextSchedule.steps[0].durationMs;
      return { applied: true, pending: false, restarted: true };
    }

    // Safe immediate apply: keep current FSM state (clamp elapsed) or advance in order.
    const prevStep = this.schedule.steps[this.stepIndex];
    const prevStepStartMs = this.cycleStartMs + prevStep.startMs;
    const elapsedInStep = Math.max(0, nowMs - prevStepStartMs);

    let targetIdx = -1;
    let clampedElapsed = 0;
    for (let i = 0; i < nextSchedule.steps.length; i += 1) {
      const step = nextSchedule.steps[i];
      if (step.stateName === prevStep.stateName) {
        if (elapsedInStep < step.durationMs) {
          targetIdx = i;
          clampedElapsed = elapsedInStep;
        } else {
          targetIdx = (i + 1) % nextSchedule.steps.length;
          clampedElapsed = 0;
        }
        break;
      }
    }

    if (targetIdx === -1) {
      if (prevStep.stateName.startsWith("ALL_RED_AFTER_")) {
        const ids = nextSchedule.phases.map((p) => p.id);
        const pos = ids.indexOf(prevStep.phaseId);
        if (pos !== -1) {
          const nextId = ids[(pos + 1) % ids.length];
          targetIdx = nextSchedule.steps.findIndex((s) => s.phaseId === nextId && s.roadColor === "GREEN");
        }
      }
      if (targetIdx === -1) targetIdx = 0;
    }

    this.schedule = nextSchedule;
    this.pendingSchedule = null;
    this.stepIndex = targetIdx;
    const targetStep = nextSchedule.steps[targetIdx];
    this.cycleStartMs = nowMs - (targetStep.startMs + clampedElapsed);
    this.stepEndMs = this.cycleStartMs + targetStep.endMs;
    return { applied: true, pending: false };
  }

  _evaluatePrelude(nowMs) {
    const cur = this.prelude[0];
    const remainingCur = Math.max(0, this.preludeBoundaryMs - nowMs);
    const futureMs = this.prelude.slice(1).reduce((sum, item) => sum + item.durationMs, 0);
    const totalHandoffMs = remainingCur + futureMs;
    const curRoad = IntersectionFSM.stateRoad(cur.phase);
    const roads = {};
    for (const p of this.schedule.phases) {
      if (p.id === curRoad && cur.phase.endsWith("_GREEN")) {
        roads[p.id] = { phase: "GREEN", remainingMs: remainingCur, remainingSec: Math.ceil(remainingCur / 1000) };
      } else if (p.id === curRoad && cur.phase.endsWith("_YELLOW")) {
        roads[p.id] = { phase: "YELLOW", remainingMs: remainingCur, remainingSec: Math.ceil(remainingCur / 1000) };
      } else {
        let remMs = totalHandoffMs + (this.schedule.greenStartMs[p.id] || 0);
        if (remMs === 0) remMs = this.schedule.totalCycleMs;
        roads[p.id] = { phase: "RED", remainingMs: remMs, remainingSec: Math.ceil(remMs / 1000) };
      }
    }
    return {
      phase: cur.phase,
      step: this.schedule.steps[0],
      cycleElapsedMs: 0,
      totalCycleMs: this.schedule.totalCycleMs,
      roads,
    };
  }

  evaluateAt(nowMs = Date.now()) {
    this.advance(nowMs);
    if (this.prelude) {
      const ev = this._evaluatePrelude(nowMs);
      return {
        ...ev,
        derived: this.getDerived(),
        pendingConfig: null,
      };
    }
    const elapsedMs = Math.max(0, nowMs - this.cycleStartMs);
    const ev = IntersectionFSM.evaluateOffset(this.schedule, elapsedMs);
    return {
      ...ev,
      derived: this.getDerived(),
      pendingConfig: this.pendingSchedule
        ? {
            phases: this.pendingSchedule.phases,
            derived: {
              totalCycleSec: this.pendingSchedule.totalCycleSec,
              redSec: { ...this.pendingSchedule.redSec },
              redA: this.pendingSchedule.redSec.A,
              redB: this.pendingSchedule.redSec.B,
            },
          }
        : null,
    };
  }

  getDerived() {
    return {
      totalCycleSec: this.schedule.totalCycleSec,
      redSec: { ...this.schedule.redSec },
      redA: this.schedule.redSec.A,
      redB: this.schedule.redSec.B,
    };
  }

  generateTimelineChanges(limitMs) {
    const changes = [];
    let t = 0;
    let seq = 1;
    while (t < limitMs) {
      for (const step of this.schedule.steps) {
        if (t >= limitMs) break;
        changes.push({ at_video_ms: t, phase: step.stateName, seq: seq++ });
        t += step.durationMs;
      }
    }
    return changes;
  }
}

class SignalPanel {
  constructor() {
    this.mode = "timed"; // "timed" or "manual"
    this.currentPhase = "A_GREEN";
    this.timelineId = "timeline_vd3_v1";
    this.videoFilename = "vd3.mp4";

    // Default 2-road config (6 sequential states, cycle = 40s)
    this.greenA = 15;
    this.yellowA = 3;
    this.allRedAfterA = 2;
    this.greenB = 15;
    this.yellowB = 3;
    this.allRedAfterB = 2;

    this.fsm = new IntersectionFSM(this._buildPhasesFromFields(), Date.now());
    this.lastRenderKey = "";

    // Runtime display state
    this.aPhase = "GREEN";
    this.bPhase = "RED";
    this.aRemainingSec = 15;
    this.bRemainingSec = 20;
    this.remainingSec = 15;
    this.derivedRedA = 22;
    this.derivedRedB = 22;
    this.derivedTotalCycle = 40;
    this.hasPendingConfig = false;
    this._hasInputOverride = false;
    this._inputPreviewInvalid = false;
    this.previewDerived = null;

    // Timer state
    this.cycleTimer = null;
    this.manualChanges = [{ at_video_ms: 0, phase: "A_GREEN", seq: 1 }];
    this.hardwareEnabled = false;
    this.hardwarePoll = null;
    this.hardwareBusy = false;
    // Live detection: the server timer owns the phases; this panel only shows them.
    this.serverDriven = false;
    this.warmingUp = false;
    this.phaseBeforeAllYellow = "A_GREEN";

    // DOM Elements
    this.tabTimed = document.getElementById("tabTimed");
    this.tabManual = document.getElementById("tabManual");
    this.timedInputsBox = document.getElementById("timedInputsBox");
    this.manualHintText = document.getElementById("manualHintText");
    this.phaseBadge = document.getElementById("currentPhaseBadge");
    this.derivedTotalEl = document.getElementById("derivedTotalCycle");
    this.derivedRedAEl = document.getElementById("derivedRedA");
    this.derivedRedBEl = document.getElementById("derivedRedB");
    this.pendingNoticeEl = document.getElementById("pendingConfigNotice");
    this.validationErrorEl = document.getElementById("timedValidationError");
    this.applyTimedBtn = document.getElementById("applyTimedBtn");

    this.bulbARed = document.getElementById("bulbA_red");
    this.bulbAYellow = document.getElementById("bulbA_yellow");
    this.bulbAGreen = document.getElementById("bulbA_green");
    this.bulbBRed = document.getElementById("bulbB_red");
    this.bulbBYellow = document.getElementById("bulbB_yellow");
    this.bulbBGreen = document.getElementById("bulbB_green");

    this.countARed = document.getElementById("bulbA_red_count");
    this.countAYellow = document.getElementById("bulbA_yellow_count");
    this.countAGreen = document.getElementById("bulbA_green_count");
    this.countBRed = document.getElementById("bulbB_red_count");
    this.countBYellow = document.getElementById("bulbB_yellow_count");
    this.countBGreen = document.getElementById("bulbB_green_count");

    // Initialize from DOM inputs if present, starting cleanly at A_GREEN.
    this.applyTimedConfig("restart");
    this._bindDerivedInputs();
    this.checkExistingHardware();
  }

  _buildPhasesFromFields(
    greenA = this.greenA,
    yellowA = this.yellowA,
    allRedAfterA = this.allRedAfterA,
    greenB = this.greenB,
    yellowB = this.yellowB,
    allRedAfterB = this.allRedAfterB
  ) {
    return [
      { id: "A", green: greenA, yellow: yellowA, allRedAfter: allRedAfterA },
      { id: "B", green: greenB, yellow: yellowB, allRedAfter: allRedAfterB },
    ];
  }

  _bindDerivedInputs() {
    const ids = [
      "inputGreenA",
      "inputYellowA",
      "inputAllRedAfterA",
      "inputGreenB",
      "inputYellowB",
      "inputAllRedAfterB",
    ];
    ids.forEach((id) => {
      const el = document.getElementById(id);
      if (el && typeof el.addEventListener === "function") {
        const handler = () => this.previewDerivedFromInputs();
        el.addEventListener("input", handler);
        el.addEventListener("change", handler);
      }
    });
  }

  _readRawInput(id, fallback) {
    const el = document.getElementById(id);
    if (!el) return { empty: false, value: fallback };
    const raw = String(el.value ?? "").trim();
    if (raw === "") return { empty: true, value: NaN };
    if (!/^-?\d+$/.test(raw)) return { empty: false, value: NaN };
    return { empty: false, value: parseInt(raw, 10) };
  }

  _readStrictInt(id, fallback) {
    return this._readRawInput(id, fallback).value;
  }

  previewDerivedFromInputs() {
    const fields = [
      this._readRawInput("inputGreenA", this.greenA),
      this._readRawInput("inputYellowA", this.yellowA),
      this._readRawInput("inputAllRedAfterA", this.allRedAfterA),
      this._readRawInput("inputGreenB", this.greenB),
      this._readRawInput("inputYellowB", this.yellowB),
      this._readRawInput("inputAllRedAfterB", this.allRedAfterB),
    ];

    if (fields.some((f) => f.empty)) {
      this._hasInputOverride = true;
      this._inputPreviewInvalid = true;
      this.previewDerived = null;
      this._showValidationError("");
      this._renderDerivedSummary("missing");
      return false;
    }

    const [greenA, yellowA, allRedAfterA, greenB, yellowB, allRedAfterB] = fields.map((f) => f.value);
    const candidatePhases = this._buildPhasesFromFields(
      greenA,
      yellowA,
      allRedAfterA,
      greenB,
      yellowB,
      allRedAfterB
    );
    let schedule;
    try {
      schedule = IntersectionFSM.buildSchedule(candidatePhases);
      this._showValidationError("");
    } catch (err) {
      this._hasInputOverride = true;
      this._inputPreviewInvalid = true;
      this.previewDerived = null;
      this._showValidationError(err.message);
      this._renderDerivedSummary("invalid");
      return false;
    }

    const isDirty =
      greenA !== this.greenA ||
      yellowA !== this.yellowA ||
      allRedAfterA !== this.allRedAfterA ||
      greenB !== this.greenB ||
      yellowB !== this.yellowB ||
      allRedAfterB !== this.allRedAfterB;

    this._inputPreviewInvalid = false;
    this._hasInputOverride = isDirty;
    this.previewDerived = isDirty
      ? {
          totalCycle: schedule.totalCycleSec,
          redA: schedule.redSec.A,
          redB: schedule.redSec.B,
        }
      : null;
    this._renderDerivedSummary();
    return true;
  }

  _showValidationError(message) {
    if (!this.validationErrorEl) return;
    if (message) {
      this.validationErrorEl.textContent = message;
      this.validationErrorEl.style.display = "block";
    } else {
      this.validationErrorEl.textContent = "";
      this.validationErrorEl.style.display = "none";
    }
  }

  _renderDerivedSummary(previewState = null) {
    if (this._hasInputOverride) {
      if (this.previewDerived) {
        if (this.derivedTotalEl) this.derivedTotalEl.textContent = `${this.previewDerived.totalCycle}s`;
        if (this.derivedRedAEl) this.derivedRedAEl.textContent = `${this.previewDerived.redA}s`;
        if (this.derivedRedBEl) this.derivedRedBEl.textContent = `${this.previewDerived.redB}s`;
      } else {
        if (this.derivedTotalEl) this.derivedTotalEl.textContent = "--";
        if (this.derivedRedAEl) this.derivedRedAEl.textContent = "--";
        if (this.derivedRedBEl) this.derivedRedBEl.textContent = "--";
      }
      if (this.pendingNoticeEl) {
        if (this.previewDerived) {
          this.pendingNoticeEl.style.display = "block";
          this.pendingNoticeEl.textContent = "Đã tự tính — bấm Áp Dụng Ngay để bắt đầu chạy trên đèn.";
        } else if (previewState === "missing" || this._inputPreviewInvalid) {
          const showingError = this.validationErrorEl && this.validationErrorEl.style.display === "block";
          if (showingError) {
            this.pendingNoticeEl.style.display = "none";
          } else {
            this.pendingNoticeEl.style.display = "block";
            this.pendingNoticeEl.textContent = "Nhập đủ 6 thông số để tự tính đèn Đỏ A / Đỏ B.";
          }
        } else {
          this.pendingNoticeEl.style.display = "none";
        }
      }
    } else {
      if (this.derivedTotalEl) this.derivedTotalEl.textContent = `${this.derivedTotalCycle}s`;
      if (this.derivedRedAEl) this.derivedRedAEl.textContent = `${this.derivedRedA}s`;
      if (this.derivedRedBEl) this.derivedRedBEl.textContent = `${this.derivedRedB}s`;
      if (this.pendingNoticeEl) {
        this.pendingNoticeEl.style.display = this.hasPendingConfig ? "block" : "none";
        if (this.hasPendingConfig) {
          this.pendingNoticeEl.textContent = "Đang chờ áp dụng cấu hình mới ở đầu chu kỳ kế tiếp...";
        }
      }
    }
    if (this.applyTimedBtn) {
      this.applyTimedBtn.disabled = Boolean(this._inputPreviewInvalid);
    }
  }

  _syncDerivedFromFsm(evalState) {
    if (evalState?.derived) {
      this.derivedTotalCycle = evalState.derived.totalCycleSec;
      this.derivedRedA = evalState.derived.redA;
      this.derivedRedB = evalState.derived.redB;
    }
    this.hasPendingConfig = Boolean(evalState?.pendingConfig);
    this._renderDerivedSummary();
  }

  _applyEvalState(evalState, forceRender = false) {
    this.currentPhase = evalState.phase;
    const roadA = evalState.roads.A;
    const roadB = evalState.roads.B;
    this.aPhase = roadA.phase;
    this.bPhase = roadB.phase;
    this.aRemainingSec = roadA.remainingSec;
    this.bRemainingSec = roadB.remainingSec;
    this.remainingSec = Math.min(this.aRemainingSec, this.bRemainingSec);
    this._syncDerivedFromFsm(evalState);

    const renderKey = `${this.mode}|${this.currentPhase}|${this.aRemainingSec}|${this.bRemainingSec}|${this.hasPendingConfig}`;
    if (forceRender || renderKey !== this.lastRenderKey) {
      this.lastRenderKey = renderKey;
      this._renderBulbs();
    }
  }

  _syncRoadPhasesFromCurrent() {
    const roads = roadsForPhase(this.currentPhase);
    if (roads) {
      [this.aPhase, this.bPhase] = roads;
    }
  }

  _tickTimedCycle(nowMs = Date.now()) {
    if (this.mode !== "timed" || this.hardwareEnabled || this.serverDriven) return;
    const ev = this.fsm.evaluateAt(nowMs);
    this._applyEvalState(ev);
  }

  setMode(mode) {
    this.mode = mode;
    const container = document.getElementById("trafficLightsContainer");
    const allYellowButton = document.getElementById("manualAllYellowButton");
    if (allYellowButton) allYellowButton.style.display = mode === "manual" ? "inline-flex" : "none";
    if (mode === "timed") {
      this.tabTimed.classList.add("active");
      this.tabManual.classList.remove("active");
      this.timedInputsBox.style.display = "flex";
      this.manualHintText.style.display = "none";
      if (container) container.classList.remove("mode-manual");
      if (this.serverDriven) {
        this._sendServerConfig("immediate");
        return;
      }
      if (this.hardwareEnabled) {
        this.sendHardwareAuto("immediate").catch((e) => this.showHardwareStatus(`Lỗi Arduino: ${e.message}`));
        return;
      }
      this.fsm.reset(Date.now());
      this._applyEvalState(this.fsm.evaluateAt(Date.now()), true);
      this.startTimedCycle();
    } else {
      this.tabTimed.classList.remove("active");
      this.tabManual.classList.add("active");
      this.timedInputsBox.style.display = "none";
      this.manualHintText.style.display = "block";
      if (container) container.classList.add("mode-manual");
      this.hasPendingConfig = false;
      this._renderDerivedSummary();
      this.stopTimedCycle();
      this._clearAllCounts();
      if (this.serverDriven) this._sendServerConfig();
      else if (this.hardwareEnabled) {
        this.hardwareRequest({ action: "manual", phase: this._normalizeManualPhase() }).catch((e) =>
          this.showHardwareStatus(`Lỗi Arduino: ${e.message}`)
        );
      }
    }
  }

  applyTimedConfig(applyMode = "restart", nowMs = Date.now()) {
    const mode = applyMode === "next_cycle" ? "next_cycle" : applyMode === "immediate" ? "immediate" : "restart";
    const greenA = this._readStrictInt("inputGreenA", this.greenA);
    const yellowA = this._readStrictInt("inputYellowA", this.yellowA);
    const allRedAfterA = this._readStrictInt("inputAllRedAfterA", this.allRedAfterA);
    const greenB = this._readStrictInt("inputGreenB", this.greenB);
    const yellowB = this._readStrictInt("inputYellowB", this.yellowB);
    const allRedAfterB = this._readStrictInt("inputAllRedAfterB", this.allRedAfterB);

    const candidatePhases = this._buildPhasesFromFields(
      greenA,
      yellowA,
      allRedAfterA,
      greenB,
      yellowB,
      allRedAfterB
    );
    try {
      IntersectionFSM.validatePhases(candidatePhases);
      this._showValidationError("");
    } catch (err) {
      this._hasInputOverride = true;
      this._inputPreviewInvalid = true;
      this.previewDerived = null;
      this._showValidationError(err.message);
      this._renderDerivedSummary("invalid");
      return false;
    }

    this._hasInputOverride = false;
    this._inputPreviewInvalid = false;
    this.previewDerived = null;

    this.greenA = greenA;
    this.yellowA = yellowA;
    this.allRedAfterA = allRedAfterA;
    this.greenB = greenB;
    this.yellowB = yellowB;
    this.allRedAfterB = allRedAfterB;

    if (this.serverDriven) {
      if (this.mode === "timed") this._sendServerConfig(mode);
      return true;
    }
    if (this.hardwareEnabled) {
      this.stopTimedCycle();
      if (this.mode === "timed") {
        this.sendHardwareAuto(mode).catch((e) => this.showHardwareStatus(`Lỗi Arduino: ${e.message}`));
      }
      return true;
    }
    if (this.mode === "timed") {
      if (!this.cycleTimer && mode !== "next_cycle") {
        this.fsm = new IntersectionFSM(candidatePhases, nowMs);
      } else {
        this.fsm.scheduleConfig(candidatePhases, nowMs, mode);
      }
      this._applyEvalState(this.fsm.evaluateAt(nowMs), true);
      this.startTimedCycle();
    }
    return true;
  }

  syncToVideoTime(seconds) {
    if (this.hardwareEnabled) return;
    if (this.mode === "manual") {
      const atMs = Math.round(Math.max(0, seconds) * 1000);
      const change = [...this.manualChanges]
        .sort((a, b) => a.at_video_ms - b.at_video_ms)
        .filter((item) => item.at_video_ms <= atMs)
        .at(-1);
      if (change) {
        this.currentPhase = change.phase;
        this._syncRoadPhasesFromCurrent();
        this._renderBulbs();
      }
      return;
    }
    const elapsedMs = Math.round(Math.max(0, seconds) * 1000);
    const ev = IntersectionFSM.evaluateOffset(this.fsm.schedule, elapsedMs);
    this._applyEvalState({ ...ev, derived: this.fsm.getDerived(), pendingConfig: null }, true);
  }

  startTimedCycle() {
    this.stopTimedCycle();
    if (this.hardwareEnabled || this.serverDriven) return;
    // Fast poll driven strictly by Date.now() delta to avoid timer drift.
    this.cycleTimer = setInterval(() => this._tickTimedCycle(), 100);
  }

  stopTimedCycle() {
    if (this.cycleTimer) {
      clearInterval(this.cycleTimer);
      this.cycleTimer = null;
    }
  }

  // Both-yellow button: suspend violation checks while detection continues.
  toggleAllYellow() {
    if (this.currentPhase === "ALL_YELLOW") {
      this.setPhase(this.phaseBeforeAllYellow);
      return;
    }
    if (["A_GREEN", "A_YELLOW", "B_GREEN", "B_YELLOW"].includes(this.currentPhase)) {
      this.phaseBeforeAllYellow = this.currentPhase;
    }
    this.setPhase("ALL_YELLOW");
  }

  _renderAllYellowButton() {
    const button = document.getElementById("manualAllYellowButton");
    if (!button) return;
    const paused = this.currentPhase === "ALL_YELLOW";
    button.disabled = false;
    button.setAttribute("aria-pressed", String(paused));
    if (this.serverDriven) {
      button.textContent = paused ? "Bật lại xử lý vi phạm" : "Cả hai vàng · tạm ngưng xử lý vi phạm";
    } else {
      button.textContent = paused ? "Bỏ cả hai vàng" : "Cả hai vàng";
    }
  }

  setPhase(phase, durationSec = null) {
    if (this.serverDriven) {
      if (this.mode === "manual") {
        this.currentPhase = phase;
        this._syncRoadPhasesFromCurrent();
        this._renderBulbs();
        this._sendServerConfig();
      }
      return;
    }
    if (this.hardwareEnabled) {
      if (this.mode === "manual") {
        this.currentPhase = phase;
        this._syncRoadPhasesFromCurrent();
        this._renderBulbs();
        this.hardwareRequest({ action: "manual", phase }).catch(() => {});
      }
      return;
    }
    this.currentPhase = phase;
    this._syncRoadPhasesFromCurrent();
    if (durationSec !== null) {
      this.remainingSec = durationSec;
      this.aRemainingSec = durationSec;
      this.bRemainingSec = durationSec;
    }
    this._renderBulbs();
  }

  onBulbClick(road, color) {
    if (this.mode === "timed") {
      alert(
        "Đang ở chế độ Tự Động. Vui lòng bấm vào tab '👆 Chuyển Đèn Thủ Công' để điều khiển trực tiếp bằng chuột."
      );
      return;
    }

    // Manual switching logic with strict safety: Never A and B green concurrently
    if (road === "A") {
      if (color === "green") {
        this.setPhase("A_GREEN");
      } else if (color === "yellow") {
        if (this.currentPhase === "ALL_YELLOW") this.setPhase("B_YELLOW");
        else this.setPhase(this.currentPhase === "B_YELLOW" ? "ALL_YELLOW" : "A_YELLOW");
      } else if (color === "red") {
        this.setPhase("B_GREEN");
      }
    } else if (road === "B") {
      if (color === "green") {
        this.setPhase("B_GREEN");
      } else if (color === "yellow") {
        if (this.currentPhase === "ALL_YELLOW") this.setPhase("A_YELLOW");
        else this.setPhase(this.currentPhase === "A_YELLOW" ? "ALL_YELLOW" : "B_YELLOW");
      } else if (color === "red") {
        this.setPhase("A_GREEN");
      }
    }
  }

  _clearAllCounts() {
    [
      this.countARed,
      this.countAYellow,
      this.countAGreen,
      this.countBRed,
      this.countBYellow,
      this.countBGreen,
    ].forEach((el) => el && (el.textContent = ""));
  }

  _renderSingleRoad(prefix, color, remainingSec, isTimed, flashingYellow) {
    const bulbRed = this[`bulb${prefix}Red`];
    const bulbYellow = this[`bulb${prefix}Yellow`];
    const bulbGreen = this[`bulb${prefix}Green`];
    const countRed = this[`count${prefix}Red`];
    const countYellow = this[`count${prefix}Yellow`];
    const countGreen = this[`count${prefix}Green`];
    const secStr = isTimed && remainingSec > 0 ? String(remainingSec) : "";

    if (color === "GREEN") {
      if (bulbGreen) bulbGreen.classList.add("active");
      if (countGreen) countGreen.textContent = secStr;
    } else if (color === "YELLOW") {
      if (bulbYellow) {
        bulbYellow.classList.add("active");
        if (flashingYellow) bulbYellow.classList.add("flashing");
      }
      if (countYellow) countYellow.textContent = secStr;
    } else if (color === "RED") {
      if (bulbRed) bulbRed.classList.add("active");
      if (countRed) countRed.textContent = secStr;
    }
  }

  _renderBulbs() {
    [
      this.bulbARed,
      this.bulbAYellow,
      this.bulbAGreen,
      this.bulbBRed,
      this.bulbBYellow,
      this.bulbBGreen,
    ].forEach((b) => b && b.classList.remove("active"));
    [this.bulbAYellow, this.bulbBYellow].forEach((b) => b && b.classList.remove("flashing"));
    this._clearAllCounts();

    const isTimed = this.mode === "timed";
    if (this.currentPhase !== "UNKNOWN") {
      const roads = roadsForPhase(this.currentPhase) || [this.aPhase, this.bPhase];
      const [aColor, bColor] = roads;
      // Only manual ALL_YELLOW flashes.
      const flashing = this.currentPhase === "ALL_YELLOW";
      this._renderSingleRoad("A", aColor, this.aRemainingSec, isTimed, flashing);
      this._renderSingleRoad("B", bColor, this.bRemainingSec, isTimed, flashing);
    }

    this._renderAllYellowButton();
    if (this.phaseBadge) {
      this.phaseBadge.textContent = this.currentPhase;
      this.phaseBadge.className =
        "violation-badge " +
        (this.currentPhase === "UNKNOWN"
          ? "badge-blue"
          : this.currentPhase.includes("GREEN")
          ? "badge-green"
          : this.currentPhase.includes("YELLOW")
          ? "badge-yellow"
          : "badge-red");
    }
  }

  _normalizeManualPhase() {
    const allowed = new Set(["A_GREEN", "A_YELLOW", "B_GREEN", "B_YELLOW", "ALL_YELLOW"]);
    return allowed.has(this.currentPhase) ? this.currentPhase : "ALL_YELLOW";
  }

  serverConfig(applyMode = "next_cycle") {
    if (this.mode === "manual") {
      return { mode: "manual", phase: this._normalizeManualPhase() };
    }
    const mode = applyMode === "restart" ? "restart" : applyMode === "immediate" ? "immediate" : "next_cycle";
    return {
      mode: "timed",
      apply_mode: mode,
      green_a: this.greenA,
      yellow_a: this.yellowA,
      all_red_after_a: this.allRedAfterA,
      green_b: this.greenB,
      yellow_b: this.yellowB,
      all_red_after_b: this.allRedAfterB,
    };
  }

  setServerDriven(on) {
    this.serverDriven = on;
    if (on) {
      this.stopTimedCycle();
      if (this.hardwareEnabled) {
        const port = document.getElementById("arduinoPort")?.value?.trim()?.toUpperCase();
        if (port) this.showHardwareStatus(`${port}: theo timer nhận diện`);
      }
    } else {
      this.warmingUp = false;
    }
    this._renderAllYellowButton();
  }

  _sendServerConfig(applyMode = "next_cycle") {
    if (typeof app !== "undefined" && app) app.sendSignalConfig(this.serverConfig(applyMode));
  }

  applyServerState(signal) {
    if (!signal) return;
    this.currentPhase = signal.phase;
    this.warmingUp = Boolean(signal.warming_up);
    if (signal.roads?.A && signal.roads?.B) {
      this.aPhase = signal.roads.A.phase;
      this.bPhase = signal.roads.B.phase;
      this.aRemainingSec = Math.ceil((signal.roads.A.remaining_ms || 0) / 1000);
      this.bRemainingSec = Math.ceil((signal.roads.B.remaining_ms || 0) / 1000);
      this.remainingSec = Math.min(this.aRemainingSec, this.bRemainingSec);
    } else {
      this._syncRoadPhasesFromCurrent();
      this.remainingSec = Math.ceil((signal.remaining_ms || 0) / 1000);
      this.aRemainingSec = this.remainingSec;
      this.bRemainingSec = this.remainingSec;
    }
    if (signal.derived) {
      if (signal.derived.total_cycle_sec != null) this.derivedTotalCycle = signal.derived.total_cycle_sec;
      if (signal.derived.red_a != null) this.derivedRedA = signal.derived.red_a;
      if (signal.derived.red_b != null) this.derivedRedB = signal.derived.red_b;
    }
    this.hasPendingConfig = Boolean(signal.pending_config);
    this._renderDerivedSummary();
    this._renderBulbs();
  }

  async hardwareRequest(payload) {
    if (this.serverDriven && (payload.action === "auto" || payload.action === "manual")) return {};
    const response = await fetch("/api/arduino/signal/", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(payload),
    });
    const result = await response.json();
    if (!response.ok) throw new Error(result.error || `HTTP ${response.status}`);
    if (result.connected && result.phase) this.applyHardwareState(result);
    return result;
  }

  async toggleHardware() {
    if (this.hardwareEnabled) {
      this.hardwareEnabled = false;
      clearInterval(this.hardwarePoll);
      this.hardwarePoll = null;
      try {
        await this.hardwareRequest({ action: "disconnect" });
      } catch (e) {
        console.warn(e);
      }
      this.showHardwareStatus("Mô phỏng trên web");
      if (typeof app !== "undefined" && app?.selectedSourceType === "live") {
        if (!this.serverDriven) {
          this.currentPhase = "UNKNOWN";
          this._renderBulbs();
        }
      } else {
        this.applyTimedConfig("immediate");
      }
      return;
    }
    const port = document.getElementById("arduinoPort")?.value?.trim()?.toUpperCase();
    if (!port) {
      this.showHardwareStatus("Vui lòng nhập cổng COM của Arduino (vd: COM7)");
      return;
    }
    const desiredMode = this.mode;
    const desiredTiming = {
      action: "auto",
      apply_mode: "immediate",
      green_a: this.greenA,
      yellow_a: this.yellowA,
      all_red_after_a: this.allRedAfterA,
      green_b: this.greenB,
      yellow_b: this.yellowB,
      all_red_after_b: this.allRedAfterB,
    };
    let connected = false;
    try {
      this.showHardwareStatus("Đang kết nối...");
      await this.hardwareRequest({ action: "connect", port });
      connected = true;
      this.hardwareEnabled = true;
      this.stopTimedCycle();
      document.getElementById("arduinoConnectButton").textContent = "Ngắt kết nối";
      if (desiredMode === "timed") await this.hardwareRequest(desiredTiming);
      else await this.hardwareRequest({ action: "manual", phase: this._normalizeManualPhase() });
      this.hardwarePoll = setInterval(() => this.pollHardware(), 500);
    } catch (e) {
      this.hardwareEnabled = false;
      clearInterval(this.hardwarePoll);
      this.hardwarePoll = null;
      if (connected) {
        try {
          await this.hardwareRequest({ action: "disconnect" });
        } catch (err) {
          console.warn(err);
        }
      }
      this.showHardwareStatus(`Lỗi Arduino: ${e.message}`);
    }
  }

  showHardwareStatus(message) {
    const el = document.getElementById("arduinoStatus");
    if (el) el.textContent = message;
    const button = document.getElementById("arduinoConnectButton");
    if (button && !this.hardwareEnabled) button.textContent = "Kết nối";
  }

  async sendHardwareAuto(applyMode = "restart") {
    const mode = applyMode === "next_cycle" ? "next_cycle" : applyMode === "immediate" ? "immediate" : "restart";
    return this.hardwareRequest({
      action: "auto",
      apply_mode: mode,
      green_a: this.greenA,
      yellow_a: this.yellowA,
      all_red_after_a: this.allRedAfterA,
      green_b: this.greenB,
      yellow_b: this.yellowB,
      all_red_after_b: this.allRedAfterB,
    });
  }

  async checkExistingHardware() {
    try {
      const response = await fetch("/api/arduino/signal/");
      const state = await response.json();
      if (!response.ok) return;
      if (!state.connected) {
        const ports = state.ports || [];
        const portListEl = document.getElementById("arduinoPortList");
        if (portListEl && typeof document.createElement === "function") {
          portListEl.innerHTML = "";
          ports.forEach((item) => {
            const opt = document.createElement("option");
            opt.value = item.port;
            opt.label = item.description || item.port;
            portListEl.appendChild(opt);
          });
        }
        const usbPort = ports.find(
          (item) =>
            !/Bluetooth/i.test(item.description || "") &&
            /USB|Arduino|CH340|CP210|FTDI/i.test(item.description || "")
        );
        if (usbPort) document.getElementById("arduinoPort").value = usbPort.port;
        return;
      }
      this.hardwareEnabled = true;
      this.stopTimedCycle();
      document.getElementById("arduinoPort").value = state.port;
      document.getElementById("arduinoConnectButton").textContent = "Ngắt kết nối";
      this.applyHardwareState(state);
      this.hardwarePoll = setInterval(() => this.pollHardware(), 500);
    } catch (e) {
      console.warn("Arduino status unavailable", e);
    }
  }

  async pollHardware() {
    if (!this.hardwareEnabled || this.hardwareBusy || this.serverDriven) return;
    this.hardwareBusy = true;
    try {
      const response = await fetch("/api/arduino/signal/");
      const state = await response.json();
      if (!response.ok) throw new Error(state.error || `HTTP ${response.status}`);
      if (!state.connected) throw new Error("Đã mất kết nối USB");
      this.applyHardwareState(state);
    } catch (e) {
      clearInterval(this.hardwarePoll);
      this.hardwarePoll = null;
      this.hardwareEnabled = false;
      this.stopTimedCycle();
      if (!this.serverDriven) {
        this.currentPhase = "UNKNOWN";
        this._renderBulbs();
      }
      this.showHardwareStatus(`Lỗi Arduino: ${e.message}`);
    } finally {
      this.hardwareBusy = false;
    }
  }

  applyHardwareState(state) {
    if (this.serverDriven) {
      this.showHardwareStatus(`${state.port}: theo timer nhận diện`);
      return;
    }
    if (state.green_a != null) this.greenA = state.green_a;
    if (state.yellow_a != null) this.yellowA = state.yellow_a;
    if (state.all_red_after_a != null) this.allRedAfterA = state.all_red_after_a;
    if (state.green_b != null) this.greenB = state.green_b;
    if (state.yellow_b != null) this.yellowB = state.yellow_b;
    if (state.all_red_after_b != null) this.allRedAfterB = state.all_red_after_b;
    if (state.red_a != null) this.derivedRedA = state.red_a;
    if (state.red_b != null) this.derivedRedB = state.red_b;
    if (state.total_cycle_sec != null) this.derivedTotalCycle = state.total_cycle_sec;
    this.hasPendingConfig = Boolean(state.has_pending);

    const reportedMode = state.mode === "auto" ? "timed" : "manual";
    if (reportedMode !== this.mode) {
      this.mode = reportedMode;
      this.tabTimed.classList[reportedMode === "timed" ? "add" : "remove"]("active");
      this.tabManual.classList[reportedMode === "manual" ? "add" : "remove"]("active");
      this.timedInputsBox.style.display = reportedMode === "timed" ? "flex" : "none";
      this.manualHintText.style.display = reportedMode === "manual" ? "block" : "none";
      const allYellowButton = document.getElementById("manualAllYellowButton");
      if (allYellowButton) allYellowButton.style.display = reportedMode === "manual" ? "inline-flex" : "none";
      const container = document.getElementById("trafficLightsContainer");
      if (container) container.classList[reportedMode === "manual" ? "add" : "remove"]("mode-manual");
    }
    this.currentPhase = state.phase;
    this._syncRoadPhasesFromCurrent();
    if (state.a_remaining_ms != null && state.b_remaining_ms != null) {
      this.aRemainingSec = Math.ceil(state.a_remaining_ms / 1000);
      this.bRemainingSec = Math.ceil(state.b_remaining_ms / 1000);
      this.remainingSec = Math.min(this.aRemainingSec, this.bRemainingSec);
    } else {
      this.remainingSec = Math.ceil((state.remaining_ms || 0) / 1000);
      this.aRemainingSec = this.remainingSec;
      this.bRemainingSec = this.remainingSec;
    }
    this._renderDerivedSummary();
    this.showHardwareStatus(`${state.port}: ${state.mode === "auto" ? "Tự động" : "Thủ công"}`);
    this._renderBulbs();
  }

  async saveTimelineToBackend() {
    try {
      let changes = this.mode === "manual" ? [...this.manualChanges] : [];
      if (this.mode === "timed") {
        const durationMs =
          typeof app !== "undefined" && app?.player?.video?.duration
            ? Math.ceil(app.player.video.duration * 1000)
            : 300000;
        const limitMs = Math.max(300000, durationMs);
        changes = this.fsm.generateTimelineChanges(limitMs);
      }

      const response = await fetch("/api/signal-timelines/", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          video_id: this.videoFilename,
          timeline_id: this.timelineId,
          mode: this.mode,
          changes: changes,
        }),
      });
      return response.ok;
    } catch (e) {
      console.warn("Could not sync timeline to backend:", e);
      return false;
    }
  }
}
