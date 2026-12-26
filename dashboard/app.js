(() => {
  "use strict";

  const POLL_MS = 3000;
  const API_KEY_STORAGE = "handwriting_cloud_api_key";

  const state = {
    data: null,
    chartMode: "batches", // "batches" | "attempts"
    galleryFilter: "all",
    deviceFilter: "",
    childFilter: "",
    pollTimer: null,
    isFetching: false,
  };

  const el = (id) => document.getElementById(id);

  function esc(value) {
    return String(value ?? "")
      .replace(/&/g, "&amp;")
      .replace(/</g, "&lt;")
      .replace(/>/g, "&gt;")
      .replace(/"/g, "&quot;")
      .replace(/'/g, "&#39;");
  }

  function cerClass(cer) {
    if (cer <= 20) return "cer-good";
    if (cer <= 40) return "cer-mid";
    return "cer-bad";
  }

  function cerColor(cer) {
    if (cer <= 20) return "#0d7a5f";
    if (cer <= 40) return "#b45309";
    return "#b91c1c";
  }

  function shortVariant(raw) {
    const m = String(raw || "").match(/variant[_-]?(\d+)/i);
    if (m) return `V${m[1]}`;
    return raw ? String(raw).toUpperCase() : "";
  }

  function formatTime(iso) {
    if (!iso) return "—";
    const d = new Date(iso);
    if (Number.isNaN(d.getTime())) return String(iso).slice(0, 19).replace("T", " ");
    return d.toLocaleString(undefined, {
      month: "short",
      day: "numeric",
      hour: "2-digit",
      minute: "2-digit",
    });
  }

  function formatMs(ms) {
    const n = Number(ms || 0);
    if (n <= 0) return "—";
    return n >= 1000 ? `${(n / 1000).toFixed(2)}s` : `${Math.round(n)} ms`;
  }

  function starsText(n) {
    const count = Math.max(0, Math.min(3, Number(n || 0)));
    return "★".repeat(count) + "☆".repeat(3 - count);
  }

  function tierLabel(tier) {
    if (tier === "perfect") return "Perfect";
    if (tier === "close") return "Close";
    return "Retry";
  }

  function trendLabel(trend) {
    if (trend === "improved") return "Improved";
    if (trend === "declined") return "Declined";
    if (trend === "stable") return "Stable";
    if (trend === "baseline") return "Baseline";
    return "Waiting";
  }

  function masteryLabel(status) {
    if (status === "mastered") return "Mastered";
    if (status === "on_track") return "On Track";
    if (status === "practicing") return "Practicing";
    return "Needs Focus";
  }

  function showBanner(msg, kind = "") {
    const banner = el("statusBanner");
    if (!msg) {
      banner.hidden = true;
      banner.textContent = "";
      banner.className = "status-banner";
      return;
    }
    banner.textContent = msg;
    banner.className = `status-banner ${kind}`.trim();
    banner.hidden = false;
  }

  function setLiveState(online) {
    const badge = el("liveBadge");
    const text = el("liveText");
    if (online) {
      badge.classList.remove("offline");
      text.textContent = "LIVE · Polling 3s";
    } else {
      badge.classList.add("offline");
      text.textContent = "OFFLINE · Retrying";
    }
  }

  function syncFiltersUI(data) {
    const devSel = el("deviceFilter");
    const devices = Array.isArray(data.devices) ? data.devices : [];
    const curDev = state.deviceFilter;
    const devOpts = ['<option value="">All Devices</option>']
      .concat(devices.map((d) => `<option value="${esc(d)}">${esc(d)}</option>`))
      .join("");
    if (devSel.innerHTML !== devOpts) {
      devSel.innerHTML = devOpts;
      devSel.value = devices.includes(curDev) ? curDev : "";
    }

    const childSel = el("childFilter");
    const children = Array.isArray(data.children) ? data.children : [];
    if (children.length > 1) {
      childSel.hidden = false;
      const curChild = state.childFilter;
      const childOpts = ['<option value="">All Students</option>']
        .concat(children.map((c) => `<option value="${esc(c)}">${esc(c)}</option>`))
        .join("");
      if (childSel.innerHTML !== childOpts) {
        childSel.innerHTML = childOpts;
        childSel.value = children.includes(curChild) ? curChild : "";
      }
    } else {
      childSel.hidden = true;
    }
  }

  function renderKPIs(data) {
    const k = data.kpis || {};
    const total = Number(k.total_attempts || 0);

    if (total > 0) {
      const avgCer = Number(k.avg_cer_pct || 0);
      const charAcc = Number(k.avg_char_accuracy_pct ?? Math.max(0, 100 - avgCer));
      el("kpiAvgCer").textContent = `${avgCer.toFixed(1)}%`;
      el("kpiAvgCer").className = `kpi-value ${cerClass(avgCer)}`;
      el("kpiCharAcc").textContent = `Char Acc: ${charAcc.toFixed(1)}% (100% − CER)`;
      const meter = el("kpiCerMeter");
      meter.style.width = `${Math.max(0, Math.min(100, charAcc))}%`;
      meter.style.background = cerColor(avgCer);
    } else {
      el("kpiAvgCer").textContent = "--%";
      el("kpiAvgCer").className = "kpi-value";
      el("kpiCharAcc").textContent = "Char Acc: --%";
      el("kpiCerMeter").style.width = "0%";
    }

    el("kpiTotalAttempts").textContent = String(total);
    el("kpiPerfect").textContent = `${k.perfect_count || 0} Perfect`;
    el("kpiClose").textContent = `${k.close_count || 0} Close`;
    el("kpiRetry").textContent = `${k.retry_count || 0} Retry`;
    el("kpiImagesCount").textContent = `${k.images_count || 0} captured images synced`;

    const latestBatchNo = Number(k.latest_batch_no || 0);
    const trend = k.latest_batch_trend || "none";
    el("kpiLatestBatch").textContent = latestBatchNo > 0 ? `B#${latestBatchNo}` : "—";
    const tb = el("kpiTrendBadge");
    tb.textContent = trendLabel(trend);
    tb.className = `trend-badge trend-${trend}`;

    if (latestBatchNo > 0 && k.latest_batch_cer_pct !== null && k.latest_batch_cer_pct !== undefined) {
      const delta = k.latest_batch_cer_delta_pp;
      if (delta === null || delta === undefined) {
        el("kpiBatchDelta").textContent = `Batch CER: ${Number(k.latest_batch_cer_pct).toFixed(1)}% (baseline)`;
      } else {
        const sign = delta > 0 ? "+" : "";
        el("kpiBatchDelta").textContent = `Batch CER: ${Number(k.latest_batch_cer_pct).toFixed(1)}% (${sign}${Number(delta).toFixed(1)} pp)`;
      }
    } else {
      el("kpiBatchDelta").textContent = "Complete 5 attempts to form a batch";
    }
    el("kpiBatchesCount").textContent = `${k.total_batches || 0} improvement batches recorded`;

    el("kpiPoints").innerHTML = `${k.total_points || 0} <span class="kpi-unit">pts</span>`;
    el("kpiStars").textContent = `★ ${k.total_stars || 0} stars earned`;
    el("kpiResponseTime").textContent = `Avg response: ${formatMs(k.avg_response_time_ms)}`;
  }

  function renderChart(data) {
    const svg = el("cerChart");
    const empty = el("chartEmpty");
    const tooltip = el("chartTooltip");
    tooltip.hidden = true;

    const batches = Array.isArray(data.batches) ? data.batches : [];
    const attempts = Array.isArray(data.recent_attempts_chronological)
      ? data.recent_attempts_chronological
      : [];

    // Auto-switch nicely if no batches exist yet but attempts do
    let mode = state.chartMode;
    let points = [];
    if (mode === "batches") {
      points = batches.map((b) => ({
        label: `B#${b.batch_no}`,
        cer: Number(b.avg_cer_pct || 0),
        charAcc: Number(b.avg_char_accuracy_pct || 0),
        title: `Batch #${b.batch_no} (${b.attempts} attempts)`,
        lines: [
          `Avg CER: ${Number(b.avg_cer_pct).toFixed(1)}%`,
          `Char Acc: ${Number(b.avg_char_accuracy_pct).toFixed(1)}%`,
          b.cer_delta_pp === null || b.cer_delta_pp === undefined
            ? "Baseline batch"
            : `Δ CER: ${b.cer_delta_pp > 0 ? "+" : ""}${Number(b.cer_delta_pp).toFixed(1)} pp`,
          `P/C/R: ${b.perfect}/${b.close}/${b.retry} · ${trendLabel(b.trend)}`,
        ],
      }));
    } else {
      points = attempts.map((a, idx) => ({
        label: `#${a.attempt_id || idx + 1}`,
        cer: Number(a.cer_pct || 0),
        charAcc: Number(a.char_accuracy_pct || 0),
        title: `Attempt #${a.attempt_id} — ${a.expected_word}`,
        lines: [
          `Recognized: "${a.recognized_word || "∅"}"`,
          `CER: ${Number(a.cer_pct).toFixed(1)}% · Char Acc: ${Number(a.char_accuracy_pct).toFixed(1)}%`,
          `Tier: ${tierLabel(a.tier)} · ${starsText(a.stars)}`,
          `${shortVariant(a.selected_variant) || "OCR"} · ${formatMs(a.response_time_ms)}`,
        ],
      }));
    }

    if (points.length === 0) {
      svg.style.display = "none";
      empty.hidden = false;
      empty.textContent =
        mode === "batches" && attempts.length > 0
          ? "No 5-attempt batch completed yet. Switch to 'Recent Attempts' above to inspect live attempts."
          : "No data yet. Capture an attempt on the Raspberry Pi or run the uploader CLI to stream live results.";
      return;
    }

    svg.style.display = "block";
    empty.hidden = true;

    const W = 920;
    const H = 290;
    const padL = 56;
    const padR = 26;
    const padT = 26;
    const padB = 44;
    const plotW = W - padL - padR;
    const plotH = H - padT - padB;
    const yMax = Math.max(100, Math.ceil(Math.max(...points.map((p) => p.cer)) / 10) * 10);

    const xOf = (i) =>
      points.length === 1 ? padL + plotW / 2 : padL + (plotW * i) / (points.length - 1);
    const yOf = (cer) => padT + plotH * (1 - Math.max(0, Math.min(yMax, cer)) / yMax);

    let out = "";

    // Gridlines
    for (let v = 0; v <= yMax; v += 20) {
      const y = yOf(v);
      out += `<line x1="${padL}" y1="${y.toFixed(1)}" x2="${W - padR}" y2="${y.toFixed(1)}" stroke="#e6eae0" stroke-width="1"/>`;
      out += `<text x="${padL - 10}" y="${(y + 4).toFixed(1)}" text-anchor="end" fill="#64748b" font-size="11" font-weight="600">${v}%</text>`;
    }

    // 20% CER (= 80% Char Acc target) dashed reference line
    const targetY = yOf(20);
    out += `<line x1="${padL}" y1="${targetY.toFixed(1)}" x2="${W - padR}" y2="${targetY.toFixed(1)}" stroke="#0d7a5f" stroke-width="1.6" stroke-dasharray="6,5"/>`;
    out += `<rect x="${W - padR - 186}" y="${(targetY - 19).toFixed(1)}" width="184" height="17" rx="4" fill="#e6f4ef"/>`;
    out += `<text x="${W - padR - 94}" y="${(targetY - 7).toFixed(1)}" text-anchor="middle" fill="#095c47" font-size="10.5" font-weight="700">Target ≤ 20% CER (80% Acc)</text>`;

    // Axes
    out += `<line x1="${padL}" y1="${padT}" x2="${padL}" y2="${padT + plotH}" stroke="#94a3b8" stroke-width="1.2"/>`;
    out += `<line x1="${padL}" y1="${padT + plotH}" x2="${W - padR}" y2="${padT + plotH}" stroke="#94a3b8" stroke-width="1.2"/>`;

    // Area + line
    if (points.length > 1) {
      const linePts = points.map((p, i) => `${xOf(i).toFixed(1)},${yOf(p.cer).toFixed(1)}`).join(" ");
      const areaPts = `${xOf(0).toFixed(1)},${(padT + plotH).toFixed(1)} ${linePts} ${xOf(points.length - 1).toFixed(1)},${(padT + plotH).toFixed(1)}`;
      out += `<defs><linearGradient id="cerAreaGrad" x1="0" y1="0" x2="0" y2="1"><stop offset="0%" stop-color="#0d7a5f" stop-opacity="0.22"/><stop offset="100%" stop-color="#0d7a5f" stop-opacity="0.02"/></linearGradient></defs>`;
      out += `<polygon points="${areaPts}" fill="url(#cerAreaGrad)"/>`;
      out += `<polyline points="${linePts}" fill="none" stroke="#0b1320" stroke-width="2.5" stroke-linejoin="round" stroke-linecap="round"/>`;
    }

    // X-axis label stride to prevent crowding
    const maxLabels = 12;
    const stride = Math.max(1, Math.ceil(points.length / maxLabels));

    points.forEach((p, i) => {
      const x = xOf(i);
      const y = yOf(p.cer);
      const color = cerColor(p.cer);
      if (i % stride === 0 || i === points.length - 1) {
        out += `<text x="${x.toFixed(1)}" y="${H - 18}" text-anchor="middle" fill="#475569" font-size="11" font-weight="600">${esc(p.label)}</text>`;
      }
      if (points.length <= 14) {
        const ly = y < padT + 22 ? y + 18 : y - 10;
        out += `<text x="${x.toFixed(1)}" y="${ly.toFixed(1)}" text-anchor="middle" fill="${color}" font-size="10.5" font-weight="700">${p.cer.toFixed(0)}%</text>`;
      }
      out += `<circle class="chart-dot" data-idx="${i}" cx="${x.toFixed(1)}" cy="${y.toFixed(1)}" r="${points.length > 25 ? 4.5 : 6}" fill="${color}" stroke="#ffffff" stroke-width="2" style="cursor:pointer"/>`;
    });

    out += `<text x="16" y="${padT + plotH / 2}" transform="rotate(-90 16 ${padT + plotH / 2})" text-anchor="middle" fill="#475569" font-size="11" font-weight="700">CER % (lower is better)</text>`;

    svg.innerHTML = out;

    const dots = svg.querySelectorAll(".chart-dot");
    const wrap = svg.parentElement;
    dots.forEach((dot) => {
      dot.addEventListener("mouseenter", () => {
        const idx = Number(dot.getAttribute("data-idx"));
        const p = points[idx];
        if (!p) return;
        tooltip.innerHTML = `<strong>${esc(p.title)}</strong><br>${p.lines.map(esc).join("<br>")}`;
        tooltip.hidden = false;
        const rect = dot.getBoundingClientRect();
        const wrapRect = wrap.getBoundingClientRect();
        let left = rect.left - wrapRect.left + rect.width / 2 - 105;
        left = Math.max(8, Math.min(wrapRect.width - 230, left));
        let top = rect.top - wrapRect.top - tooltip.offsetHeight - 10;
        if (top < 6) top = rect.bottom - wrapRect.top + 10;
        tooltip.style.left = `${left}px`;
        tooltip.style.top = `${top}px`;
      });
      dot.addEventListener("mouseleave", () => {
        tooltip.hidden = true;
      });
    });
  }

  function renderBatchesTable(data) {
    const batches = Array.isArray(data.batches) ? data.batches : [];
    el("batchTableCount").textContent = `${batches.length} ${batches.length === 1 ? "batch" : "batches"}`;
    const body = el("batchesTableBody");
    if (batches.length === 0) {
      body.innerHTML = '<tr><td colspan="8" class="table-empty">No 5-attempt batches received yet.</td></tr>';
      return;
    }

    body.innerHTML = batches
      .slice()
      .reverse()
      .map((b) => {
        const cer = Number(b.avg_cer_pct || 0);
        const charAcc = Number(b.avg_char_accuracy_pct || 0);
        const delta = b.cer_delta_pp;
        let deltaHtml = '<span class="delta-flat">—</span>';
        if (delta !== null && delta !== undefined) {
          const d = Number(delta);
          const sign = d > 0 ? "+" : "";
          const cls = d < -0.05 ? "delta-good" : d > 0.05 ? "delta-bad" : "delta-flat";
          deltaHtml = `<span class="${cls}">${sign}${d.toFixed(1)} pp</span>`;
        }
        return `
          <tr>
            <td><strong>#${b.batch_no}</strong><br><small style="color:#64748b">${esc(formatTime(b.created_at))}</small></td>
            <td>${b.perfect} / ${b.close} / ${b.retry}</td>
            <td class="${cerClass(cer)}">${cer.toFixed(1)}%</td>
            <td>${deltaHtml}</td>
            <td>${charAcc.toFixed(1)}%</td>
            <td><span class="stars">★</span> ${Number(b.avg_stars || 0).toFixed(1)}</td>
            <td>${formatMs(b.avg_response_time_ms)}</td>
            <td><span class="trend-badge trend-${esc(b.trend)}">${esc(trendLabel(b.trend))}</span></td>
          </tr>
        `;
      })
      .join("");
  }

  function renderWordsTable(data) {
    const words = Array.isArray(data.word_mastery) ? data.word_mastery : [];
    el("wordTableCount").textContent = `${words.length} ${words.length === 1 ? "word" : "words"}`;
    const body = el("wordsTableBody");
    if (words.length === 0) {
      body.innerHTML = '<tr><td colspan="6" class="table-empty">No words practiced yet.</td></tr>';
      return;
    }

    body.innerHTML = words
      .map((w) => {
        const bestCer = Number(w.best_cer_pct || 0);
        const avgCer = Number(w.avg_cer_pct || 0);
        return `
          <tr>
            <td><strong>${esc(w.word)}</strong></td>
            <td>${w.attempts}</td>
            <td class="${cerClass(bestCer)}">${bestCer.toFixed(1)}%</td>
            <td class="${cerClass(avgCer)}">${avgCer.toFixed(1)}%</td>
            <td><span class="mono-word">${esc(w.last_recognized || "∅")}</span></td>
            <td><span class="status-pill status-${esc(w.mastery_status)}">${esc(masteryLabel(w.mastery_status))}</span></td>
          </tr>
        `;
      })
      .join("");
  }

  function renderGallery(data) {
    const all = Array.isArray(data.attempts) ? data.attempts : [];
    const f = state.galleryFilter;
    const items = all.filter((a) => {
      if (f === "images") return Boolean(a.image_url);
      if (f === "perfect" || f === "close" || f === "retry") return a.tier === f;
      return true;
    });

    const grid = el("galleryGrid");
    const empty = el("galleryEmpty");
    if (items.length === 0) {
      grid.innerHTML = "";
      empty.hidden = false;
      return;
    }
    empty.hidden = true;

    grid.innerHTML = items
      .map((a, idx) => {
        const cer = Number(a.cer_pct || 0);
        const charAcc = Number(a.char_accuracy_pct || 0);
        const vTag = shortVariant(a.selected_variant);
        const thumb = a.image_url
          ? `<img src="${esc(a.image_url)}" alt="Captured handwriting for ${esc(a.expected_word)}" loading="lazy" />`
          : `<div class="attempt-thumb-placeholder">No photo attached<br><small>(metadata only)</small></div>`;
        return `
          <article class="attempt-card" data-attempt-idx="${idx}" tabindex="0" role="button" aria-label="Inspect attempt ${a.attempt_id} ${esc(a.expected_word)}">
            <div class="attempt-thumb">
              ${thumb}
              <span class="attempt-id-tag">#${a.attempt_id}</span>
              <span class="attempt-tier-tag pill pill-${esc(a.tier)}">${esc(tierLabel(a.tier))}</span>
            </div>
            <div class="attempt-body">
              <div class="attempt-words">
                <span class="expected-label">${esc(a.expected_word)}</span>
                <span class="recognized-label" title="${esc(a.recognized_word)}">→ ${esc(a.recognized_word || "∅")}</span>
              </div>
              <div class="attempt-metrics">
                <span class="${cerClass(cer)}">CER ${cer.toFixed(1)}%</span>
                <span>Acc ${charAcc.toFixed(1)}%</span>
                <span class="stars" title="${a.stars} stars">${starsText(a.stars)}</span>
              </div>
              <div class="attempt-meta-row">
                <span>${esc(formatTime(a.timestamp))}</span>
                <span>${vTag ? `<span class="variant-pill">${esc(vTag)}</span>` : esc(a.device_id)}</span>
              </div>
            </div>
          </article>
        `;
      })
      .join("");

    grid.querySelectorAll(".attempt-card").forEach((card) => {
      const open = () => {
        const idx = Number(card.getAttribute("data-attempt-idx"));
        if (items[idx]) openLightbox(items[idx]);
      };
      card.addEventListener("click", open);
      card.addEventListener("keydown", (e) => {
        if (e.key === "Enter" || e.key === " ") {
          e.preventDefault();
          open();
        }
      });
    });
  }

  function openLightbox(a) {
    el("lightboxTitle").textContent = `Attempt #${a.attempt_id} — Target: "${a.expected_word}"`;
    el("lightboxMeta").textContent = `${a.device_id} · Student: ${a.child_id} · ${formatTime(a.timestamp)}`;

    const img = el("lightboxImg");
    const noImg = el("lightboxNoImg");
    if (a.image_url) {
      img.src = a.image_url;
      img.hidden = false;
      noImg.hidden = true;
    } else {
      img.hidden = true;
      noImg.hidden = false;
    }

    const cer = Number(a.cer_pct || 0);
    const charAcc = Number(a.char_accuracy_pct || 0);
    const variants = Array.isArray(a.variants) ? a.variants : [];
    const variantsHtml = variants.length
      ? `
        <div class="variants-box">
          <h4>4-Variant Preprocessing Predictions</h4>
          ${variants
            .map((v) => {
              const isSel = v.key && v.key === a.selected_variant;
              return `
                <div class="variant-row ${isSel ? "selected" : ""}">
                  <span><strong>${esc(shortVariant(v.key) || v.key)}</strong>${isSel ? " · Selected" : ""}</span>
                  <span class="mono-word">${esc(v.prediction || "∅")}</span>
                  <span style="color:#64748b">${formatMs(v.inference_ms)}</span>
                </div>
              `;
            })
            .join("")}
        </div>
      `
      : "";

    const dbnetText =
      a.dbnet_success === null || a.dbnet_success === undefined
        ? "—"
        : a.dbnet_success
          ? `Detected (${Number(a.dbnet_confidence || 0).toFixed(2)})`
          : "Fallback / Not detected";

    el("lightboxDetails").innerHTML = `
      <div class="detail-grid">
        <div class="detail-item"><span>Recognized</span><strong>${esc(a.recognized_word || "∅")}</strong></div>
        <div class="detail-item"><span>Tier / Stars</span><strong>${esc(tierLabel(a.tier))} · ${starsText(a.stars)}</strong></div>
        <div class="detail-item"><span>CER ↓</span><strong class="${cerClass(cer)}">${cer.toFixed(2)}%</strong></div>
        <div class="detail-item"><span>Char Accuracy</span><strong>${charAcc.toFixed(2)}%</strong></div>
        <div class="detail-item"><span>Edit Distance</span><strong>${a.edit_distance} chars</strong></div>
        <div class="detail-item"><span>Response Time</span><strong>${formatMs(a.response_time_ms)}</strong></div>
        <div class="detail-item"><span>Selected Variant</span><strong>${esc(shortVariant(a.selected_variant) || "—")}</strong></div>
        <div class="detail-item"><span>DBNet Text Box</span><strong>${esc(dbnetText)}</strong></div>
      </div>
      ${variantsHtml}
    `;

    el("lightbox").hidden = false;
  }

  function closeLightbox() {
    el("lightbox").hidden = true;
  }

  function renderAll(data) {
    state.data = data;
    syncFiltersUI(data);
    renderKPIs(data);
    renderChart(data);
    renderBatchesTable(data);
    renderWordsTable(data);
    renderGallery(data);
    el("lastUpdatedText").textContent = `Last updated: ${new Date().toLocaleTimeString()}`;
  }

  async function fetchDashboard() {
    if (state.isFetching) return;
    state.isFetching = true;
    try {
      const params = new URLSearchParams();
      if (state.deviceFilter) params.set("device", state.deviceFilter);
      if (state.childFilter) params.set("child", state.childFilter);
      const url = `/api/dashboard${params.toString() ? `?${params.toString()}` : ""}`;
      const res = await fetch(url, { cache: "no-store" });
      if (!res.ok) throw new Error(`HTTP ${res.status}`);
      const data = await res.json();
      setLiveState(true);
      renderAll(data);
    } catch (err) {
      setLiveState(false);
    } finally {
      state.isFetching = false;
    }
  }

  async function clearDemoData() {
    const ok = window.confirm(
      "Clear ALL stored attempts, 5-attempt batches, and uploaded handwriting images from this cloud server?"
    );
    if (!ok) return;

    let apiKey = localStorage.getItem(API_KEY_STORAGE) || "group26310";
    let res = await fetch("/api/reset", {
      method: "POST",
      headers: { "X-API-Key": apiKey },
    });

    if (res.status === 401) {
      const entered = window.prompt("Enter CLOUD_API_KEY to clear server data:", apiKey);
      if (entered === null) return;
      apiKey = entered.trim();
      localStorage.setItem(API_KEY_STORAGE, apiKey);
      res = await fetch("/api/reset", {
        method: "POST",
        headers: { "X-API-Key": apiKey },
      });
    }

    if (!res.ok) {
      showBanner(`Could not clear data (HTTP ${res.status}). Check your API key.`, "error");
      return;
    }
    showBanner("Cloud database and uploaded images cleared.", "ok");
    setTimeout(() => showBanner(""), 3500);
    await fetchDashboard();
  }

  function wireEvents() {
    el("deviceFilter").addEventListener("change", (e) => {
      state.deviceFilter = e.target.value;
      fetchDashboard();
    });
    el("childFilter").addEventListener("change", (e) => {
      state.childFilter = e.target.value;
      fetchDashboard();
    });
    el("refreshBtn").addEventListener("click", () => fetchDashboard());
    el("clearBtn").addEventListener("click", () => clearDemoData());

    el("modeBatchesBtn").addEventListener("click", () => {
      state.chartMode = "batches";
      el("modeBatchesBtn").classList.add("active");
      el("modeBatchesBtn").setAttribute("aria-selected", "true");
      el("modeAttemptsBtn").classList.remove("active");
      el("modeAttemptsBtn").setAttribute("aria-selected", "false");
      if (state.data) renderChart(state.data);
    });
    el("modeAttemptsBtn").addEventListener("click", () => {
      state.chartMode = "attempts";
      el("modeAttemptsBtn").classList.add("active");
      el("modeAttemptsBtn").setAttribute("aria-selected", "true");
      el("modeBatchesBtn").classList.remove("active");
      el("modeBatchesBtn").setAttribute("aria-selected", "false");
      if (state.data) renderChart(state.data);
    });

    el("galleryFilters").querySelectorAll(".filter-pill").forEach((btn) => {
      btn.addEventListener("click", () => {
        el("galleryFilters").querySelectorAll(".filter-pill").forEach((b) => b.classList.remove("active"));
        btn.classList.add("active");
        state.galleryFilter = btn.getAttribute("data-filter") || "all";
        if (state.data) renderGallery(state.data);
      });
    });

    el("lightboxClose").addEventListener("click", closeLightbox);
    el("lightboxBackdrop").addEventListener("click", closeLightbox);
    document.addEventListener("keydown", (e) => {
      if (e.key === "Escape") closeLightbox();
    });
  }

  wireEvents();
  fetchDashboard().then(() => {
    // If no batches yet but individual attempts already exist, default view to attempts so the chart is immediately useful
    if (
      state.data &&
      (!state.data.batches || state.data.batches.length === 0) &&
      state.data.attempts &&
      state.data.attempts.length > 0
    ) {
      el("modeAttemptsBtn").click();
    }
  });
  state.pollTimer = window.setInterval(fetchDashboard, POLL_MS);
})();
