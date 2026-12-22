/**
 * Violation Events Manager for TrafficMonitor IoT.
 * Displays the latest violation with enlarged vehicle crop image (with box & ID).
 * Populates an internal scrollable history list that seeks video on click.
 */

function violationRuleLabel(ruleType) {
  if (ruleType === "wrong_way") return "Ngược Chiều";
  if (ruleType === "lane_encroachment") return "Lấn Vạch";
  return "Vượt Đèn Đỏ";
}

const vietnamDateTime = new Intl.DateTimeFormat("en-GB", {
  timeZone: "Asia/Ho_Chi_Minh",
  day: "2-digit",
  month: "2-digit",
  year: "numeric",
  hour: "2-digit",
  minute: "2-digit",
  second: "2-digit",
  hourCycle: "h23",
});

function formatVietnamDateTime(milliseconds) {
  return vietnamDateTime.format(milliseconds).replace(",", "");
}

function initDashboardClock(element) {
  if (!element) return;
  let serverMs = Date.now();
  let anchorMs = performance.now();
  let syncing = false;

  function renderClock() {
    const nowMs = serverMs + performance.now() - anchorMs;
    element.textContent = formatVietnamDateTime(nowMs);
    element.dateTime = new Date(nowMs).toISOString();
  }

  async function syncClock() {
    if (syncing) return;
    syncing = true;
    try {
      const sentMs = performance.now();
      const response = await fetch("/api/time/", { cache: "no-store" });
      if (!response.ok) return;
      const { server_time_ms: serverTime } = await response.json();
      const receivedMs = performance.now();
      if (!Number.isFinite(serverTime)) return;
      serverMs = serverTime + (receivedMs - sentMs) / 2;
      anchorMs = receivedMs;
      renderClock();
    } catch {
      // Keep the current clock estimate while the server is unreachable.
    } finally {
      syncing = false;
    }
  }

  renderClock();
  syncClock();
  setInterval(renderClock, 1000);
  setInterval(syncClock, 60_000);
  document.addEventListener("visibilitychange", () => {
    if (!document.hidden) {
      renderClock();
      syncClock();
    }
  });
}

function violationTimeLabel(event) {
  const detectedMs = Date.parse(event.detected_at);
  if (Number.isFinite(detectedMs)) return formatVietnamDateTime(detectedMs);
  const savedMs = Date.parse(event.created_at);
  if (Number.isFinite(savedMs)) return `Đã lưu ${formatVietnamDateTime(savedMs)}`;
  return "Chưa có ngày giờ";
}

function violationReasonLabel(event) {
  const reason = event.reason || "Phát hiện vi phạm quy chuẩn giao thông ngã tư.";
  if (event.signal_source === "web_signal_mp4") {
    return reason.replace(/ \(ca thử theo đèn web\)$/, "");
  }
  return reason;
}

if (typeof window !== "undefined") {
  window.violationRuleLabel = violationRuleLabel;
}
if (typeof global !== "undefined") {
  global.violationRuleLabel = violationRuleLabel;
}

class ViolationEventsManager {
  constructor(player) {
    this.player = player;
    this.events = [];
    this.liveViolations = [];
    this.activeEventId = null;
    this.requestId = 0;

    // DOM Elements
    this.totalCountEl = document.getElementById("totalViolationsCount");
    this.latestImg = document.getElementById("latestViolationImg");
    this.placeholderEl = document.getElementById("noViolationPlaceholder");
    this.ruleBadge = document.getElementById("latestRuleBadge");
    this.trackIdEl = document.getElementById("latestTrackId");
    this.timestampEl = document.getElementById("latestTimestamp");
    this.reasonEl = document.getElementById("latestReason");
    this.historyList = document.getElementById("violationHistoryList");

    if (this.latestImg) {
      this.latestImg.style.cursor = "zoom-in";
      this.latestImg.title = "Bấm để xem ảnh phóng to cực đại";
      this.latestImg.onclick = () => this.openLightbox();
    }
    if (typeof document !== "undefined" && typeof document.addEventListener === "function") {
      document.addEventListener("keydown", (e) => {
        if (e.key === "Escape") this.closeLightbox();
      });
    }
  }

