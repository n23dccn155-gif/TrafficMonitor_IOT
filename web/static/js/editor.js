/**
 * Road Convention Canvas Editor (Biên tập quy ước ngã tư).
 * Operates on frozen Frame 0s.
 * Draw a road outline, its center line and two stop lines; derive lanes and intersection.
 * Workflow: Pick tool -> Click N points -> Click "✓ Lưu Phần Này" -> Repeat -> Click "💾 Lưu Toàn Bộ & Giám Sát".
 */
class RoadConventionEditor {
  constructor(canvasId) {
    this.canvas = document.getElementById(canvasId);
    this.ctx = this.canvas ? this.canvas.getContext("2d") : null;

    this.snapshotImage = null;
    this.currentTool = "road_A";
    this.referenceSize = [1912, 906];
    this.currentVideoFilename = "vd3.mp4";
    this.snapshotMs = 0;

    // Working geometry layers
    this.geometry = this._defaultGeometry();

    this.activeDrawingPoints = [];
    this.isAutoDetecting = false;
    this._dragTarget = null;
    this._hoverTarget = null;
    this._suppressNextClick = false;
    if (this.canvas) {
      this._bindEvents();
    }
  }

  _defaultGeometry() {
    return {
      roads: {
        A: {
          name: "Đường A",
          signal_group: "A",
          road_polygon: [],
          center_boundary: [],
          direction_regions: [
            { id: "A1", name: "A1 (Xuống)", polygon: [], allowed_direction: [0, 1] },
            { id: "A2", name: "A2 (Lên)", polygon: [], allowed_direction: [0, -1] },
          ],
          stop_lines: [
            { id: "stop_A1", direction_region_id: "A1", line: [] },
            { id: "stop_A2", direction_region_id: "A2", line: [] },
          ],
        },
        B: {
          name: "Đường B",
          signal_group: "B",
          road_polygon: [],
          center_boundary: [],
          direction_regions: [
            { id: "B1", name: "B1 (Sang phải)", polygon: [], allowed_direction: [1, 0] },
            { id: "B2", name: "B2 (Sang trái)", polygon: [], allowed_direction: [-1, 0] },
          ],
          stop_lines: [
            { id: "stop_B1", direction_region_id: "B1", line: [] },
            { id: "stop_B2", direction_region_id: "B2", line: [] },
          ],
        },
      },
      intersection_polygon: [],
    };
  }

  _normalizeGeometry(raw) {
    const fallback = this._defaultGeometry();
    const data = raw && typeof raw === "object" ? raw : {};
    const rawRoads = data.roads && typeof data.roads === "object" ? data.roads : {};
    const roads = {};
    for (const key of ["A", "B"]) {
      const defRoad = fallback.roads[key];
      const srcRoad = rawRoads[key] && typeof rawRoads[key] === "object" ? rawRoads[key] : {};
      const stopLines = Array.isArray(srcRoad.stop_lines) && srcRoad.stop_lines.length
        ? srcRoad.stop_lines.map((s, idx) => ({
            id: s?.id || defRoad.stop_lines[idx]?.id || `stop_${key}${idx + 1}`,
            direction_region_id: s?.direction_region_id || defRoad.stop_lines[idx]?.direction_region_id || `${key}${idx + 1}`,
            line: Array.isArray(s?.line) ? s.line : [],
          }))
        : defRoad.stop_lines;
      while (stopLines.length < 2) {
        stopLines.push(defRoad.stop_lines[stopLines.length]);
      }
      roads[key] = {
        ...defRoad,
        ...srcRoad,
        road_polygon: Array.isArray(srcRoad.road_polygon) ? srcRoad.road_polygon : [],
        center_boundary: Array.isArray(srcRoad.center_boundary) ? srcRoad.center_boundary : [],
        direction_regions: Array.isArray(srcRoad.direction_regions) ? srcRoad.direction_regions : defRoad.direction_regions,
        stop_lines: stopLines,
      };
    }
    return {
      ...data,
      roads,
      intersection_polygon: Array.isArray(data.intersection_polygon) ? data.intersection_polygon : [],
    };
  }

  _bindEvents() {
    this.canvas.addEventListener("click", (e) => this._handleCanvasClick(e));
    this.canvas.addEventListener("mousedown", (e) => this._handlePointerDown(e));
    this.canvas.addEventListener("mousemove", (e) => this._handlePointerMove(e));
    window.addEventListener("mouseup", () => this._handlePointerUp());
    window.addEventListener("resize", () => {
      this.resizeCanvas();
      this.render();
    });
  }

  _syncAutoDetectButton() {
    const btn = document.getElementById("autoDetectSceneBtn");
    if (!btn) return;
    const active = this.currentTool === "auto_4_corners";
    btn.classList?.toggle("active", active);
    btn.disabled = Boolean(this.isAutoDetecting);
  }

