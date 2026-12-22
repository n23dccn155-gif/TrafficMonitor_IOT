/**
 * Traffic Signal Visual Panel & Arduino Hardware Sync.
 * Depends on signal-fsm.js (IntersectionFSM, roadsForPhase) loaded first.
 */

class SignalPanel {
  constructor() {
    this.mode = "timed"; // "timed" or "manual"
    this.currentPhase = "A_GREEN";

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

    // Timer & hardware state
    this.cycleTimer = null;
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

  setServerDriven(on, drivesArduino = true) {
    this.serverDriven = on;
    this.serverDrivesArduino = on && drivesArduino;
    if (on) {
      this.stopTimedCycle();
      if (this.hardwareEnabled) {
        const port = document.getElementById("arduinoPort")?.value?.trim()?.toUpperCase();
        if (port) this.applyHardwareState({ port });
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
      this.showHardwareStatus(this.serverDrivesArduino
        ? `${state.port}: theo timer nhận diện`
        : `${state.port}: chạy riêng với đèn web`);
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
}