  async loadEvents(ruleRunId = null) {
    const requestId = ++this.requestId;
    try {
      let url = "/api/events/";
      if (ruleRunId) url += `?run_id=${encodeURIComponent(ruleRunId)}`;
      const res = await fetch(url);
      const data = await res.json();
      if (requestId !== this.requestId) return;
      const previousNewest = this.events[0]?.event_id;
      this.events = data.events || [];
      // A new violation takes over the card; otherwise keep the one the user picked.
      if (this.events[0]?.event_id !== previousNewest) this.activeEventId = null;
      this._syncPlayerEvents();
      this.render();
    } catch (err) {
      console.error("Error loading events:", err);
    }
  }

  setLiveViolations(events) {
    this.liveViolations = Array.isArray(events) ? events : [];
    this._syncPlayerEvents();
  }

  _syncPlayerEvents() {
    let targetEvents = this.events;
    if (this.liveViolations && this.liveViolations.length) {
      const byId = new Map((this.events || []).map((ev) => [ev.event_id, ev]));
      for (const ev of this.liveViolations) {
        if (ev?.event_id && !byId.has(ev.event_id)) {
          byId.set(ev.event_id, ev);
        }
      }
      targetEvents = Array.from(byId.values());
    }
    if (this.player?.setViolationEvents) {
      this.player.setViolationEvents(targetEvents);
    } else if (this.player) {
      // Older mock players in tests only expose the property.
      this.player.violationEvents = targetEvents;
    }
  }

  reset() {
    this.requestId++;
    this.events = [];
    this.liveViolations = [];
    this._syncPlayerEvents();
    this.activeEventId = null;
    this.lightboxEventId = null;
    this.render();
  }

  render() {
    if (this.totalCountEl) {
      this.totalCountEl.textContent = `${this.events.length} Vi phạm`;
    }

    if (this.events.length === 0) {
      if (this.latestImg) this.latestImg.style.display = "none";
      if (this.placeholderEl) this.placeholderEl.style.display = "block";
      if (this.ruleBadge) {
        this.ruleBadge.textContent = "CHỜ DỮ LIỆU";
        this.ruleBadge.className = "violation-badge badge-blue";
      }
      if (this.trackIdEl) this.trackIdEl.textContent = "--";
      if (this.timestampEl) this.timestampEl.textContent = "--:--";
      if (this.reasonEl) this.reasonEl.textContent = "Hệ thống đang quan sát luồng giao thông...";

      if (this.historyList) {
        this.historyList.innerHTML = "";
        const empty = document.createElement("div");
        empty.style.textAlign = "center";
        empty.style.padding = "1.5rem 0.5rem";
        empty.style.color = "var(--text-light)";
        empty.style.fontSize = "0.75rem";
        empty.textContent = "Chưa có vi phạm nào trong danh sách.";
        this.historyList.appendChild(empty);
      }
      return;
    }

    // Show the picked event, or the most recent one, in the Latest Violation card
    const shown = this.events.find((e) => e.event_id === this.activeEventId) || this.events[0];
    this.displayViolationInCard(shown);

    // Populate the scrollable history list
    if (this.historyList) {
      this.historyList.innerHTML = "";
      this.events.forEach((ev) => {
        const item = document.createElement("div");
        item.className = "history-item" + (ev.event_id === this.activeEventId ? " active" : "");

        let badgeClass = "badge-red";
        if (ev.rule_type === "wrong_way") {
          badgeClass = "badge-yellow";
        } else if (ev.rule_type === "lane_encroachment") {
          badgeClass = "badge-blue";
        }
        const ruleName = violationRuleLabel(ev.rule_type);

        const topRow = document.createElement("div");
        topRow.style.display = "flex";
        topRow.style.alignItems = "center";
        topRow.style.gap = "8px";

        const badge = document.createElement("span");
        badge.className = `violation-badge ${badgeClass}`;
        badge.style.fontSize = "0.68rem";
        badge.style.padding = "1px 4px";
        badge.textContent = ruleName;

        const trackId = document.createElement("span");
        trackId.style.fontWeight = "700";
        trackId.textContent = `#${ev.track_id}`;

        topRow.appendChild(badge);
        topRow.appendChild(trackId);

        const metaRow = document.createElement("div");
        metaRow.style.display = "flex";
        metaRow.style.alignItems = "center";
        metaRow.style.gap = "6px";
        metaRow.style.flexWrap = "wrap";

        const time = document.createElement("span");
        time.style.color = "var(--text-muted)";
        time.style.fontSize = "0.72rem";
        time.textContent = violationTimeLabel(ev);

        const review = this._reviewInfo(ev.review_status);
        const reviewBadge = document.createElement("span");
        reviewBadge.className = `violation-badge review-badge ${review.cls}`;
        reviewBadge.textContent = review.label;

        metaRow.appendChild(time);
        metaRow.appendChild(reviewBadge);

        item.appendChild(topRow);
        item.appendChild(metaRow);

        item.addEventListener("click", () => {
          this.activeEventId = ev.event_id;
          document.querySelectorAll(".history-item").forEach((el) => el.classList.remove("active"));
          item.classList.add("active");

          this.displayViolationInCard(ev);
          if (this.player && !this.player.liveMode && typeof this.player.seek === "function") {
            this.player.seek(ev.event_timestamp_ms);
          } else if (typeof this.onSeekRequest === "function") {
            this.onSeekRequest(ev.event_timestamp_ms);
          }
        });

        this.historyList.appendChild(item);
      });
    }
  }

