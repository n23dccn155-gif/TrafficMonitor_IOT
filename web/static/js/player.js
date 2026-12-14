/**
 * Video Player with Responsive Canvas Overlay.
 * Synchronizes AI-detected vehicle bounding boxes and trajectories with video timecode.
 */
class VideoCanvasPlayer {
  constructor(videoElementId, canvasElementId, unprocessedBadgeId) {
    this.video = document.getElementById(videoElementId);
    this.canvas = document.getElementById(canvasElementId);
    this.ctx = this.canvas.getContext("2d");
    this.badge = document.getElementById(unprocessedBadgeId);

    this.currentRunId = null;
    this.trackFrames = new Map(); // timestamp_ms -> frameData
    this.bufferedRanges = []; // [[fromMs, toMs], ...] merged sorted intervals
    this.isFetchingWindow = false;
    this.windowRequestId = 0;
    this.processingSize = [1280, 720];
    this.scene = null;
    this.showSceneOverlay = true;
    this.liveMode = false;
    this.liveFrame = null;
    this.liveMediaSize = null;
    this.violationEvents = [];
    this._liveDisplayBoxes = new Map();
    this._lerpDurationMs = 35;

    this._bindEvents();
    this._startRenderLoop();
  }

  _bindEvents() {
    window.addEventListener("resize", () => this.resizeCanvas());
    this.video.addEventListener("loadedmetadata", () => this.resizeCanvas());
    this.video.addEventListener("timeupdate", () => this._checkBufferWindow());
    this.video.addEventListener("seeked", () => this._checkBufferWindow(true));
  }

  resizeCanvas() {
    if (!this.video || !this.canvas) return;
    const rect = this.canvas.parentElement.getBoundingClientRect();
    const width = Math.round(rect.width);
    const height = Math.round(rect.height);
    if (this.canvas.width === width && this.canvas.height === height) return;
    this.canvas.width = width;
    this.canvas.height = height;
    if (this.liveMode) this._renderOverlay();
  }

  setScene(scene) {
    this.scene = scene;
    if (this.liveMode) this._renderOverlay();
  }

  setShowSceneOverlay(visible) {
    const next = Boolean(visible);
    if (this.showSceneOverlay === next) return;
    this.showSceneOverlay = next;
    this._renderOverlay();
  }

  setViolationEvents(events) {
    this.violationEvents = Array.isArray(events) ? events : [];
    if (this.liveMode) this._renderOverlay();
  }

  setLiveMode(enabled) {
    this.liveMode = enabled;
    this.liveFrame = null;
    this.liveMediaSize = null;
    this._liveDisplayBoxes.clear();
    if (enabled) this.setRun(null);
    this._renderOverlay();
  }

  setLiveMediaSize(width, height) {
    if (!width || !height) return;
    if (this.liveMediaSize?.[0] === width && this.liveMediaSize?.[1] === height) return;
    this.liveMediaSize = [width, height];
    if (this.liveMode) this._renderOverlay();
  }

  _lerpBox(entry, nowMs) {
    if (!entry || !entry.startMs || this._lerpDurationMs <= 0) return entry?.to || [0, 0, 0, 0];
    const t = Math.min(1, Math.max(0, (nowMs - entry.startMs) / this._lerpDurationMs));
    if (t >= 1) return entry.to;
    return [
      entry.from[0] + (entry.to[0] - entry.from[0]) * t,
      entry.from[1] + (entry.to[1] - entry.from[1]) * t,
      entry.from[2] + (entry.to[2] - entry.from[2]) * t,
      entry.from[3] + (entry.to[3] - entry.from[3]) * t,
    ];
  }

  _interpolatedBbox(trk, nowMs) {
    if (!this.liveMode || trk?.track_id == null) return trk.bbox_xyxy;
    const entry = this._liveDisplayBoxes.get(trk.track_id);
    return entry ? this._lerpBox(entry, nowMs) : trk.bbox_xyxy;
  }

  _hasActiveLerp(nowMs = Date.now()) {
    for (const entry of this._liveDisplayBoxes.values()) {
      if (entry.startMs && nowMs - entry.startMs < this._lerpDurationMs) return true;
    }
    return false;
  }