  startAutoDetectMode() {
    if (this.isAutoDetecting) return;
    if (this.currentTool === "auto_4_corners") {
      this.setTool("road_A");
      document.querySelectorAll(".editor-toolbar-row1 .tool-btn").forEach((btn) => {
        btn.classList.toggle("active", btn.getAttribute("data-tool") === "road_A");
      });
      return;
    }
    this.currentTool = "auto_4_corners";
    this.activeDrawingPoints = [];
    this._dragTarget = null;
    this._hoverTarget = null;
    document.querySelectorAll(".editor-toolbar-row1 .tool-btn").forEach((btn) => {
      btn.classList.remove("active");
    });
    this._syncAutoDetectButton();
    this.updateGuide();
    this.render();
  }

  setTool(tool) {
    this.currentTool = tool;
    this.activeDrawingPoints = [];
    this._dragTarget = null;
    this._syncAutoDetectButton();
    this.updateGuide();
    this.render();
  }

  getToolName(tool) {
    const names = {
      auto_4_corners: "Tự vẽ từ 4 góc ngoài sa bàn",
      road_A: "Toàn bộ Đường A (tự chia theo tim đường)",
      road_B: "Toàn bộ Đường B (tự chia theo tim đường)",
      stop_A1: "Vạch dừng A1 (chiều đi vào ngã tư)",
      stop_A2: "Vạch dừng A2 (chiều đi vào ngã tư)",
      boundary_A: "Vạch Tim Đường A",
      stop_B1: "Vạch dừng B1 (chiều đi vào ngã tư)",
      stop_B2: "Vạch dừng B2 (chiều đi vào ngã tư)",
      boundary_B: "Vạch Tim Đường B",
    };
    return names[tool] || tool;
  }

  updateGuide() {
    const el = document.getElementById("editorGuideText");
    if (!el) return;
    if (el.style) el.style.color = "";

    if (this.currentTool === "auto_4_corners") {
      const count = this.activeDrawingPoints.length;
      if (this.isAutoDetecting) {
        el.innerHTML = `<span style="color:#7c3aed; font-weight:700;">⏳ Đang nắn phẳng và tự động nhận diện 8 đường quy ước...</span>`;
        return;
      }
      el.innerHTML = `✨ <strong style="color:#7c3aed;">Tự vẽ từ 4 góc sa bàn:</strong> Click lần lượt <strong>4 góc ngoài cùng</strong> của tấm sa bàn (không cần đúng thứ tự góc bắt đầu). <span style="color:#d97706; font-weight:700;">[Đã chấm ${count}/4 góc]</span>`;
      return;
    }

    const toolName = this.getToolName(this.currentTool);
    const isPoly = ["road_A", "road_B"].includes(this.currentTool);
    const minReq = isPoly ? 3 : 2;

    let text = `👉 Đang vẽ: <strong>${toolName}</strong>. Click để chấm điểm hoặc kéo trực tiếp các chấm tròn trên đường đã vẽ để chỉnh.`;
    if (toolName.startsWith("Toàn bộ Đường")) {
      text += " Bao cả hai chiều đường; tim đường sẽ tự chia thành hai làn.";
    } else if (this.currentTool.startsWith("boundary_")) {
      text += " Chấm nhiều điểm theo tim đường nếu đường hơi cong; điểm đầu và cuối ở gần hai mép vùng đường.";
    } else if (this.currentTool.startsWith("stop_")) {
      text += " Vạch này nằm trên nửa đường của xe đi vào ngã tư; hai vạch của cùng đường ở hai bên tim.";
    }
    if (this.activeDrawingPoints.length > 0) {
      text += ` <span style="color:#d97706; font-weight:700;">[Đã chấm ${this.activeDrawingPoints.length} điểm]</span>.`;
      if (this.activeDrawingPoints.length >= minReq) {
        text += ` Bấm nút <strong style="color:#16a34a;">[✓ Lưu]</strong> để hoàn tất phần này.`;
      } else {
        text += ` Cần thêm ít nhất ${minReq - this.activeDrawingPoints.length} điểm nữa.`;
      }
    }
    el.innerHTML = text;
  }

  open(videoFilename, timestampMs = 0) {
    if (this.currentVideoFilename !== videoFilename) this.clearAll();
    this.currentVideoFilename = videoFilename;
    this.snapshotMs = timestampMs;
    this.snapshotImage = null;
    this.activeDrawingPoints = [];
    this.updateGuide();
    this.render();
    this.refreshSnapshot();
  }