  _reviewInfo(status) {
    if (status === "confirmed") return { label: "Đã xác nhận", cls: "badge-green" };
    if (status === "dismissed") return { label: "Đã bác bỏ", cls: "badge-red" };
    return { label: "Chờ duyệt", cls: "badge-yellow" };
  }

  displayViolationInCard(ev) {
    this.activeEventId = ev.event_id;

    if (this.latestImg) {
      // Prioritize enlarged crop image with vehicle box and ID
      const imgSrc = ev.crop_image_path || ev.full_image_path || "";
      if (imgSrc) {
        this.latestImg.src = imgSrc;
        this.latestImg.style.display = "block";
        if (this.placeholderEl) this.placeholderEl.style.display = "none";
      } else {
        this.latestImg.style.display = "none";
        if (this.placeholderEl) this.placeholderEl.style.display = "block";
      }
    }

    let badgeClass = "badge-red";
    if (ev.rule_type === "wrong_way") {
      badgeClass = "badge-yellow";
    } else if (ev.rule_type === "lane_encroachment") {
      badgeClass = "badge-blue";
    }
    const ruleName = violationRuleLabel(ev.rule_type).toUpperCase();

    if (this.ruleBadge) {
      this.ruleBadge.textContent = ruleName;
      this.ruleBadge.className = `violation-badge ${badgeClass}`;
    }

    if (this.trackIdEl) {
      this.trackIdEl.textContent = `#${ev.track_id} (${ev.vehicle_type || "Phương tiện"})`;
    }

    if (this.timestampEl) {
      this.timestampEl.textContent = violationTimeLabel(ev);
    }

    if (this.reasonEl) {
      this.reasonEl.textContent = violationReasonLabel(ev);
    }
  }

  openLightbox() {
    const ev = this.events.find((e) => e.event_id === this.activeEventId) || this.events[0];
    if (!ev) return;
    const modal = document.getElementById("evidenceLightboxModal");
    const img = document.getElementById("lightboxImg");
    if (!modal || !img) return;
    this.lightboxEventId = ev.event_id;
    this.lightboxView = "full";
    this._renderLightbox(ev);
    modal.classList.add("active");
  }

