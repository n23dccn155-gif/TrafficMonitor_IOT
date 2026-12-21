/**
 * Main Application Orchestrator for TrafficMonitor IoT.
 * Implements the 3-step linear flow:
 * Step 1: Chọn Nguồn (Central Modal)
 * Step 2: Vẽ Quy Ước Đường (Frozen Frame 0s on Viewport Canvas)
 * Step 3: Giám Sát Tự Động (Video Player + Real-time Overlay + Latest Violation + Scrollable History)
 */

class Application {
  constructor() {
    this.currentStep = 1;
    this.selectedSourceType = "mp4"; // "mp4" or "live"
    this.currentVideo = "vd3.mp4";
    this.currentTrackingRunId = null;
    this.currentSceneId = null;
    this.currentRuleRunId = null;
    this.isSaving = false;
    this._isSeekingSlider = false;
    this._pendingSeekEpoch = null;
    this._mp4Playback = null;
    this._mp4ControlsBound = false;

    // Components
    this.player = null;
    this.signalPanel = null;
    this.editor = null;
    this.eventsManager = null;
  }

  _isStreamMode() {
    return this.selectedSourceType === "live" || this.selectedSourceType === "mp4";
  }

  setupComponents() {
    // Create the components synchronously so inline onclick handlers can rely on
    // the global references even before the async init() finishes loading data.
    if (this.player) return;
    this.player = new VideoCanvasPlayer("mainVideo", "overlayCanvas");
    this.signalPanel = new SignalPanel();
    this.editor = new RoadConventionEditor("editorCanvas");
    this.eventsManager = new ViolationEventsManager(this.player);
    this.eventsManager.onSeekRequest = (timestampMs) => {
      if (this.selectedSourceType === "mp4" && this.currentStep === 3) {
        this.seekMp4Playback(Math.max(0, (timestampMs || 0) - 1500));
      }
    };
    this._bindMp4PlaybackControls();
  }

  _bindMp4PlaybackControls() {
    if (this._mp4ControlsBound || typeof document === "undefined") return;
    const slider = document.getElementById("mp4SeekSlider");
    if (!slider || typeof slider.addEventListener !== "function") return;
    this._mp4ControlsBound = true;
    const beginDrag = () => {
      this._isSeekingSlider = true;
    };
    slider.addEventListener("pointerdown", beginDrag);
    slider.addEventListener("mousedown", beginDrag);
    slider.addEventListener("touchstart", beginDrag);
    // While dragging, only preview the timecode locally without spamming the server.
    slider.addEventListener("input", () => {
      this._isSeekingSlider = true;
      this._updateMp4TimeLabel(Number(slider.value) || 0, Number(slider.max) || 0);
    });
    // Send exactly one seek command when the user clicks or releases the slider.
    slider.addEventListener("change", () => {
      const targetMs = Math.max(0, Math.round(Number(slider.value) || 0));
      this._isSeekingSlider = false;
      this.seekMp4Playback(targetMs);
    });
  }

  _formatPlaybackMs(ms) {
    const safe = Math.max(0, Number(ms) || 0);
    const totalTenths = Math.floor(safe / 100);
    const tenths = totalTenths % 10;
    const totalSec = Math.floor(totalTenths / 10);
    const sec = totalSec % 60;
    const min = Math.floor(totalSec / 60);
    return `${String(min).padStart(2, "0")}:${String(sec).padStart(2, "0")}.${tenths}`;
  }

  _updateMp4TimeLabel(currentMs, durationMs) {
    const timeEl = document.getElementById("mp4PlaybackTime");
    if (timeEl) {
      timeEl.textContent = `${this._formatPlaybackMs(currentMs)} / ${this._formatPlaybackMs(durationMs)}`;
    }
  }

  _applyMp4PlaybackState(playback) {
    if (!playback) return;
    this._mp4Playback = playback;
    const btn = document.getElementById("mp4PlayPauseBtn");
    if (btn) {
      if (playback.ended) btn.textContent = "▶ Phát lại";
      else if (playback.paused) btn.textContent = "▶ Tiếp tục";
      else btn.textContent = "⏸ Tạm dừng";
    }
    const durationMs = Math.max(0, Number(playback.duration_ms) || 0);
    const currentMs = Math.max(0, Math.min(durationMs || Number(playback.current_ms) || 0, Number(playback.current_ms) || 0));
    const slider = document.getElementById("mp4SeekSlider");
    if (slider) {
      slider.max = String(Math.max(1, durationMs));
    }
    const epoch = Number(playback.seek_epoch) || 0;
    if (this._pendingSeekEpoch != null && epoch >= this._pendingSeekEpoch) {
      this._pendingSeekEpoch = null;
    }
    if (!this._isSeekingSlider && this._pendingSeekEpoch == null) {
      if (slider) slider.value = String(currentMs);
      this._updateMp4TimeLabel(currentMs, durationMs);
    }
  }

