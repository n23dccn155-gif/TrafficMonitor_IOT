/**
 * Pure Single-Axis N-Phase Traffic Signal FSM (zero DOM dependency).
 * Built on an extensible Array of Phases:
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
 * timer drift, and buffers live config changes in pendingSchedule or runs a safe
 * yellow -> all-red handoff prelude before restarting.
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