  setLightboxView(view) {
    this.lightboxView = view === "crop" ? "crop" : "full";
    const ev = this.events.find((e) => e.event_id === this.lightboxEventId);
    if (ev) this._renderLightbox(ev);
  }

  _renderLightbox(ev) {
    const img = document.getElementById("lightboxImg");
    const title = document.getElementById("lightboxTitle");
    const details = document.getElementById("lightboxDetails");
    if (!img) return;

    // Default to the panoramic image so the Vietnamese label is readable.
    const imgSrc = this.lightboxView === "crop"
      ? (ev.crop_image_path || ev.full_image_path || "")
      : (ev.full_image_path || ev.crop_image_path || "");
    if (imgSrc) {
      img.src = imgSrc;
      img.style.display = "block";
    } else {
      img.src = "";
      img.style.display = "none";
    }

    if (title) {
      const ruleText = violationRuleLabel(ev.rule_type || "");
      title.textContent = `Bằng Chứng: #${ev.track_id} - ${ruleText} · ${violationTimeLabel(ev)}`;
    }

    const fullBtn = document.getElementById("lightboxFullBtn");
    const cropBtn = document.getElementById("lightboxCropBtn");
    if (fullBtn && fullBtn.classList) {
      fullBtn.classList.toggle("active", this.lightboxView !== "crop");
    }
    if (cropBtn && cropBtn.classList) {
      cropBtn.classList.toggle("active", this.lightboxView === "crop");
    }

    if (details) {
      details.innerHTML = "";
      const reason = document.createElement("span");
      reason.textContent = violationReasonLabel(ev);

      const vehicle = document.createElement("span");
      vehicle.textContent = ` | Loại xe: ${ev.vehicle_type || "Ô tô"}`;

      const review = this._reviewInfo(ev.review_status);
      const statusBadge = document.createElement("span");
      statusBadge.className = `violation-badge review-badge ${review.cls}`;
      statusBadge.textContent = review.label;

      details.appendChild(reason);
      details.appendChild(vehicle);
      details.appendChild(statusBadge);
      if (imgSrc) {
        const download = document.createElement("a");
        download.href = imgSrc;
        download.download = `${ev.event_id}.jpg`;
        download.className = "btn-primary lightbox-download";
        download.textContent = "📥 Tải Ảnh";
        details.appendChild(download);
      }
    }

    for (const [id, status] of [
      ["lightboxConfirmBtn", "confirmed"],
      ["lightboxDismissBtn", "dismissed"],
      ["lightboxPendingBtn", "pending"],
    ]) {
      const button = document.getElementById(id);
      if (button && button.classList) {
        button.classList.toggle("active", ev.review_status === status);
      }
    }
  }

  async reviewEvent(eventId, status) {
    const id = eventId || this.lightboxEventId || this.activeEventId;
    const ev = this.events.find((item) => item.event_id === id);
    if (!ev) return null;
    try {
      const res = await fetch(`/api/events/${encodeURIComponent(id)}/review/`, {
        method: "PATCH",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ review_status: status }),
      });
      const data = await res.json();
      if (!res.ok) throw new Error(data.error || "Không cập nhật được trạng thái duyệt");
      ev.review_status = data.review_status || status;
      if (data.review_note !== undefined) ev.review_note = data.review_note;
      this.render();
      if (this.lightboxEventId === id) this._renderLightbox(ev);
      // Red box disappears immediately when the violation is dismissed.
      this._syncPlayerEvents();
      return ev;
    } catch (err) {
      console.error("Error reviewing event:", err);
      return null;
    }
  }

  closeLightbox(e) {
    if (e && e.target && e.target.closest && e.target.closest(".lightbox-content") && e.target.tagName !== "BUTTON") {
      return;
    }
    const modal = document.getElementById("evidenceLightboxModal");
    if (modal) modal.classList.remove("active");
  }
}