  refreshSnapshot() {
    const guideEl = document.getElementById("editorGuideText");
    const source = this.currentVideoFilename;
    const requestId = this.snapshotRequestId = (this.snapshotRequestId || 0) + 1;
    if (guideEl) {
      guideEl.innerHTML = "";
      const span = document.createElement("span");
      span.style.color = "#2563eb";
      span.style.fontWeight = "700";
      span.textContent = `📸 Đang lấy khung hình mới nhất từ ${this.currentVideoFilename}...`;
      guideEl.appendChild(span);
    }

    const img = new Image();
    img.crossOrigin = "anonymous";
    const cacheBuster = Date.now() + "_" + Math.random().toString(36).substring(2, 7);

    img.onload = () => {
      if (requestId !== this.snapshotRequestId || source !== this.currentVideoFilename) return;
      const oldSize = [...(this.referenceSize || [0, 0])];
      const newSize = [img.naturalWidth || 1912, img.naturalHeight || 906];
      this._scaleGeometry(oldSize, newSize);
      this.snapshotImage = img;
      this.referenceSize = newSize;
      this._recomputeDerivedGeometry();
      this.resizeCanvas();
      this.render();
      this.updateGuide();
    };

    img.onerror = () => {
      if (requestId !== this.snapshotRequestId || source !== this.currentVideoFilename) return;
      console.warn("Could not load snapshot for " + this.currentVideoFilename);
      if (guideEl) {
        guideEl.innerHTML = `<span style="color:#dc2626; font-weight:700;">⚠️ Chưa lấy được ảnh từ Camera/Video. Bấm [📸 Chụp lại ảnh] để thử lại.</span>`;
      }
    };

    img.src = `/api/videos/${encodeURIComponent(this.currentVideoFilename)}/snapshot/?at_ms=${this.snapshotMs}&_t=${cacheBuster}&fresh=1`;
  }

  resizeCanvas() {
    if (!this.canvas) return;
    const container = this.canvas.parentElement;
    if (container) {
      this.canvas.width = container.clientWidth || 800;
      this.canvas.height = container.clientHeight || 500;
      this.render();
    }
  }

  clearAll() {
    this.currentTool = "road_A";
    this.geometry = this._defaultGeometry();
    this.activeDrawingPoints = [];
    document.querySelectorAll(".editor-toolbar-row1 .tool-btn").forEach((btn) => {
      btn.classList.toggle("active", btn.getAttribute("data-tool") === "road_A");
    });
    this.updateToolButtonsState();
    this.updateGuide();
    this.render();
  }

  _scaleGeometry(fromSize, toSize) {
    const [fw, fh] = fromSize || [];
    const [tw, th] = toSize || [];
    if (!fw || !fh || !tw || !th || (fw === tw && fh === th)) return;
    const sx = tw / fw;
    const sy = th / fh;
    const scalePts = (pts) => (Array.isArray(pts) ? pts.map((p) => [Math.round(p[0] * sx), Math.round(p[1] * sy)]) : pts);
    for (const road of Object.values(this.geometry?.roads || {})) {
      road.road_polygon = scalePts(road.road_polygon);
      road.center_boundary = scalePts(road.center_boundary);
      const isLegacy = !(road.road_polygon || []).length;
      for (const region of road.direction_regions || []) {
        region.polygon = scalePts(region.polygon);
        if (isLegacy && sx !== sy && Array.isArray(region.allowed_direction) && region.allowed_direction.length >= 2) {
          const ndx = region.allowed_direction[0] * sx;
          const ndy = region.allowed_direction[1] * sy;
          const mag = Math.hypot(ndx, ndy);
          if (mag > 1e-6) {
            region.allowed_direction = [ndx / mag, ndy / mag];
          }
        }
      }
      for (const stop of road.stop_lines || []) {
        stop.line = scalePts(stop.line);
      }
    }
    if (this.geometry?.intersection_polygon) {
      this.geometry.intersection_polygon = scalePts(this.geometry.intersection_polygon);
    }
    if (this.activeDrawingPoints?.length) {
      this.activeDrawingPoints = scalePts(this.activeDrawingPoints);
    }
  }

  loadPreset(presetData) {
    if (!presetData) return;
    this.geometry = this._normalizeGeometry(JSON.parse(JSON.stringify(presetData)));
    if (this.snapshotImage && presetData.reference_size) {
      this._scaleGeometry(presetData.reference_size, this.referenceSize);
    } else if (presetData.reference_size) {
      this.referenceSize = [...presetData.reference_size];
    }
    this._recomputeDerivedGeometry();
    this.activeDrawingPoints = [];
    this.updateToolButtonsState();
    this.updateGuide();
    this.render();
  }

  /**
   * Rect (in canvas internal pixels) where the snapshot is drawn with a
   * "contain" fit: preserves aspect ratio and letterboxes/pillarboxes the rest.
   */
  _imageDrawRect() {
    const width = this.canvas ? this.canvas.width : 0;
    const height = this.canvas ? this.canvas.height : 0;
    const refW = this.referenceSize?.[0] || 0;
    const refH = this.referenceSize?.[1] || 0;
    if (!width || !height || !refW || !refH) {
      return { x: 0, y: 0, width, height };
    }
    const scale = Math.min(width / refW, height / refH);
    const drawW = refW * scale;
    const drawH = refH * scale;
    return { x: (width - drawW) / 2, y: (height - drawH) / 2, width: drawW, height: drawH };
  }