  _leadBbox(trk, frame) {
    const raw = trk?.bbox_xyxy;
    if (!Array.isArray(raw) || raw.length < 4) return raw;
    if (!this.liveMode || frame?.paused || frame?.ended ||
        (trk.observation_kind !== "detection" && trk.visual_tracked !== true) ||
        !Array.isArray(trk.velocity_px_per_ms)) {
      return [...raw];
    }
    const inferMs = Math.max(0, frame?.inference_ms || 0);
    const frameAgeMs = Math.min(120, Math.max(0, frame?.frame_age_ms || 0));
    const resultAgeMs = Math.min(120, Math.max(0, frame?.result_age_ms || 0));
    if (inferMs + frameAgeMs + resultAgeMs <= 0) {
      return [...raw];
    }
    const [vx, vy] = trk.velocity_px_per_ms;
    const speed = Math.hypot(vx, vy);
    if (speed < 0.03) return [...raw];

    const totalLagMs = inferMs + frameAgeMs + resultAgeMs + 30;
    const leadMs = Math.min(260, totalLagMs * 0.78);
    let dx = vx * leadMs;
    let dy = vy * leadMs;
    const [bx1, by1, bx2, by2] = raw;
    const bw = Math.max(1, bx2 - bx1);
    const bh = Math.max(1, by2 - by1);
    const maxStep = 1.1 * Math.hypot(bw, bh);
    const step = Math.hypot(dx, dy);
    if (step > maxStep && step > 0) {
      dx *= maxStep / step;
      dy *= maxStep / step;
    }
    const [frameW, frameH] = frame?.processing_size || this.processingSize || [640, 480];
    const nx1 = Math.max(0, Math.min(frameW - bw, bx1 + dx));
    const ny1 = Math.max(0, Math.min(frameH - bh, by1 + dy));
    return [nx1, ny1, nx1 + bw, ny1 + bh];
  }

  setLiveFrame(frame) {
    if (this.liveMode && !frame && !this.liveFrame) return;
    if (this.liveMode && frame && this.liveFrame && frame.frame_index != null &&
        frame.frame_index === this.liveFrame.frame_index &&
        frame.segment_id === this.liveFrame.segment_id) return;
    const prevSegmentId = this.liveFrame?.segment_id;
    this.liveFrame = frame;
    if (frame?.processing_size) this.processingSize = frame.processing_size;
    if (this.liveMode) {
      if (frame?.segment_id != null && prevSegmentId != null && frame.segment_id !== prevSegmentId) {
        this._liveDisplayBoxes.clear();
      }
      const nowMs = Date.now();
      const nextIds = new Set();
      const frameW = (frame?.processing_size || this.processingSize || [640, 480])[0] || 640;
      for (const trk of frame?.tracks || []) {
        if (trk.track_source === "motion" || trk.track_id == null || !Array.isArray(trk.bbox_xyxy)) continue;
        nextIds.add(trk.track_id);
        const targetBox = this._leadBbox(trk, frame);
        const prev = this._liveDisplayBoxes.get(trk.track_id);
        if (!prev) {
          this._liveDisplayBoxes.set(trk.track_id, { from: targetBox, to: targetBox, startMs: 0 });
        } else {
          const cur = this._lerpBox(prev, nowMs);
          const curCx = (cur[0] + cur[2]) / 2;
          const nextCx = (targetBox[0] + targetBox[2]) / 2;
          const snap = Math.abs(nextCx - curCx) > frameW * 0.4;
          this._liveDisplayBoxes.set(trk.track_id, {
            from: snap ? targetBox : cur,
            to: targetBox,
            startMs: snap ? 0 : nowMs,
          });
        }
      }
      for (const tid of this._liveDisplayBoxes.keys()) {
        if (!nextIds.has(tid)) this._liveDisplayBoxes.delete(tid);
      }
      this._renderOverlay();
    }
  }

  _mapPoint(point, sourceSize) {
    const [sourceW, sourceH] = sourceSize;
    const width = this.canvas.width;
    const height = this.canvas.height;
    if (!sourceW || !sourceH || !width || !height) return [0, 0];
    const liveImg = document.getElementById("liveMonitorImg");
    const mediaW = this.liveMode ? (this.liveMediaSize?.[0] || liveImg?.naturalWidth) : this.video.videoWidth;
    const mediaH = this.liveMode ? (this.liveMediaSize?.[1] || liveImg?.naturalHeight) : this.video.videoHeight;
    if (!mediaW || !mediaH) return [0, 0];
    const scale = Math.min(width / mediaW, height / mediaH);
    return [
      (width - mediaW * scale) / 2 + (point[0] / sourceW) * mediaW * scale,
      (height - mediaH * scale) / 2 + (point[1] / sourceH) * mediaH * scale,
    ];
  }