  async sendMp4PlaybackCommand(payload) {
    if (this.selectedSourceType !== "mp4" || this.currentStep !== 3) return null;
    try {
      const res = await fetch("/api/live/playback/", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(payload),
      });
      const data = await res.json();
      if (!res.ok) throw new Error(data.error || "Không điều khiển được phát lại video");
      if (data.playback) {
        if (payload.action === "seek" || payload.action === "restart") {
          this._pendingSeekEpoch = Number(data.playback.seek_epoch) || 0;
        }
        this._applyMp4PlaybackState(data.playback);
      }
      return data.playback || null;
    } catch (e) {
      console.warn("Lỗi điều khiển phát lại MP4:", e);
      return null;
    }
  }

  toggleMp4Pause() {
    return this.sendMp4PlaybackCommand({ action: "toggle_pause" });
  }

  restartMp4Playback() {
    this._isSeekingSlider = false;
    return this.sendMp4PlaybackCommand({ action: "restart" });
  }

  seekMp4Playback(positionMs) {
    const targetMs = Math.max(0, Math.round(Number(positionMs) || 0));
    this._pendingSeekEpoch = (Number(this._mp4Playback?.seek_epoch) || 0) + 1;
    const slider = document.getElementById("mp4SeekSlider");
    if (slider) slider.value = String(targetMs);
    this._updateMp4TimeLabel(targetMs, Number(this._mp4Playback?.duration_ms) || Number(slider?.max) || 0);
    return this.sendMp4PlaybackCommand({ action: "seek", position_ms: targetMs });
  }

  async init() {
    this.setupComponents();
    this._restoreSceneOverlayPreference();

    // Recorded footage has no synchronized signal data; show only its playback time.
    if (this.player.video) {
      this.player.video.addEventListener("timeupdate", () => {
        const cur = (this.player.video.currentTime || 0).toFixed(1);
        const dur = (this.player.video.duration || 0).toFixed(1);
        const display = document.getElementById("timecodeDisplay");
        if (display) display.textContent = `${cur}s / ${dur}s`;
      });
    }

    // Populate video dropdown
    await this.loadVideoList();

    // Start at Step 1: Source Selection
    this.setStep(1);
  }

  setStep(step) {
    this.currentStep = step;

    // Stepper navigation highlights
    const s1 = document.getElementById("stepNav1");
    const s2 = document.getElementById("stepNav2");
    const s3 = document.getElementById("stepNav3");

    [s1, s2, s3].forEach((el) => el && el.classList.remove("active", "completed"));
    if (step === 1) {
      this.signalPanel?.stopTimedCycle();
      this.stopLivePolling(this._keepServerDrivenOnStepReset);
      this.stopLivePreview();
      this._isSeekingSlider = false;
      this._pendingSeekEpoch = null;
      this._mp4Playback = null;
      const pbBar = document.getElementById("mp4PlaybackBar");
      if (pbBar) pbBar.style.display = "none";
      s1.classList.add("active");
    } else if (step === 2) {
      this.signalPanel?.stopTimedCycle();
      this.stopLivePolling();
      this.stopLivePreview();
      this._isSeekingSlider = false;
      this._pendingSeekEpoch = null;
      this._mp4Playback = null;
      const pbBar = document.getElementById("mp4PlaybackBar");
      if (pbBar) pbBar.style.display = "none";
      s1.classList.add("completed");
      s2.classList.add("active");
    } else if (step === 3) {
      // Live mode is phase-driven by the server: startLiveProcessing() enables the
      // timed look only after the backend acknowledges the run, so never start a
      // local cycle here. Only MP4 replay uses the local timed cycle.
      if (this.selectedSourceType === "mp4" && this.signalPanel?.mode === "timed") {
        this.signalPanel.startTimedCycle();
      }
      s1.classList.add("completed");
      s2.classList.add("completed");
      s3.classList.add("active");
    }

    // Containers visibility
    const modal = document.getElementById("sourceModalOverlay");
    const editorEl = document.getElementById("editorContainer");
    const monitorEl = document.getElementById("monitorContainer");

    if (step === 1) {
      if (modal) modal.style.display = "flex";
      if (editorEl) editorEl.style.display = "none";
      if (monitorEl) monitorEl.style.display = "none";
      if (this.player && this.player.video) this.player.video.pause();
    } else if (step === 2) {
      if (modal) modal.style.display = "none";
      if (editorEl) editorEl.style.display = "flex";
      if (monitorEl) monitorEl.style.display = "none";
      if (this.player && this.player.video) this.player.video.pause();

      setTimeout(() => {
        if (this.editor) this.editor.resizeCanvas();
      }, 50);

      // Open editor on Frame 0s
      this.editor.open(this.currentVideo, 0);
    } else if (step === 3) {
      if (modal) modal.style.display = "none";
      if (editorEl) editorEl.style.display = "none";
      if (monitorEl) monitorEl.style.display = "flex";

      setTimeout(() => {
        if (this.player) this.player.resizeCanvas();
      }, 50);

      const rulesButton = document.getElementById("rulesRunButton");
      const trackingControl = document.getElementById("trackingControl");
      const signalContextNote = document.getElementById("signalContextNote");
      const mp4PlaybackBar = document.getElementById("mp4PlaybackBar");
      const timecodeDisplay = document.getElementById("timecodeDisplay");
      if (rulesButton) rulesButton.style.display = "none";
      if (trackingControl) trackingControl.style.display = "none";
      if (mp4PlaybackBar) mp4PlaybackBar.style.display = this.selectedSourceType === "mp4" ? "flex" : "none";
      if (timecodeDisplay) timecodeDisplay.style.display = this.selectedSourceType === "mp4" ? "none" : "inline";
      if (signalContextNote) signalContextNote.textContent = this.selectedSourceType === "mp4"
        ? "Video mẫu không có dữ liệu pha đèn: bảng đèn chạy độc lập, không dùng để chấm vượt đèn đỏ."
        : "Camera trực tiếp: pha đèn được dùng để xét vượt đèn đỏ.";

      if (this.player && this.player.video) {
        this.player.video.pause?.();
        this.player.video.style.display = "none";
      }
      let liveImg = document.getElementById("liveMonitorImg");
      if (!liveImg) {
        liveImg = document.createElement("img");
        liveImg.id = "liveMonitorImg";
        liveImg.style.width = "100%";
        liveImg.style.height = "100%";
        liveImg.style.objectFit = "contain";
        const wrapper = document.querySelector(".monitor-viewport-wrapper");
        if (wrapper) wrapper.prepend(liveImg);
      }
      liveImg.style.display = "block";
      this.player.setLiveMode(true);

      if (this.selectedSourceType === "live") {
        // Live Camera Mode (DroidCam)
        this._setMonitoringBadge("Đang Giám Sát Trực Tiếp (DroidCam)", "green");
        this.startLivePreview(liveImg);
      } else {
        // MP4-as-Live Mode: stream preview starts right after startLiveProcessing() opens the file
        // so we never flash a stale frame from an earlier DroidCam session.
        this._setMonitoringBadge("Đang khởi động phát video & nhận diện...", "yellow");
        this._updateMp4TimeLabel(0, 0);
        const playBtn = document.getElementById("mp4PlayPauseBtn");
        if (playBtn) playBtn.textContent = "⏸ Tạm dừng";
      }

      this._syncSceneOverlayButton();
      this.eventsManager.reset();
    }
  }

  _restoreSceneOverlayPreference() {
    let visible = true;
    try {
      const saved = window.localStorage?.getItem("tm_show_scene_overlay");
      if (saved === "0" || saved === "false") visible = false;
    } catch (_err) {
      // Ignore storage errors in private/restricted browser contexts.
    }
    this.player?.setShowSceneOverlay(visible);
    this._syncSceneOverlayButton();
  }

  toggleSceneOverlay() {
    if (!this.player) return;
    const next = !this.player.showSceneOverlay;
    this.player.setShowSceneOverlay(next);
    try {
      window.localStorage?.setItem("tm_show_scene_overlay", next ? "1" : "0");
    } catch (_err) {
      // Ignore storage errors in private/restricted browser contexts.
    }
    this._syncSceneOverlayButton();
  }

  _syncSceneOverlayButton() {
    const btn = document.getElementById("toggleSceneOverlayBtn");
    if (!btn) return;
    const visible = this.player ? Boolean(this.player.showSceneOverlay) : true;
    btn.textContent = visible ? "👁 Ẩn đường và quỹ đạo" : "👁 Hiện đường và quỹ đạo";
    btn.setAttribute("aria-pressed", visible ? "true" : "false");
    btn.classList.toggle("is-visible", visible);
  }

  _setMonitoringBadge(text, variant = "blue") {
    const badge = document.getElementById("monitoringStatusBadge");
    if (!badge) return;
    badge.textContent = text;
    badge.className = `violation-badge badge-${variant}`;
  }

  // --- STEP 1: SOURCE SELECTION ---
  selectSourceMode(mode) {
    this.selectedSourceType = mode;
    const mp4Grp = document.getElementById("optionMp4Group");
    const liveGrp = document.getElementById("optionLiveGroup");
    const rMp4 = document.getElementById("radioMp4");
    const rLive = document.getElementById("radioLive");

    if (mode === "mp4") {
      if (mp4Grp) mp4Grp.classList.add("selected");
      if (liveGrp) liveGrp.classList.remove("selected");
      if (rMp4) rMp4.checked = true;
    } else {
      if (mp4Grp) mp4Grp.classList.remove("selected");
      if (liveGrp) liveGrp.classList.add("selected");
      if (rLive) rLive.checked = true;
    }
  }

  async loadVideoList() {
    try {
      const res = await fetch("/api/videos/");
      const data = await res.json();
      const sel = document.getElementById("videoSelect");
      if (!sel) return;
      sel.innerHTML = "";
      (data.videos || []).forEach((v) => {
        const opt = document.createElement("option");
        opt.value = v.filename;
        opt.textContent = `${v.filename} (${(v.duration_ms / 1000).toFixed(1)}s, ${v.width}x${v.height})`;
        if (v.filename === this.currentVideo) opt.selected = true;
        sel.appendChild(opt);
      });
    } catch (e) {
      console.warn("Could not load video list:", e);
    }
  }

  async loadTrackingRuns() {
    const source = this.currentVideo;
    const res = await fetch(`/api/tracking/runs/?source=${encodeURIComponent(source)}`);
    if (!res.ok) throw new Error("Không đọc được danh sách bản nhận diện");
    const data = await res.json();
    if (source !== this.currentVideo) return;
    const runs = data.runs || [];
    this.availableRuns = runs;
    this.currentTrackingRunId = runs.find((run) => run.complete && run.algorithm === "3")?.run_id || null;
    const select = document.getElementById("trackingRunSelect");
    if (select) {
      select.innerHTML = "";
      if (!this.currentTrackingRunId) select.add(new Option("Chưa có bản YOLOv8n đầy đủ", ""));
      for (const run of runs) {
        const coverage = run.source_frames
          ? ` / ${run.source_frames} khung hình` : " khung hình";
        const label = run.complete ? "đầy đủ" : "chưa đủ";
        const algorithm = { "3": "YOLOv8n", "2": "MOG2 (không phân loại xe)", "1": "YOLO11s" }[run.algorithm] || "thuật toán chưa rõ";
        select.add(new Option(`${algorithm} · ${run.run_id} (${run.processed_frames}${coverage}, ${label})`, run.run_id));
      }
      select.value = this.currentTrackingRunId || "";
    }
    return runs;
  }

  async ensureTrackingRun() {
    if (this.currentTrackingRunId) return;
    const source = this.currentVideo;
    this._setMonitoringBadge("Đang nhận diện video bằng YOLO; có thể mất vài phút...", "yellow");

    // Reuse an already queued/running job for the same video instead of spawning
    // a duplicate worker that would fork the same output directory.
    const sourceName = (value) => String(value || "").split(/[\\/]/).pop();
    let job = null;
    try {
      const jobsResponse = await fetch("/api/tracking/jobs/");
      if (jobsResponse.ok) {
        const jobsData = await jobsResponse.json();
        job = (jobsData.jobs || []).find((item) =>
          (item.status === "QUEUED" || item.status === "RUNNING")
          && String(item.algorithm) === "3"
          && sourceName(item.source_path) === source) || null;
      }
    } catch (e) {
      console.warn("Không đọc được danh sách tác vụ nhận diện:", e);
    }

    if (!job) {
      const response = await fetch("/api/tracking/jobs/", {
        method: "POST", headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ source, algorithm: "3", width: 1280 }),
      });
      job = await response.json();
      if (!response.ok) throw new Error(job.error || "Không tạo được tác vụ nhận diện");
    }

    while (this.currentStep === 3 && this.selectedSourceType === "mp4" && this.currentVideo === source) {
      await new Promise((resolve) => setTimeout(resolve, 2000));
      const statusResponse = await fetch(`/api/tracking/jobs/${encodeURIComponent(job.job_id)}/`);
      if (!statusResponse.ok) throw new Error("Không đọc được trạng thái nhận diện");
      const status = await statusResponse.json();
      if (status.status === "FAILED") throw new Error(status.error_text || "Nhận diện video thất bại");
      if (status.status === "DONE") {
        await this.loadTrackingRuns();
        if (!this.currentTrackingRunId) throw new Error("Tác vụ hoàn thành nhưng thiếu dữ liệu tracking");
        this.player.setRun(this.currentTrackingRunId);
        return;
      }
    }
  }

  onVideoDropdownChange(val) {
    this.currentVideo = val;
    this.currentTrackingRunId = null;
  }

  async handleFileUpload(input) {
    if (!input.files || input.files.length === 0) return;
    const file = input.files[0];
    const formData = new FormData();
    formData.append("file", file);

    try {
      const res = await fetch("/api/videos/upload/", { method: "POST", body: formData });
      const data = await res.json().catch(() => null);
      if (!res.ok || data?.status !== "success" || !data.filename) {
        throw new Error(data?.error || `Máy chủ không tải được video (HTTP ${res.status}).`);
      }
      alert("Đã tải lên video: " + data.filename);
      await this.loadVideoList();
      this.currentVideo = data.filename;
      this.currentTrackingRunId = null;
      const sel = document.getElementById("videoSelect");
      if (sel) sel.value = data.filename;
    } catch (e) {
      alert("Lỗi tải file: " + e.message);
    } finally {
      input.value = "";
    }
  }

  async connectLiveCamera(silent = false) {
    const url = (document.getElementById("cameraUrlInput").value || "").trim();
    try {
      const res = await fetch("/api/live/connect/", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ url: url }),
      });
      const data = await res.json();
      if (!res.ok) throw new Error(data.error || "Không kết nối được camera");
      if (!silent) {
        alert(`Kết nối camera: ${data.status} (Chế độ: ${data.mode})`);
      }
      return data;
    } catch (e) {
      if (!silent) alert("Lỗi kết nối camera: " + e.message);
      return null;
    }
  }

  testMockStream() {
    document.getElementById("cameraUrlInput").value = "mock://droidcam";
    this.connectLiveCamera();
  }

  async confirmSourceAndProceed() {
    if (this.selectedSourceType === "mp4") {
      const sel = document.getElementById("videoSelect");
      if (!sel || sel.options.length === 0 || !sel.value) {
        alert("Chưa có video nào để giám sát. Hãy tải lên một video MP4 rồi thử lại.");
        return;
      }
      this.currentVideo = sel.value;
      this.setStep(2);
    } else {
      this.currentVideo = "live";
      const btn = document.getElementById("confirmSourceBtn");
      const origText = btn ? btn.textContent : "";
      if (btn) {
        btn.disabled = true;
        btn.textContent = "⏳ Đang kết nối camera & lấy khung hình...";
      }
      try {
        const connection = await this.connectLiveCamera(true);
        if (!connection || connection.status !== "connected") {
          alert("Camera chưa có khung hình. Kiểm tra URL và kết nối mạng rồi thử lại.");
          return;
        }
        // Wait 400ms for camera handshake and first frame
        await new Promise((r) => setTimeout(r, 400));
        this.setStep(2);
      } finally {
        if (btn) {
          btn.disabled = false;
          btn.textContent = origText || "➡️ Xác Nhận Nguồn & Vẽ Quy Ước Đường";
        }
      }
    }
  }

  resetToSourceSelection() {
    const wasLive = this.selectedSourceType === "live";
    const wasMp4 = this.selectedSourceType === "mp4";
    const shouldRestoreAuto = wasLive && Boolean(this.signalPanel?.hardwareEnabled && this.signalPanel.mode === "timed");
    this.stopLivePolling(wasLive);
    this.stopLivePreview();
    this._keepServerDrivenOnStepReset = wasLive;
    this.setStep(1);
    this._keepServerDrivenOnStepReset = false;
    if (wasLive || wasMp4) {
      return fetch("/api/live/processing/", { method: "DELETE" })
        .catch(() => {})
        .finally(() => {
          if (wasLive) {
            this.signalPanel?.setServerDriven(false);
            if (shouldRestoreAuto && this.signalPanel?.hardwareEnabled && this.signalPanel.mode === "timed") {
              return this.signalPanel.sendHardwareAuto().catch((e) => {
                this.signalPanel.showHardwareStatus(`Lỗi Arduino: ${e.message}`);
              });
            }
          }
        });
    }
    return Promise.resolve();
  }

  startLivePreview(liveImg) {
    this.stopLivePreview();
    const token = this.livePreviewToken;
    let firstFrame = true;
    let fallbackStarted = false;

    const startPollingFallback = () => {
      if (fallbackStarted || token !== this.livePreviewToken) return;
      fallbackStarted = true;
      const next = () => {
        if (token !== this.livePreviewToken || this.currentStep !== 3 || !this._isStreamMode()) return;
        const frame = new Image();
        this.liveProbe = frame;
        frame.onload = () => {
          if (token !== this.livePreviewToken) return;
          this.player.setLiveMediaSize(frame.naturalWidth, frame.naturalHeight);
          liveImg.src = frame.src;
          liveImg.style.visibility = "visible";
          if (firstFrame) {
            this.player.resizeCanvas();
            firstFrame = false;
          }
          this.liveInterval = setTimeout(next, 80);
        };
        frame.onerror = () => {
          if (token !== this.livePreviewToken) return;
          this.liveInterval = setTimeout(next, 250);
        };
        frame.src = `/api/live/preview/?t=${Date.now()}`;
      };
      next();
    };

    liveImg.onload = () => {
      if (token !== this.livePreviewToken || fallbackStarted) return;
      this.player.setLiveMediaSize(liveImg.naturalWidth, liveImg.naturalHeight);
      liveImg.style.visibility = "visible";
      if (firstFrame) {
        this.player.resizeCanvas();
        firstFrame = false;
      }
    };
    liveImg.onerror = () => {
      if (token !== this.livePreviewToken || this.currentStep !== 3 || !this._isStreamMode()) return;
      startPollingFallback();
    };
    liveImg.src = `/api/live/stream/?t=${Date.now()}`;
  }

  stopLivePreview() {
    this.livePreviewToken = (this.livePreviewToken || 0) + 1;
    if (this.liveInterval) clearTimeout(this.liveInterval);
    this.liveInterval = null;
    if (this.liveProbe) {
      this.liveProbe.onload = null;
      this.liveProbe.onerror = null;
      this.liveProbe = null;
    }
    const liveImg = document.getElementById("liveMonitorImg");
    if (liveImg) {
      liveImg.onload = null;
      liveImg.onerror = null;
      liveImg.src = "";
    }
  }

  // --- STEP 2: ROAD CONVENTION EDITOR ---
  async loadSamplePreset() {
    const guideEl = document.getElementById("editorGuideText");
    try {
      const res = await fetch(`/api/scene-configs/?source_id=${encodeURIComponent(this.currentVideo)}`);
      const data = await res.json();
      if (data.scene_configs && data.scene_configs.length > 0) {
        this.editor.loadPreset(data.scene_configs[0]);
        if (guideEl) {
          guideEl.innerHTML = "";
          const strong = document.createElement("strong");
          strong.style.color = "#16a34a";
          strong.textContent = `✓ Đã nạp quy ước đã lưu cho ${this.currentVideo}. `;
          guideEl.appendChild(strong);
          guideEl.appendChild(document.createTextNode("Bạn có thể chỉnh sửa thêm hoặc bấm Lưu và Chạy."));
        }
      } else if (guideEl) {
        guideEl.innerHTML = "";
        const strong = document.createElement("strong");
        strong.style.color = "#d97706";
        strong.textContent = `Chưa có quy ước nào được lưu cho ${this.currentVideo}. `;
        guideEl.appendChild(strong);
        guideEl.appendChild(document.createTextNode("Hãy tự vẽ các phần trên ảnh."));
      }
    } catch (e) {
      console.warn("Could not load sample preset:", e);
    }
  }

  async saveRoadConventionsAndStartMonitoring() {
    if (this.isSaving) return;
    this.isSaving = true;
    try {
      const data = await this.editor.saveConfig();
      this.currentSceneId = data.scene_id;
      this.currentRuleRunId = null;
      this.player.setScene(data);
      this.setStep(3);
      await this.startLiveProcessing();
    } catch (e) {
      if (this.currentStep === 3) this._setMonitoringBadge(`Lỗi xử lý: ${e.message}`, "red");
      else alert("Lỗi khi lưu quy ước đường: " + e.message);
    } finally {
      this.isSaving = false;
    }
  }

  async startLiveProcessing() {
    const isMp4 = this.selectedSourceType === "mp4";
    this._setMonitoringBadge(
      isMp4 ? "Đang mở video & khởi động nhận diện..." : "Đang khởi động nhận diện...",
      "yellow"
    );
    try {
      const body = isMp4
        ? {
            source_type: "mp4",
            source_id: this.currentVideo,
            scene_config_id: this.currentSceneId,
          }
        : {
            source_type: "live",
            scene_config_id: this.currentSceneId,
            signal: this.signalPanel.serverConfig(),
          };
      const res = await fetch("/api/live/processing/", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(body),
      });
      const data = await res.json();
      if (!res.ok) throw new Error(data.error || "Không khởi động được nhận diện");
      this.currentRuleRunId = data.run_id;
      if (isMp4) {
        this._applyMp4PlaybackState(data.playback);
        const liveImg = document.getElementById("liveMonitorImg");
        if (liveImg) this.startLivePreview(liveImg);
      } else {
        this.signalPanel.setServerDriven(true);
        this.signalPanel.applyServerState(data.signal);
      }
      this.eventsManager.loadEvents(this.currentRuleRunId);
      this.startLivePolling();
    } catch (e) {
      // Failed to start: do not pretend the run is being monitored.
      this.currentRuleRunId = null;
      if (!isMp4) this.signalPanel.setServerDriven(false);
      this.stopLivePolling();
      this._setMonitoringBadge(`Lỗi xử lý: ${e.message}`, "red");
    }
  }

  startLivePolling() {
    // Clear any previous interval only. Do NOT call stopLivePolling() here: it
    // turns serverDriven off, which would undo the just-started server run.
    if (this.livePollInterval) clearInterval(this.livePollInterval);
    this.livePollInterval = null;
    let polling = false;
    let lastEventCount = null;
    const poll = async () => {
      if (this.currentStep !== 3 || !this._isStreamMode() || polling) return;
      polling = true;
      const isMp4 = this.selectedSourceType === "mp4";
      const seqAtStart = this.signalConfigSeq || 0;
      try {
        const res = await fetch("/api/live/processing/");
        if (!res.ok) throw new Error("Cannot read processing status");
        const data = await res.json();
        let cameraStatus = data.camera;
        if (!cameraStatus && !isMp4) {
          const cameraRes = await fetch("/api/live/status/");
          if (!cameraRes.ok) throw new Error("Cannot read camera status");
          cameraStatus = await cameraRes.json();
        }
        if (!isMp4 && (!cameraStatus?.connected || cameraStatus.frame_age_ms > 2000)) {
          this._setMonitoringBadge("Mất khung hình camera — đang kết nối lại", "red");
          this.player.setLiveFrame(null);
          return;
        }
        if (data.run_id === this.currentRuleRunId) {
          if (isMp4) {
            if (data.playback) this._applyMp4PlaybackState(data.playback);
          } else {
            // A response that started before the latest manual phase send must not
            // overwrite the newer phase the user just picked.
            const signalIsStale = (this.signalConfigSeq || 0) !== seqAtStart
              || (this.lastSignalSentAt && Date.now() - this.lastSignalSentAt < 1000);
            if (!signalIsStale) this.signalPanel.applyServerState(data.signal);
            if (data.signal_warning) this.signalPanel.showHardwareStatus(data.signal_warning);
          }
          const isPausedOrEnded = isMp4 && Boolean(data.playback?.paused || data.playback?.ended);
          const frameWithLag = data.frame ? { ...data.frame, result_age_ms: data.result_age_ms } : null;
          this.player.setLiveFrame(!isPausedOrEnded && data.result_age_ms > 5000 ? null : frameWithLag);
          this.eventsManager?.setLiveViolations?.(data.live_violations || []);
          if (data.status === "RUNNING") {
            const stats = data.frame?.detection_stats || {};
            const tracked = stats.yolo_tracks || 0;
            const detected = stats.yolo_detections || 0;
            if (data.detector_warning) {
              this._setMonitoringBadge("Lỗi YOLO: " + data.detector_warning, "red");
            } else if (!data.model_ready) {
              this._setMonitoringBadge("Đang tải mô hình YOLOv8...", "yellow");
            } else if (isMp4) {
              if (data.playback?.ended) {
                this._setMonitoringBadge(`Video MP4 · Đã phát hết · ${tracked} xe có ID`, "blue");
              } else if (data.playback?.paused) {
                this._setMonitoringBadge(`Video MP4 · Đã tạm dừng · ${tracked} xe có ID`, "yellow");
              } else if (data.result_age_ms > 5000) {
                this._setMonitoringBadge("Nhận diện đang chậm — kiểm tra tải CPU", "yellow");
              } else {
                this._setMonitoringBadge(`Video MP4 · ${tracked} xe YOLO có ID, ${detected} xe chưa có ID`, "green");
              }
            } else if (data.signal?.paused) {
              this._setMonitoringBadge(`Đang nhận diện · ${tracked} xe có ID, ${detected} xe chưa có ID · tạm ngưng xử lý vi phạm`, "yellow");
            } else if (data.result_age_ms > 5000) {
              this._setMonitoringBadge("Nhận diện đang chậm — kiểm tra tải CPU", "yellow");
            } else if (!tracked && !detected && stats.rejected_boxes > 0) {
              this._setMonitoringBadge("YOLO nhận nhầm vùng quá lớn — hãy chỉnh góc camera", "yellow");
            } else if (!tracked && !detected) {
              this._setMonitoringBadge("Camera có hình · YOLO chưa nhận ra ô tô hoặc xe máy", "blue");
            } else {
              this._setMonitoringBadge("Camera trực tiếp · " + tracked + " xe YOLO có ID, " + detected + " xe YOLO chưa có ID", "green");
            }
          }
          if (data.status === "FAILED") this._setMonitoringBadge(`Lỗi xử lý: ${data.error}`, "red");
          if (data.status === "STARTING") this._setMonitoringBadge("Đang khởi động nhận diện...", "yellow");
          // Reload full evidence cards whenever the async DB writer finishes new events.
          if (data.status === "RUNNING" && data.event_count !== lastEventCount) {
            lastEventCount = data.event_count;
            this.eventsManager.loadEvents(this.currentRuleRunId);
          }
        }
      } catch (e) {
        console.warn("Không lấy được trạng thái xử lý live:", e);
      } finally {
        polling = false;
      }
    };
    poll();
    this.livePollInterval = setInterval(poll, 60);  // ~16.6 Hz: giam toi da do tre hien o vuong & xe chay nhanh
  }

  stopLivePolling(keepServerDriven = false) {
    if (this.livePollInterval) clearInterval(this.livePollInterval);
    this.livePollInterval = null;
    this.player?.setLiveFrame(null);
    if (!keepServerDriven) this.signalPanel?.setServerDriven(false);
  }

  sendSignalConfig(config) {
    const seq = (this.signalConfigSeq = (this.signalConfigSeq || 0) + 1);
    this.lastSignalSentAt = Date.now();
    fetch("/api/live/phase/", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(config),
    }).then(async (response) => {
      const data = await response.json();
      // Ignore replies superseded by a newer send so an older phase cannot win.
      if (seq !== this.signalConfigSeq) return;
      if (response.ok) this.signalPanel.applyServerState(data);
      else console.warn("Máy chủ chưa nhận được cấu hình đèn:", data.error || response.status);
    }).catch((e) => console.warn("Không cập nhật được tín hiệu đèn:", e));
  }

  // --- STEP 3: MONITORING & RULE EXECUTION ---
  async triggerRerunRules() {
    if (this.selectedSourceType === "live") return;
    if (!this.currentTrackingRunId) {
      this._setMonitoringBadge("Chưa có bản nhận diện cho video này", "yellow");
      return;
    }
    try {
      this._setMonitoringBadge("Đang quét vi phạm...", "yellow");
      const res = await fetch("/api/rules/run/", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          tracking_run_id: this.currentTrackingRunId,
          source_id: this.currentVideo,
          scene_config_id: this.currentSceneId,
        }),
      });
      const data = await res.json();
      if (res.ok) {
        this.currentRuleRunId = data.rule_run_id;
        await this.eventsManager.loadEvents(this.currentRuleRunId);
        this._setMonitoringBadge(`Đã quét xong · ${data.events_count} vi phạm (không chấm vượt đèn đỏ)`, "green");
      } else {
        throw new Error(data.error || "Quét vi phạm thất bại");
      }
    } catch (e) {
      console.error("Error running rules:", e);
      this._setMonitoringBadge(`Lỗi quét vi phạm: ${e.message}`, "red");
    }
  }

  onTrackingRunChange(runId) {
    this.currentTrackingRunId = runId || null;
    this.currentRuleRunId = null;
    this.eventsManager.reset();
    const run = this.availableRuns?.find((item) => item.run_id === runId);
    if (run?.algorithm === "2") {
      this._setMonitoringBadge("MOG2 chỉ bám vật chuyển động; nhãn xe là unknown. Chọn YOLOv8n để phân loại xe.", "yellow");
    }
    if (this.player) {
      this.player.setRun(this.currentTrackingRunId);
    }
  }
}

// Global Application Instance
let app = null;
let player = null;
let signalPanel = null;
let editor = null;
let eventsManager = null;

document.addEventListener("DOMContentLoaded", () => {
  app = new Application();
  // Build the components and publish the globals synchronously; inline onclick
  // handlers can fire before the network-bound init() resolves.
  app.setupComponents();
  player = app.player;
  signalPanel = app.signalPanel;
  editor = app.editor;
  eventsManager = app.eventsManager;
  app.init().catch((e) => console.error("Không khởi tạo được ứng dụng:", e));
});