  _eventToCoords(e) {
    if (!this.canvas) return null;
    const rect = this.canvas.getBoundingClientRect();
    const draw = this._imageDrawRect();
    if (!draw.width || !draw.height || !rect.width || !rect.height) return null;

    const canvasX = ((e.clientX - rect.left) / rect.width) * this.canvas.width;
    const canvasY = ((e.clientY - rect.top) / rect.height) * this.canvas.height;
    const refX = Math.round(((canvasX - draw.x) / draw.width) * this.referenceSize[0]);
    const refY = Math.round(((canvasY - draw.y) / draw.height) * this.referenceSize[1]);
    return {
      canvasX,
      canvasY,
      refX: Math.max(0, Math.min(this.referenceSize[0], refX)),
      refY: Math.max(0, Math.min(this.referenceSize[1], refY)),
    };
  }

  _editablePointLists() {
    const rA = this.geometry?.roads?.A;
    const rB = this.geometry?.roads?.B;
    const lists = [];
    for (const [roadKey, road] of [["A", rA], ["B", rB]]) {
      if (!road) continue;
      if (Array.isArray(road.road_polygon) && road.road_polygon.length >= 3) {
        lists.push({ kind: `road_${roadKey}`, points: road.road_polygon, color: roadKey === "A" ? "#9333ea" : "#06b6d4" });
      }
      if (Array.isArray(road.center_boundary) && road.center_boundary.length >= 2) {
        lists.push({ kind: `boundary_${roadKey}`, points: road.center_boundary, color: "#f59e0b" });
      }
      (road.stop_lines || []).forEach((stop, sIdx) => {
        if (Array.isArray(stop?.line) && stop.line.length >= 2) {
          lists.push({ kind: `stop_${roadKey}${sIdx + 1}`, points: stop.line, color: "#ef4444" });
        }
      });
    }
    return lists;
  }

  _findVertexAtCanvas(canvasX, canvasY, radius = 11) {
    const draw = this._imageDrawRect();
    if (!draw.width || !draw.height || !this.referenceSize?.[0] || !this.referenceSize?.[1]) return null;
    let best = null;
    let bestDist = radius;
    for (const item of this._editablePointLists()) {
      item.points.forEach((pt, idx) => {
        const px = draw.x + (pt[0] / this.referenceSize[0]) * draw.width;
        const py = draw.y + (pt[1] / this.referenceSize[1]) * draw.height;
        const d = Math.hypot(canvasX - px, canvasY - py);
        if (d <= bestDist) {
          bestDist = d;
          best = { points: item.points, index: idx, color: item.color };
        }
      });
    }
    return best;
  }

  _handlePointerDown(e) {
    if (this.currentTool === "auto_4_corners" || this.activeDrawingPoints.length > 0 || this.isAutoDetecting) return;
    const coords = this._eventToCoords(e);
    if (!coords) return;
    const hit = this._findVertexAtCanvas(coords.canvasX, coords.canvasY);
    if (!hit) return;
    this._dragTarget = {
      points: hit.points,
      index: hit.index,
      startX: coords.canvasX,
      startY: coords.canvasY,
      moved: false,
    };
    if (this.canvas.style) this.canvas.style.cursor = "grabbing";
  }

  _handlePointerMove(e) {
    const coords = this._eventToCoords(e);
    if (!coords) return;
    if (this._dragTarget) {
      if (!this._dragTarget.moved && Math.hypot(coords.canvasX - this._dragTarget.startX, coords.canvasY - this._dragTarget.startY) >= 4) {
        this._dragTarget.moved = true;
      }
      if (this._dragTarget.moved) {
        this._dragTarget.points[this._dragTarget.index] = [coords.refX, coords.refY];
        this._recomputeDerivedGeometry();
        this.render();
      }
      return;
    }
    if (this.currentTool === "auto_4_corners" || this.activeDrawingPoints.length > 0) {
      if (this.canvas.style) this.canvas.style.cursor = "crosshair";
      return;
    }
    const hit = this._findVertexAtCanvas(coords.canvasX, coords.canvasY);
    const changed = Boolean(hit) !== Boolean(this._hoverTarget) ||
      (hit && this._hoverTarget && (hit.points !== this._hoverTarget.points || hit.index !== this._hoverTarget.index));
    this._hoverTarget = hit;
    if (this.canvas.style) this.canvas.style.cursor = hit ? "grab" : "crosshair";
    if (changed) this.render();
  }

  _handlePointerUp() {
    if (!this._dragTarget) return;
    if (this._dragTarget.moved) {
      this._suppressNextClick = true;
      this._recomputeDerivedGeometry();
      this.updateToolButtonsState();
      this.render();
    }
    this._dragTarget = null;
    if (this.canvas?.style) this.canvas.style.cursor = this._hoverTarget ? "grab" : "crosshair";
  }