  _renderScene() {
    if (!this.showSceneOverlay) return;
    const scene = this.scene;
    if (!scene || !scene.reference_size) return;
    const size = scene.reference_size;
    const ctx = this.ctx;
    const draw = (points, color, closed) => {
      if (!Array.isArray(points) || points.length < (closed ? 3 : 2)) return;
      ctx.beginPath();
      points.forEach((point, i) => {
        const [x, y] = this._mapPoint(point, size);
        if (i === 0) ctx.moveTo(x, y);
        else ctx.lineTo(x, y);
      });
      if (closed) ctx.closePath();
      ctx.strokeStyle = color;
      ctx.lineWidth = 2;
      if (closed) {
        ctx.fillStyle = color.replace("0.5)", "0.10)");
        ctx.fill();
      }
      ctx.stroke();
    };
    for (const road of Object.values(scene.roads || {})) {
      for (const region of road.direction_regions || []) draw(region.polygon, "rgba(59, 130, 246, 0.5)", true);
    }
    draw(scene.intersection_polygon, "rgba(236, 72, 153, 0.5)", true);
    for (const road of Object.values(scene.roads || {})) {
      draw(road.center_boundary, "rgba(245, 158, 11, 0.5)", false);
      for (const stop of road.stop_lines || []) draw(stop.line, "rgba(239, 68, 68, 0.5)", false);
    }
  }

  setRun(runId) {
    this.windowRequestId++;
    this.currentRunId = runId;
    this.isFetchingWindow = false;
    this.trackFrames.clear();
    this.bufferedRanges = [];
    this.violationEvents = [];
    this._checkBufferWindow(true);
  }

  getCurrentTimestampMs() {
    return Math.floor((this.video.currentTime || 0) * 1000);
  }

  seek(timestampMs) {
    this.video.currentTime = timestampMs / 1000.0;
  }

  _violationsFor(track, nowMs, segmentId = null) {
    if (!track || track.track_source === "motion" || !this.violationEvents || !this.violationEvents.length) {
      return [];
    }
    const matched = this.violationEvents.filter((ev) =>
      ev.track_id === track.track_id &&
      ev.review_status !== "dismissed" &&
      (!segmentId || !ev.segment_id || ev.segment_id === segmentId) &&
      (nowMs == null || nowMs >= ev.event_timestamp_ms)
    );
    if (!matched.length) return [];
    matched.sort((a, b) => (a.event_timestamp_ms || 0) - (b.event_timestamp_ms || 0));
    const uniqueByRule = new Map();
    for (const ev of matched) {
      uniqueByRule.set(ev.rule_type, ev);
    }
    return Array.from(uniqueByRule.values()).sort(
      (a, b) => (a.event_timestamp_ms || 0) - (b.event_timestamp_ms || 0)
    );
  }

  _violationFor(track, nowMs) {
    const list = this._violationsFor(track, nowMs);
    return list.length ? list[list.length - 1] : null;
  }

  _addBufferedRange(fromMs, toMs) {
    const start = Math.max(0, Math.min(fromMs, toMs));
    const end = Math.max(fromMs, toMs);
    const merged = [];
    for (const [a, b] of [...this.bufferedRanges, [start, end]].sort((x, y) => x[0] - y[0])) {
      const last = merged[merged.length - 1];
      if (!last || a > last[1]) merged.push([a, b]);
      else last[1] = Math.max(last[1], b);
    }
    this.bufferedRanges = merged;
  }

  _isCovered(fromMs, toMs) {
    return this.bufferedRanges.some(([a, b]) => a <= fromMs && toMs <= b);
  }

  async _checkBufferWindow(force = false) {
    if (!this.currentRunId || this.isFetchingWindow) return;
    const runId = this.currentRunId;
    const requestId = this.windowRequestId;
    const currentMs = this.getCurrentTimestampMs();

    // Fetch whenever the next 2s are not already covered; this also handles
    // seek jumps that leave a hole between two previously fetched windows.
    if (force || !this._isCovered(currentMs, currentMs + 2000)) {
      this.isFetchingWindow = true;
      const fromMs = Math.max(0, currentMs - 2000);
      const toMs = currentMs + 8000;
      try {
        const res = await fetch(`/api/tracking/runs/${encodeURIComponent(runId)}/tracks/?from_ms=${fromMs}&to_ms=${toMs}`);
        const data = await res.json();
        if (runId !== this.currentRunId || requestId !== this.windowRequestId) return;
        if (data.found) {
          this._addBufferedRange(fromMs, toMs);
          for (const f of data.frames || []) {
            this.trackFrames.set(f.video_timestamp_ms, f);
            if (f.processing_size) {
              this.processingSize = f.processing_size;
            }
          }
        }
      } catch (err) {
        console.error("Error fetching tracks window:", err);
      } finally {
        if (requestId === this.windowRequestId) this.isFetchingWindow = false;
      }
    }
  }

  _startRenderLoop() {
    const render = () => {
      if (!this.liveMode) {
        this._renderOverlay();
      } else if (this.liveFrame && this._hasActiveLerp()) {
        this._renderOverlay();
      }
      requestAnimationFrame(render);
    };
    requestAnimationFrame(render);
  }