  _exportSnapshotDataUrl() {
    if (!this.snapshotImage || typeof document === "undefined" || typeof document.createElement !== "function") {
      return null;
    }
    try {
      const w = this.snapshotImage.naturalWidth || this.referenceSize[0];
      const h = this.snapshotImage.naturalHeight || this.referenceSize[1];
      if (!w || !h) return null;
      const scale = Math.min(1, 1280 / Math.max(w, h));
      const cw = Math.max(2, Math.round(w * scale));
      const ch = Math.max(2, Math.round(h * scale));
      const off = document.createElement("canvas");
      if (!off || typeof off.getContext !== "function" || typeof off.toDataURL !== "function") return null;
      off.width = cw;
      off.height = ch;
      const offCtx = off.getContext("2d");
      offCtx.drawImage(this.snapshotImage, 0, 0, cw, ch);
      return off.toDataURL("image/jpeg", 0.92);
    } catch (_err) {
      return null;
    }
  }

  async _runAutoDetectFrom4Corners(corners) {
    if (this.isAutoDetecting) return;
    this.isAutoDetecting = true;
    this._syncAutoDetectButton();
    this.updateGuide();
    try {
      const payload = {
        source_id: this.currentVideoFilename,
        at_ms: this.snapshotMs || 0,
        reference_size: this.referenceSize,
        corners,
      };
      const dataUrl = this._exportSnapshotDataUrl();
      if (dataUrl) payload.image_data_url = dataUrl;

      const res = await fetch("/api/scene-configs/auto-detect/", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(payload),
      });
      const data = await res.json();
      if (!res.ok || !data.scene) {
        throw new Error(data.error || "Không tự nhận diện được quy ước đường từ 4 góc.");
      }
      this.currentTool = "road_A";
      this.isAutoDetecting = false;
      this.loadPreset(data.scene);
      document.querySelectorAll(".editor-toolbar-row1 .tool-btn").forEach((btn) => {
        btn.classList.toggle("active", btn.getAttribute("data-tool") === "road_A");
      });
      this._syncAutoDetectButton();

      const diag = data.diagnostics || {};
      const clCount = Object.values(diag.detected_centerlines || {}).filter(Boolean).length;
      const stCount = Object.values(diag.detected_stop_lines || {}).filter(Boolean).length;
      const guideEl = document.getElementById("editorGuideText");
      if (guideEl) {
        guideEl.innerHTML = `<strong style="color:#16a34a;">✓ Đã tự vẽ 8 đường quy ước (${diag.elapsed_ms || 0}ms, khớp ${clCount}/2 tim đường &amp; ${stCount}/4 vạch Stop).</strong> Kéo trực tiếp chấm tròn để chỉnh nhẹ nếu cần, rồi bấm <strong>[💾 Lưu và Chạy]</strong>.`;
      }
    } catch (err) {
      this.activeDrawingPoints = [];
      const guideEl = document.getElementById("editorGuideText");
      if (guideEl) {
        guideEl.textContent = `⚠️ ${err.message || "Lỗi tự nhận diện đường"}`;
        guideEl.style.color = "#dc2626";
      } else {
        alert(err.message || "Lỗi tự nhận diện đường");
      }
    } finally {
      this.isAutoDetecting = false;
      this._syncAutoDetectButton();
      this.render();
    }
  }

  _handleCanvasClick(e) {
    if (this._suppressNextClick) {
      this._suppressNextClick = false;
      return;
    }
    if (this.isAutoDetecting) return;
    const coords = this._eventToCoords(e);
    if (!coords) return;

    this.activeDrawingPoints.push([coords.refX, coords.refY]);
    if (this.currentTool === "auto_4_corners" && this.activeDrawingPoints.length === 4) {
      const quad = [...this.activeDrawingPoints];
      this.render();
      this._runAutoDetectFrom4Corners(quad);
      return;
    }

    this.updateGuide();
    this.render();
  }

  undoLastPoint() {
    if (this.activeDrawingPoints.length > 0) {
      this.activeDrawingPoints.pop();
      this.updateGuide();
      this.render();
    }
  }

  hasPart(tool) {
    const rA = this.geometry.roads.A;
    const rB = this.geometry.roads.B;
    switch (tool) {
      case "road_A": return rA.road_polygon?.length >= 3;
      case "road_B": return rB.road_polygon?.length >= 3;
      case "stop_A1": return rA.stop_lines[0]?.line?.length >= 2;
      case "stop_A2": return rA.stop_lines[1]?.line?.length >= 2;
      case "boundary_A": return rA.center_boundary?.length >= 2;
      case "stop_B1": return rB.stop_lines[0]?.line?.length >= 2;
      case "stop_B2": return rB.stop_lines[1]?.line?.length >= 2;
      case "boundary_B": return rB.center_boundary?.length >= 2;
      default: return false;
    }
  }

  updateToolButtonsState() {
    document.querySelectorAll(".editor-toolbar-row1 .tool-btn").forEach((btn) => {
      const toolAttr = btn.getAttribute("data-tool");
      if (toolAttr) {
        if (this.hasPart(toolAttr)) {
          btn.classList.add("saved-part");
        } else {
          btn.classList.remove("saved-part");
        }
      }
    });
  }

  clearCurrentToolPart() {
    const tool = this.currentTool;
    const rA = this.geometry.roads.A;
    const rB = this.geometry.roads.B;
    if (tool === "road_A") {
      rA.road_polygon = [];
      rA.direction_regions.forEach((region) => { region.polygon = []; });
    } else if (tool === "road_B") {
      rB.road_polygon = [];
      rB.direction_regions.forEach((region) => { region.polygon = []; });
    }
    else if (tool === "stop_A1") rA.stop_lines[0].line = [];
    else if (tool === "stop_A2" && rA.stop_lines[1]) rA.stop_lines[1].line = [];
    else if (tool === "boundary_A") rA.center_boundary = [];
    else if (tool === "stop_B1") rB.stop_lines[0].line = [];
    else if (tool === "stop_B2" && rB.stop_lines[1]) rB.stop_lines[1].line = [];
    else if (tool === "boundary_B") rB.center_boundary = [];

    this.activeDrawingPoints = [];
    this._recomputeDerivedGeometry();
    this.updateToolButtonsState();
    this.updateGuide();
    this.render();
  }

  commitCurrentPart() {
    const isPoly = ["road_A", "road_B"].includes(this.currentTool);
    const minReq = isPoly ? 3 : 2;

    if (this.activeDrawingPoints.length < minReq) {
      alert(`Phần này cần tối thiểu ${minReq} điểm để xác định. Bạn mới chấm ${this.activeDrawingPoints.length} điểm.`);
      return;
    }

    const pts = [...this.activeDrawingPoints];

    // Commit to the chosen tool
    if (this.currentTool === "road_A") {
      this.geometry.roads.A.road_polygon = pts;
    } else if (this.currentTool === "road_B") {
      this.geometry.roads.B.road_polygon = pts;
    } else if (this.currentTool === "stop_A1") {
      this.geometry.roads.A.stop_lines[0].line = pts;
    } else if (this.currentTool === "stop_A2") {
      if (!this.geometry.roads.A.stop_lines[1]) {
        this.geometry.roads.A.stop_lines.push({ id: "stop_A2", direction_region_id: "A2", line: [] });
      }
      this.geometry.roads.A.stop_lines[1].line = pts;
    } else if (this.currentTool === "boundary_A") {
      this.geometry.roads.A.center_boundary = pts;
    } else if (this.currentTool === "stop_B1") {
      this.geometry.roads.B.stop_lines[0].line = pts;
    } else if (this.currentTool === "stop_B2") {
      if (!this.geometry.roads.B.stop_lines[1]) {
        this.geometry.roads.B.stop_lines.push({ id: "stop_B2", direction_region_id: "B2", line: [] });
      }
      this.geometry.roads.B.stop_lines[1].line = pts;
    } else if (this.currentTool === "boundary_B") {
      this.geometry.roads.B.center_boundary = pts;
    }

    const savedName = this.getToolName(this.currentTool);
    this.activeDrawingPoints = [];
    this._recomputeDerivedGeometry();
    this.updateToolButtonsState();
    this.render();

    const guideEl = document.getElementById("editorGuideText");
    if (guideEl) {
      guideEl.innerHTML = `<span style="color:#16a34a; font-weight:700;">✓ Đã lưu thành công: ${savedName}!</span> Nút đã chuyển màu xanh. Hãy chọn tiếp phần khác để vẽ.`;
    }
  }

  _recomputeDerivedGeometry(strict = false) {
    const roads = this.geometry.roads;
    const result = SceneGeometry.deriveScene(roads, strict);
    for (const key of ["A", "B"]) {
      if (!(roads[key].road_polygon || []).length) continue;
      if (result.regions[key]) roads[key].direction_regions = result.regions[key];
      else roads[key].direction_regions.forEach((region) => { region.polygon = []; });
    }
    if ((roads.A.road_polygon || []).length || (roads.B.road_polygon || []).length) {
      this.geometry.intersection_polygon = result.intersectionPolygon;
    }
    this.derivedErrors = result.errors;
    return result;
  }

  render() {
    if (!this.canvas || !this.ctx) return;
    const { width, height } = this.canvas;
    this.ctx.clearRect(0, 0, width, height);

    // 1. Draw snapshot background (contain-fit; fill the letterbox bars dark)
    const drawRect = this._imageDrawRect();
    this.ctx.fillStyle = "#0f172a";
    this.ctx.fillRect(0, 0, width, height);
    if (this.snapshotImage) {
      this.ctx.drawImage(this.snapshotImage, drawRect.x, drawRect.y, drawRect.width, drawRect.height);
    } else {
      this.ctx.fillStyle = "#94a3b8";
      this.ctx.font = "14px sans-serif";
      this.ctx.fillText("Đang tải khung hình đầu tiên của video...", 20, 30);
    }

    const toCanvas = (pt) => [
      drawRect.x + (pt[0] / this.referenceSize[0]) * drawRect.width,
      drawRect.y + (pt[1] / this.referenceSize[1]) * drawRect.height,
    ];

    // Helper to draw polygon
    const drawPoly = (pts, color, label) => {
      if (!pts || pts.length < 3) return;
      this.ctx.beginPath();
      this.ctx.strokeStyle = color;
      this.ctx.fillStyle = color.replace("1)", "0.15)");
      this.ctx.lineWidth = 2;
      pts.forEach((p, idx) => {
        const [cx, cy] = toCanvas(p);
        if (idx === 0) this.ctx.moveTo(cx, cy);
        else this.ctx.lineTo(cx, cy);
      });
      this.ctx.closePath();
      this.ctx.fill();
      this.ctx.stroke();

      if (label && pts.length > 0) {
        const [lx, ly] = toCanvas(pts[0]);
        this.ctx.fillStyle = color;
        this.ctx.font = "bold 12px sans-serif";
        this.ctx.fillText(label, lx + 4, ly + 16);
      }
    };

    // Helper to draw polyline (2 or more points)
    const drawLine = (line, color, label) => {
      if (!line || line.length < 2) return;
      this.ctx.beginPath();
      this.ctx.strokeStyle = color;
      this.ctx.lineWidth = 3;
      line.forEach((p, idx) => {
        const [x, y] = toCanvas(p);
        if (idx === 0) this.ctx.moveTo(x, y);
        else this.ctx.lineTo(x, y);
      });
      this.ctx.stroke();

      if (label && line.length >= 2) {
        const [x1, y1] = toCanvas(line[0]);
        const [x2, y2] = toCanvas(line[line.length - 1]);
        this.ctx.fillStyle = color;
        this.ctx.font = "bold 12px sans-serif";
        this.ctx.fillText(label, (x1 + x2) / 2, (y1 + y2) / 2 - 6);
      }
    };

    const rA = this.geometry.roads.A;
    const rB = this.geometry.roads.B;

    // Draw committed objects
    drawPoly(rA.road_polygon, "rgba(147, 51, 234, 1)", "Đường A");
    drawPoly(rB.road_polygon, "rgba(6, 182, 212, 1)", "Đường B");
    drawPoly(this.geometry.intersection_polygon, "rgba(236, 72, 153, 1)", "Ngã tư tự tạo");
    drawLine(rA.center_boundary, "rgba(245, 158, 11, 1)", "Tim Đường A");
    drawLine(rA.stop_lines[0]?.line, "rgba(239, 68, 68, 1)", "Stop A1");
    drawLine(rA.stop_lines[1]?.line, "rgba(239, 68, 68, 1)", "Stop A2");

    drawLine(rB.center_boundary, "rgba(245, 158, 11, 1)", "Tim Đường B");
    drawLine(rB.stop_lines[0]?.line, "rgba(239, 68, 68, 1)", "Stop B1");
    drawLine(rB.stop_lines[1]?.line, "rgba(239, 68, 68, 1)", "Stop B2");

    drawPoly(rA.direction_regions[0]?.polygon, "rgba(59, 130, 246, 1)", "Làn A1");
    drawPoly(rA.direction_regions[1]?.polygon, "rgba(99, 102, 241, 1)", "Làn A2");
    drawPoly(rB.direction_regions[0]?.polygon, "rgba(16, 185, 129, 1)", "Làn B1");
    drawPoly(rB.direction_regions[1]?.polygon, "rgba(20, 184, 166, 1)", "Làn B2");
    for (const road of [rA, rB]) {
      for (const region of road.direction_regions) {
        if (!region.polygon?.length || !region.allowed_direction) continue;
        const center = region.polygon.reduce((sum, point) =>
          [sum[0] + point[0], sum[1] + point[1]], [0, 0])
          .map((value) => value / region.polygon.length);
        const [x, y] = toCanvas(center);
        const dx = region.allowed_direction[0] * 28;
        const dy = region.allowed_direction[1] * 28;
        this.ctx.strokeStyle = "#ffffff";
        this.ctx.lineWidth = 3;
        this.ctx.beginPath();
        this.ctx.moveTo(x - dx / 2, y - dy / 2);
        this.ctx.lineTo(x + dx / 2, y + dy / 2);
        this.ctx.lineTo(x + dx / 2 - (dx - dy) * 0.28, y + dy / 2 - (dy + dx) * 0.28);
        this.ctx.moveTo(x + dx / 2, y + dy / 2);
        this.ctx.lineTo(x + dx / 2 - (dx + dy) * 0.28, y + dy / 2 - (dy - dx) * 0.28);
        this.ctx.stroke();
      }
    }

    // Draw subtle draggable vertex handles on committed road/centerline/stop-line vertices
    if (this.currentTool !== "auto_4_corners" && this.activeDrawingPoints.length === 0) {
      for (const item of this._editablePointLists()) {
        item.points.forEach((pt, idx) => {
          const [vx, vy] = toCanvas(pt);
          const isHovered = Boolean(
            (this._hoverTarget && this._hoverTarget.points === item.points && this._hoverTarget.index === idx) ||
            (this._dragTarget && this._dragTarget.points === item.points && this._dragTarget.index === idx)
          );
          this.ctx.beginPath();
          this.ctx.arc(vx, vy, isHovered ? 6 : 3.5, 0, Math.PI * 2);
          this.ctx.fillStyle = isHovered ? "#ffffff" : item.color;
          this.ctx.strokeStyle = isHovered ? item.color : "#ffffff";
          this.ctx.lineWidth = isHovered ? 2.5 : 1.5;
          this.ctx.fill();
          this.ctx.stroke();
        });
      }
    }

    // Draw currently active points being clicked in real-time
    if (this.activeDrawingPoints.length > 0) {
      const isPoly = ["road_A", "road_B", "auto_4_corners"].includes(this.currentTool);

      this.ctx.strokeStyle = this.currentTool === "auto_4_corners" ? "#a855f7" : "#ffffff";
      this.ctx.fillStyle = isPoly
        ? (this.currentTool === "auto_4_corners" ? "rgba(168, 85, 247, 0.18)" : "rgba(255, 255, 255, 0.2)")
        : "transparent";
      this.ctx.lineWidth = 2;
      this.ctx.setLineDash([5, 3]);

      this.ctx.beginPath();
      this.activeDrawingPoints.forEach((p, idx) => {
        const [cx, cy] = toCanvas(p);
        if (idx === 0) this.ctx.moveTo(cx, cy);
        else this.ctx.lineTo(cx, cy);
      });
      if (isPoly && this.activeDrawingPoints.length >= 3) {
        this.ctx.closePath();
      }
      this.ctx.stroke();
      if (isPoly && this.activeDrawingPoints.length >= 3) {
        this.ctx.fill();
      }
      this.ctx.setLineDash([]); // Reset dash

      // Draw point markers
      this.activeDrawingPoints.forEach((p, idx) => {
        const [cx, cy] = toCanvas(p);
        this.ctx.fillStyle = "#2563eb";
        this.ctx.strokeStyle = "#ffffff";
        this.ctx.lineWidth = 2;
        this.ctx.beginPath();
        this.ctx.arc(cx, cy, 5, 0, Math.PI * 2);
        this.ctx.fill();
        this.ctx.stroke();

        this.ctx.fillStyle = "#ffffff";
        this.ctx.font = "bold 10px sans-serif";
        this.ctx.fillText(String(idx + 1), cx + 7, cy - 4);
      });
    }
  }

  async saveConfig() {
    if (!this.snapshotImage) throw new Error("Chưa có khung hình camera/video để vẽ quy ước đường");
    if (this.activeDrawingPoints.length) {
      throw new Error("Bạn đang vẽ dở một phần. Bấm 'Lưu phần này' trước khi chạy.");
    }
    this._recomputeDerivedGeometry(true);
    const rA = this.geometry.roads.A;
    const rB = this.geometry.roads.B;
    const roads = [rA, rB];
    const hasRegions = roads.some((road) => road.direction_regions.some((region) => region.polygon.length >= 3));
    if (!hasRegions) {
      throw new Error("Cần vẽ và lưu ít nhất một vùng làn đường để nhận diện hướng xe.");
    }
    for (const road of roads) {
      for (const line of road.stop_lines) {
        if (line.line.length >= 2 && !road.direction_regions.some((region) =>
          region.id === line.direction_region_id && region.polygon.length >= 3)) {
          throw new Error(`Vạch ${line.id} cần vùng làn đường tương ứng để xác định chiều xe.`);
        }
      }
    }

    const payload = {
      scene_id: `scene_${this.currentVideoFilename}`,
      source_id: this.currentVideoFilename,
      reference_size: this.referenceSize,
      reference_frame_ms: this.snapshotMs,
      roads: this.geometry.roads,
      intersection_polygon: this.geometry.intersection_polygon,
    };

    const res = await fetch("/api/scene-configs/", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(payload),
    });
    const data = await res.json();
    if (!res.ok || !data.scene_id) {
      throw new Error(data.error || "Không lưu được quy ước đường");
    }
    return data;
  }
}