  _renderOverlay() {
    const { width, height } = this.canvas;
    this.ctx.clearRect(0, 0, width, height);
    this._renderScene();

    if (!this.currentRunId && !this.liveMode) {
      if (this.badge) this.badge.style.display = "none";
      return;
    }

    const currentMs = this.getCurrentTimestampMs();

    // Find closest frame within 100ms tolerance
    let closestFrame = this.liveMode ? this.liveFrame : null;
    let minDiff = 100;
    for (const [tMs, frame] of this.liveMode ? [] : this.trackFrames) {
      const diff = Math.abs(tMs - currentMs);
      if (diff < minDiff) {
        minDiff = diff;
        closestFrame = frame;
      }
    }

    if (!closestFrame) {
      if (this.badge) this.badge.style.display = "block";
      return;
    }

    if (this.badge) this.badge.style.display = "none";

    const nowMs = this.liveMode ? closestFrame?.video_timestamp_ms : currentMs;

    // Compute letterbox/pillarbox viewport mapping
    const liveImg = document.getElementById("liveMonitorImg");
    const vW = this.liveMode ? (this.liveMediaSize?.[0] || liveImg?.naturalWidth || 0) : (this.video.videoWidth || 0);
    const vH = this.liveMode ? (this.liveMediaSize?.[1] || liveImg?.naturalHeight || 0) : (this.video.videoHeight || 0);
    if (!vW || !vH) return;
    const cW = width;
    const cH = height;

    const scale = Math.min(cW / vW, cH / vH);
    const renderW = vW * scale;
    const renderH = vH * scale;
    const offsetX = (cW - renderW) / 2;
    const offsetY = (cH - renderH) / 2;

    const frameSize = closestFrame.processing_size || this.processingSize;
    const pW = frameSize[0] || vW;
    const pH = frameSize[1] || vH;

    const mapCoord = (x, y) => {
      const normX = x / pW;
      const normY = y / pH;
      return [offsetX + normX * renderW, offsetY + normY * renderH];
    };

    // Draw tracks
    const renderNowMs = Date.now();
    for (const trk of closestFrame.tracks || []) {
      if (this.liveMode && trk.track_source === "motion") continue;
      const [bx1, by1, bx2, by2] = this._interpolatedBbox(trk, renderNowMs);
      const [x1, y1] = mapCoord(bx1, by1);
      const [x2, y2] = mapCoord(bx2, by2);
      const bw = x2 - x1;
      const bh = y2 - y1;

      const violations = this._violationsFor(trk, nowMs, closestFrame?.segment_id);

      // Color and line width based on vehicle type or violation
      let color = "#3b82f6"; // blue
      let lineWidth = 2;
      let label = "";

      if (violations.length) {
        color = "#ef4444"; // red for violation
        lineWidth = 3;
        const ruleLabels = violations.map((ev) =>
          typeof violationRuleLabel === "function"
            ? violationRuleLabel(ev.rule_type)
            : (ev.rule_type === "wrong_way" ? "Ngược Chiều" : ev.rule_type === "lane_encroachment" ? "Lấn Vạch" : "Vượt Đèn Đỏ")
        );
        label = `ID:${trk.track_id} ${trk.vehicle_type || "vehicle"} · ${ruleLabels.join(" · ")}`;
      } else {
        if (trk.track_source === "motion") color = "#a855f7"; // motion candidate
        else if (trk.vehicle_type === "motorcycle") color = "#06b6d4"; // cyan
        else if (trk.vehicle_type === "car") color = "#10b981"; // green
        else if (trk.vehicle_type === "bus") color = "#f59e0b"; // yellow

        label = trk.track_source === "motion"
          ? `ID:M${Math.abs(trk.track_id)} ${trk.observation_kind === "detection" ? "vật thể chuyển động" : "đang giữ ID"}`
          : `ID:${trk.track_id} ${trk.vehicle_type}`;
      }

      // Draw bounding box (live coasted tracks keep solid steady look at slight alpha)
      const isCoastedLive = this.liveMode && trk.observation_kind === "prediction";
      this.ctx.globalAlpha = isCoastedLive ? 0.88 : 1.0;
      this.ctx.strokeStyle = color;
      this.ctx.lineWidth = lineWidth;
      if (!this.liveMode && trk.observation_kind && trk.observation_kind !== "detection") {
        this.ctx.setLineDash([5, 4]);
      } else {
        this.ctx.setLineDash([]);
      }
      this.ctx.strokeRect(x1, y1, bw, bh);
      this.ctx.setLineDash([]);

      // Draw label badge
      this.ctx.font = "bold 12px sans-serif";
      const textMetrics = this.ctx.measureText(label);
      this.ctx.fillStyle = color;
      this.ctx.fillRect(x1, Math.max(0, y1 - 18), textMetrics.width + 6, 18);
      this.ctx.fillStyle = "#ffffff";
      this.ctx.fillText(label, x1 + 3, Math.max(12, y1 - 4));

      // Draw ground contact point (red dot)
      if (trk.ground_point_xy) {
        const [gx, gy] = mapCoord(trk.ground_point_xy[0], trk.ground_point_xy[1]);
        this.ctx.beginPath();
        this.ctx.arc(gx, gy, 4, 0, 2 * Math.PI);
        this.ctx.fillStyle = "#ef4444";
        this.ctx.fill();
      }

      // Draw trajectory line
      if (trk.trajectory_xy && trk.trajectory_xy.length > 1) {
        this.ctx.beginPath();
        this.ctx.strokeStyle = color;
        this.ctx.lineWidth = 1.5;
        this.ctx.setLineDash([4, 2]);
        for (let i = 0; i < trk.trajectory_xy.length; i++) {
          const [tx, ty] = mapCoord(trk.trajectory_xy[i][0], trk.trajectory_xy[i][1]);
          if (i === 0) this.ctx.moveTo(tx, ty);
          else this.ctx.lineTo(tx, ty);
        }
        this.ctx.stroke();
        this.ctx.setLineDash([]);
      }
      this.ctx.globalAlpha = 1.0;
    }
    // A YOLO box without a ByteTrack ID is visible, but never enters the rule engine.
    for (const detection of closestFrame.yolo_detections || []) {
      const [bx1, by1, bx2, by2] = detection.bbox_xyxy;
      const [x1, y1] = mapCoord(bx1, by1);
      const [x2, y2] = mapCoord(bx2, by2);
      const label = `YOLO ${detection.vehicle_type} ${Math.round(detection.class_confidence * 100)}%`;
      this.ctx.strokeStyle = "#f97316";
      this.ctx.lineWidth = 2;
      this.ctx.strokeRect(x1, y1, x2 - x1, y2 - y1);
      this.ctx.font = "bold 12px sans-serif";
      this.ctx.fillStyle = "#f97316";
      this.ctx.fillRect(x1, Math.max(0, y1 - 18), this.ctx.measureText(label).width + 6, 18);
      this.ctx.fillStyle = "#ffffff";
      this.ctx.fillText(label, x1 + 3, Math.max(12, y1 - 4));
    }
  }
}
