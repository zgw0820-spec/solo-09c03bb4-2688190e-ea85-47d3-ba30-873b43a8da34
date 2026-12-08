/* APNG 验片台前端：上传 / 样片加载 / 按原帧号跳看 / 双模式合成预览 / 未知区域叠加。 */
"use strict";

const $ = (sel) => document.querySelector(sel);

const state = {
  aid: null,
  report: null,
  index: 0,
  mode: "display", // display | post
  showMask: true,
  showFrame: true,
  loadingImage: false,
  imgSeq: 0,
};

const els = {
  fileInput: $("#fileInput"),
  sampleButtons: $("#sampleButtons"),
  errorBanner: $("#errorBanner"),
  errorCode: $("#errorCode"),
  errorMessage: $("#errorMessage"),
  errorClose: $("#errorClose"),
  workspace: $("#workspace"),
  healthDot: $("#healthDot"),
  healthText: $("#healthText"),
  frameJump: $("#frameJump"),
  jumpBtn: $("#jumpBtn"),
  prevFrame: $("#prevFrame"),
  nextFrame: $("#nextFrame"),
  currentFrameLabel: $("#currentFrameLabel"),
  totalFramesLabel: $("#totalFramesLabel"),
  frameList: $("#frameList"),
  fileSummary: $("#fileSummary"),
  modeDisplay: $("#modeDisplay"),
  modePost: $("#modePost"),
  toggleMask: $("#toggleMask"),
  toggleFrame: $("#toggleFrame"),
  rawFrameLink: $("#rawFrameLink"),
  stageSpinner: $("#stageSpinner"),
  previewImg: $("#previewImg"),
  overlaySvg: $("#overlaySvg"),
  overlayRects: $("#overlayRects"),
  frameCaption: $("#frameCaption"),
  diagnoseBody: $("#diagnoseBody"),
  unknownList: $("#unknownList"),
  problemList: $("#problemList"),
  problemCount: $("#problemCount"),
  narrativeHint: $("#narrativeHint"),
  reloadBtn: $("#reloadBtn"),
};

/* ---------------- 基础设施 ---------------- */

function showError(code, message) {
  els.errorCode.textContent = code || "error";
  els.errorMessage.textContent = message || "发生未知错误";
  els.errorBanner.hidden = false;
}

function clearError() {
  els.errorBanner.hidden = true;
}

els.errorClose.addEventListener("click", clearError);

async function apiFetch(url, options) {
  const res = await fetch(url, options);
  let payload = null;
  try {
    payload = await res.json();
  } catch (_) {
    payload = null;
  }
  if (!res.ok) {
    const err = (payload && payload.error) || {
      code: "http_" + res.status,
      message: (payload && payload.detail) || `请求失败（HTTP ${res.status}）`,
    };
    throw err;
  }
  return payload;
}

async function checkHealth() {
  try {
    const h = await apiFetch("/healthz");
    els.healthDot.className = "health-dot ok";
    els.healthText.textContent = "服务正常";
    return h;
  } catch (_) {
    els.healthDot.className = "health-dot bad";
    els.healthText.textContent = "服务不可用";
  }
}

/* ---------------- 样片列表与加载 ---------------- */

async function loadSamples() {
  try {
    const data = await apiFetch("/api/samples");
    els.sampleButtons.innerHTML = "";
    for (const s of data.samples) {
      const btn = document.createElement("button");
      btn.type = "button";
      btn.className = "sample-chip";
      btn.title = s.description || s.file;
      const tagClass = s.kind === "fatal" ? "fatal" : s.kind === "damaged" ? "damaged" : s.kind === "control" ? "control" : s.kind === "normal" ? "normal" : "sample";
      const tagText = s.kind === "fatal" ? "负例" : s.kind === "damaged" ? "坏帧场景" : s.kind === "control" ? "控制块" : s.kind === "normal" ? "正常" : "样片";
      btn.innerHTML = `<span class="tag ${tagClass}">${tagText}</span>${escapeHtml(s.title)}`;
      btn.addEventListener("click", () => loadSample(s.id, btn));
      els.sampleButtons.appendChild(btn);
    }
  } catch (err) {
    els.sampleButtons.innerHTML = `<span class="muted">样片列表加载失败：${escapeHtml(err.message || "")}</span>`;
  }
}

async function loadSample(sampleId, btn) {
  clearError();
  const oldText = btn ? btn.textContent : null;
  if (btn) { btn.disabled = true; btn.textContent = "检查中…"; }
  try {
    const data = await apiFetch(`/api/inspect/sample/${encodeURIComponent(sampleId)}`, { method: "POST" });
    applyReport(data.analysis_id, data.report);
  } catch (err) {
    // 致命样片（签名/截断）按预期报错；保留当前报告，方便继续点其他样片。
    showError(err.code || "inspect_failed", err.message || "样片检查失败");
  } finally {
    if (btn) { btn.disabled = false; btn.textContent = oldText; }
  }
}

async function uploadFile(file) {
  if (!file) return;
  clearError();
  const form = new FormData();
  form.append("file", file);
  try {
    const data = await apiFetch("/api/inspect", { method: "POST", body: form });
    applyReport(data.analysis_id, data.report);
  } catch (err) {
    showError(err.code || "upload_failed", err.message || "上传检查失败");
  } finally {
    els.fileInput.value = "";
  }
}

els.fileInput.addEventListener("change", (e) => uploadFile(e.target.files[0]));

els.reloadBtn.addEventListener("click", async () => {
  if (!state.aid) return;
  try {
    const data = await apiFetch(`/api/analysis/${state.aid}`);
    applyReport(state.aid, data.report, true);
  } catch (err) {
    showError(err.code || "refresh_failed", err.message);
  }
});

/* 拖拽上传 */
let dragDepth = 0;
window.addEventListener("dragenter", (e) => {
  if (e.dataTransfer && Array.from(e.dataTransfer.types).includes("Files")) {
    dragDepth++;
    document.body.classList.add("dragging");
  }
});
window.addEventListener("dragover", (e) => e.preventDefault());
window.addEventListener("dragleave", () => {
  dragDepth = Math.max(0, dragDepth - 1);
  if (dragDepth === 0) document.body.classList.remove("dragging");
});
window.addEventListener("drop", (e) => {
  e.preventDefault();
  dragDepth = 0;
  document.body.classList.remove("dragging");
  const file = e.dataTransfer && e.dataTransfer.files && e.dataTransfer.files[0];
  if (file) uploadFile(file);
});

/* ---------------- 报告渲染 ---------------- */

function escapeHtml(s) {
  return String(s == null ? "" : s).replace(/[&<>"']/g, (c) => ({
    "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;",
  }[c]));
}

function disposeShort(d) {
  if (!d) return "—";
  if (d.dispose === 1) return "CLEAR";
  if (d.dispose === 2) return "PREV";
  if (d.dispose === 0) return "KEEP";
  return `BAD${d.dispose}`;
}

const STAGE_LABELS = {
  fctl_crc: "fcTL_CRC",
  illegal_dispose: "非法处置码",
  bad_region: "帧区域非法",
  out_of_canvas: "超出画布",
  crc: "块CRC",
  inflate: "zlib 解压",
  scanline_length: "扫描线长度",
  bad_filter: "非法滤波器",
  no_data: "无像素数据",
  bad_fdat: "fdAT 序列号",
};

function stageLabel(code) {
  return STAGE_LABELS[code] || code || "error";
}

function applyReport(aid, report, keepIndex = false) {
  state.aid = aid;
  state.report = report;
  if (!keepIndex) state.index = 0;
  state.index = Math.min(state.index, report.frames.length - 1);
  els.workspace.hidden = false;
  renderSummary(report);
  renderFrameList(report);
  renderProblemList(report);
  renderNarrative(report);
  selectFrame(state.index);
}

function renderSummary(r) {
  const a = r.apng;
  const rows = [
    ["文件名", r.filename],
    ["大小", `${r.file_size} B`],
    ["SHA-256", r.sha256.slice(0, 16) + "…"],
    ["画布", `${r.canvas.width} × ${r.canvas.height}`],
    ["帧数", `${a.frame_count}（acTL 声明 ${a.acTL_num_frames ?? "—"}）`],
    ["循环", a.acTL_num_plays === 0 ? "无限循环 (0)" : `${a.acTL_num_plays ?? "—"} 次`],
    ["格式", "8-bit RGBA · 非交错"],
  ];
  els.fileSummary.innerHTML = rows
    .map(([k, v]) => `<dt>${escapeHtml(k)}</dt><dd>${escapeHtml(v)}</dd>`)
    .join("") +
    (r.warnings && r.warnings.length
      ? `<li class="warn-list" style="grid-column:1/-1">${r.warnings.map(escapeHtml).join("<br>")}</li>`
      : "");
}

function renderFrameList(r) {
  els.totalFramesLabel.textContent = String(r.frames.length);
  els.frameList.innerHTML = "";
  for (const f of r.frames) {
    const btn = document.createElement("button");
    btn.type = "button";
    btn.className = "frame-item";
    btn.dataset.index = String(f.index);
    const pixelDamaged = f.status !== "ok";
    const ci = f.control_issue;
    const dotClass = pixelDamaged
      ? "damaged"
      : ci
        ? "control"
        : f.has_unknown_display || f.has_unknown_post
          ? "unknown"
          : "";
    let badgeClass = "ok";
    let badgeText = "正常";
    if (pixelDamaged) {
      badgeClass = "bad";
      badgeText = ci && ci.code === "fctl_crc" ? "fcTL CRC坏" : "缺损";
    } else if (ci) {
      badgeClass = "control";
      badgeText = ci.code === "illegal_dispose" ? "处置码非法" : "控制块";
    }
    const c = f.control;
    let sub = "整幅";
    if (c) {
      sub = `${c.width}×${c.height}@(${c.x},${c.y}) · ${disposeShort(c)} · ${c.delay_ms ?? "?"}ms`;
      if (c.crc_ok === false) sub += " · fcTL-CRC坏";
      if (c.dispose_valid === false) sub += ` · dispose=${c.dispose}非法`;
    }
    btn.innerHTML = `
      <span class="frame-dot ${dotClass}"></span>
      <span class="frame-meta">
        <span class="fidx">帧 #${f.index} <span class="muted" style="font-weight:400">/ 第${f.ordinal}帧</span></span>
        <span class="fsub">${escapeHtml(sub)}</span>
      </span>
      <span class="frame-badge ${badgeClass}">${badgeText}</span>`;
    btn.addEventListener("click", () => selectFrame(f.index));
    els.frameList.appendChild(btn);
  }
}

function renderProblemList(r) {
  const bad = r.frames.filter((f) => f.status !== "ok" || f.control_issue);
  els.problemCount.textContent = String(bad.length);
  if (!bad.length) {
    els.problemList.innerHTML = `<div class="problem-empty">✓ 所有帧 fcTL 控制块与像素块校验通过，未发现问题帧。</div>`;
    return;
  }
  els.problemList.innerHTML = "";
  for (const f of bad) {
    const btn = document.createElement("button");
    btn.type = "button";
    const ci = f.control_issue;
    const controlOnly = f.status === "ok" && ci;
    btn.className = "problem-item" + (controlOnly ? " control-issue" : "");
    const headCode = ci && (f.status === "ok" || ci.code === "fctl_crc")
      ? stageLabel(ci.code)
      : stageLabel(f.error && f.error.stage);
    const headColor = controlOnly ? "#ffd45e" : "#ff8a7a";
    const message = (ci && ci.message) || (f.error && f.error.message) || "";
    const tag = ci ? `<span class="p-kind ${controlOnly ? "warn" : "bad"}">fcTL 控制块</span>` : "";
    btn.innerHTML = `
      <div class="phead"><span>帧 #${f.index} ${tag}</span><span style="color:${headColor}">${escapeHtml(headCode)}</span></div>
      <div class="pmsg">${escapeHtml(message || "")}</div>`;
    btn.addEventListener("click", () => selectFrame(f.index));
    els.problemList.appendChild(btn);
  }
}

function renderNarrative(r) {
  const steps = [];
  steps.push(`<div class="step"><span class="num">1</span><div>在左侧输入<b>原帧号</b>或用 <b>← →</b> 逐帧跳看；主图始终是<b>整幅合成 PNG</b>，无需导出全片。两种视图与右侧逐帧报告同源。</div></div>`);

  const crcFrames = r.frames.filter((f) => f.control_issue && f.control_issue.code === "fctl_crc");
  const illegalFrames = r.frames.filter((f) => f.control_issue && f.control_issue.code === "illegal_dispose");
  const pixelBad = r.frames.filter((f) => f.status !== "ok" && !(f.control_issue && f.control_issue.code === "fctl_crc"));

  if (crcFrames.length) {
    const ids = crcFrames.map((f) => `#${f.index}`).join("、");
    const f = crcFrames[0];
    steps.push(`<div class="step"><span class="num">2</span><div><b class="warn-text">fcTL CRC 不符</b>：帧 ${ids} 的控制块长度正常但 CRC 对不上，几何与处置不可信——该帧<b>播放态和还原后都把整幅画布标为未知</b>（红/琥珀斜纹），诊断卡给出存储/实算 CRC。</div></div>`);
    const restorer = r.frames.find((g) => g.index > f.index && g.control && g.control.dispose === 2 &&
      g.unknown_post.some((u) => u.x === 0 && u.y === 0 && u.width === r.canvas.width && u.height === r.canvas.height));
    if (restorer) {
      steps.push(`<div class="step"><span class="num">3</span><div>跳到 <b>帧 #${restorer.index}</b> 的「播放态整幅」：后续全幅好帧 SOURCE 覆盖，整幅恢复；再切「还原后画布」，其 PREVIOUS 会恢复该帧播放前的画布与未知区——<span class="warn-text">整幅斜纹再次出现</span>。</div></div>`);
    }
  }

  if (illegalFrames.length) {
    const f = illegalFrames[0];
    steps.push(`<div class="step"><span class="num">${crcFrames.length ? 3 : 2}</span><div><b class="warn-text">处置码非法</b>：帧 <b>#${f.index}</b> 的 fcTL CRC、帧区域、像素流都正常，仅 dispose=${f.control.dispose} 不合法。该帧<b>播放图与「本帧原始像素 PNG」仍可看</b>。</div></div>`);
    steps.push(`<div class="step"><span class="num">${crcFrames.length ? 4 : 3}</span><div>在 <b>#${f.index}</b> 切到「还原后画布」：帧区域内只有在<b>保留 / 清空 / 还原</b>三种合法处置下 RGBA 完全一致的像素照常显示（本例为透明交集窗），其余标未知；区域外沿用原画布。</div></div>`);
    const clearFrame = r.frames.find((g) => g.control && g.control.dispose === 1 && g.index > f.index);
    const prevFrame = r.frames.find((g) => g.control && g.control.dispose === 2 && g.index > f.index);
    if (clearFrame || prevFrame) {
      steps.push(`<div class="step"><span class="num">${crcFrames.length ? 5 : 4}</span><div>后续好帧按原规则处理：${clearFrame ? `<b>#${clearFrame.index}</b> BACKGROUND 清空槽位；` : ""}${prevFrame ? `<b>#${prevFrame.index}</b> PREVIOUS 还原播放前画布。可反复跳看任意原帧核对。` : ""}</div></div>`);
    }
  }

  if (pixelBad.length) {
    const ids = pixelBad.map((f) => `#${f.index}`).join("、");
    steps.push(`<div class="step"><span class="num">${2 + (crcFrames.length ? 1 : 0) + (illegalFrames.length ? 2 : 0)}</span><div>像素流损坏帧：<b class="warn-text">${ids}</b> 的 fcTL/分块 CRC 可能正常但 zlib/扫描线失败，仅其帧区域标未知；后续 SOURCE 好帧可补齐，PREVIOUS 还原可能让未知区复现。</div></div>`);
  }

  if (!crcFrames.length && !illegalFrames.length && !pixelBad.length) {
    steps.push(`<div class="step"><span class="num">2</span><div>所有帧的 fcTL 与像素块校验通过。可切换<b>“还原后画布”</b>核对 BACKGROUND 清空与 PREVIOUS 还原行为；正常样片的槽位会被清空/还原。</div></div>`);
  }
  els.narrativeHint.innerHTML = steps.join("");
}

/* ---------------- 选帧与图像 ---------------- */

function selectFrame(i) {
  const r = state.report;
  if (!r) return;
  const n = r.frames.length;
  state.index = Math.max(0, Math.min(n - 1, Number(i) || 0));
  const f = r.frames[state.index];

  els.frameJump.value = String(state.index);
  els.currentFrameLabel.textContent = "#" + state.index;
  els.prevFrame.disabled = state.index === 0;
  els.nextFrame.disabled = state.index === n - 1;

  document.querySelectorAll(".frame-item").forEach((el) => {
    el.classList.toggle("active", Number(el.dataset.index) === state.index);
    if (Number(el.dataset.index) === state.index && typeof el.scrollIntoView === "function") {
      el.scrollIntoView({ block: "nearest" });
    }
  });

  // 模式按钮态
  els.modeDisplay.classList.toggle("active", state.mode === "display");
  els.modePost.classList.toggle("active", state.mode === "post");

  renderFrameCaption(f);
  renderDiagnose(f);
  renderUnknownList(f);
  renderOverlay(f);
  loadFrameImage();

  // 原始像素链接
  els.rawFrameLink.href = `/api/analysis/${state.aid}/frames/${state.index}/raw`;
  if (f.status !== "ok") {
    els.rawFrameLink.classList.add("disabled-link");
    els.rawFrameLink.title = `帧 #${state.index} 像素块校验失败，无原始像素`;
  } else {
    els.rawFrameLink.classList.remove("disabled-link");
    els.rawFrameLink.title = "在新标签页打开该帧自身区域的 PNG";
  }
}

function loadFrameImage() {
  if (!state.aid) return;
  const seq = ++state.imgSeq;
  els.stageSpinner.hidden = false;
  state.loadingImage = true;
  const url = `/api/analysis/${state.aid}/frames/${state.index}/image?mode=${state.mode}`;
  const img = new Image();
  img.onload = () => {
    // 快速连续跳帧时，只采纳最后一次请求的结果。
    if (seq !== state.imgSeq) return;
    els.previewImg.src = url;
    els.stageSpinner.hidden = true;
    state.loadingImage = false;
  };
  img.onerror = () => {
    if (seq !== state.imgSeq) return;
    els.stageSpinner.hidden = true;
    state.loadingImage = false;
    showError("image_load_failed", `帧 #${state.index} 的预览图加载失败，请重新上传样片。`);
  };
  img.src = url;
}

function renderFrameCaption(f) {
  const c = f.control;
  const ci = f.control_issue;
  const tags = [];
  if (f.status === "ok") {
    tags.push(`<span class="cap-tag ok">像素块校验通过</span>`);
  } else if (ci && ci.code === "fctl_crc") {
    tags.push(`<span class="cap-tag bad">fcTL 控制块 CRC 不符</span>`);
  } else {
    tags.push(`<span class="cap-tag bad">像素块校验失败 · ${escapeHtml(stageLabel(f.error && f.error.stage))}</span>`);
  }
  if (c) {
    tags.push(`<span class="cap-item">帧区域 <span class="mono">${c.width}×${c.height} @ (${c.x}, ${c.y})</span></span>`);
    tags.push(`<span class="cap-item">延迟 <span class="mono">${c.delay_ms ?? "?"} ms</span></span>`);
    if (c.dispose_valid === false) {
      tags.push(`<span class="cap-tag bad" title="APNG 仅允许 dispose=0/1/2；该值非法，还原后按三处置交集判定">非法处置码 ${c.dispose}</span>`);
    } else {
      tags.push(`<span class="cap-tag info">${escapeHtml(c.dispose_label)}</span>`);
    }
    tags.push(`<span class="cap-tag info">${escapeHtml(c.blend_label)}</span>`);
    if (!c.crc_ok) {
      tags.push(`<span class="cap-tag bad" title="存储 CRC 0x${(c.crc_stored ?? 0).toString(16).padStart(8, "0").toUpperCase()} / 实算 0x${(c.crc_calc ?? 0).toString(16).padStart(8, "0").toUpperCase()}">fcTL CRC 异常</span>`);
    }
  }
  if (ci && ci.code === "illegal_dispose") {
    tags.push(`<span class="cap-tag warn">还原后=三处置交集</span>`);
  }
  if (state.mode === "post") {
    tags.push(`<span class="cap-tag warn">当前为应用 dispose 后的还原画布</span>`);
  }
  els.frameCaption.innerHTML = tags.join("");
}

function hex8(n) {
  return "0x" + Number(n || 0).toString(16).padStart(8, "0").toUpperCase();
}

function renderDiagnose(f) {
  const ci = f.control_issue;

  // 控制块 CRC 不符：整幅未知，最高优先级的控制块问题。
  if (ci && ci.code === "fctl_crc" && f.control) {
    const c = f.control;
    els.diagnoseBody.innerHTML = `
      <div class="diag-bad">
        <div class="diag-title">⚠ 帧 #${f.index} 的 fcTL 帧控制块 CRC 不符 <code>${escapeHtml(ci.code)}</code></div>
        <p>${escapeHtml(ci.message || "")}</p>
        <div class="diag-region">fcTL 长度：${ci.chunk_length ?? 26} 字节（正常） · 存储 CRC：${hex8(c.crc_stored)} · 实算 CRC：${hex8(c.crc_calc)}</div>
        <div class="diag-region">处置后果：控制块中的区域/处置码不可信 → <b>播放态与还原后都把整幅画布（${state.report.canvas.width}×${state.report.canvas.height}）标为未知</b>。</div>
        <div class="diag-hint">本帧不产出可信像素，原始帧 PNG 返回 409。后续好帧按 SOURCE 覆盖/清空规则继续；若后续帧 dispose=PREVIOUS，会恢复其播放前的画布与未知区（本例即整幅未知复现）。</div>
      </div>`;
    return;
  }

  // 只有处置码非法：像素与播放态可信，post 视图走三处置交集。
  if (ci && ci.code === "illegal_dispose") {
    els.diagnoseBody.innerHTML = `
      <div class="diag-warn">
        <div class="diag-title">⚠ 帧 #${f.index} 的 fcTL 处置码非法 <code>${escapeHtml(ci.code)}</code><span class="code-value">dispose = ${ci.value ?? (f.control && f.control.dispose)}</span></div>
        <p>${escapeHtml(ci.message || "")}</p>
        <div class="diag-rule">还原后画布按三种<b>合法</b>处置逐像素求交集：
          <span class="rule-chip">0 NONE 保留 → 本帧渲染像素</span>
          <span class="rule-chip">1 BACKGROUND 清空 → (0,0,0,0)</span>
          <span class="rule-chip">2 PREVIOUS 还原 → 渲染前画布</span>
          三者 RGBA 完全一致的像素照常显示，其余标为未知斜纹；帧区域外沿用原画布。
        </div>
        <div class="diag-hint">✓ 该帧 fcTL CRC、帧区域与像素流均正常：切到「播放态整幅」可正常看合成图，右上「本帧原始像素 PNG」也可直接打开。</div>
      </div>`;
    return;
  }

  if (f.status === "ok") {
    els.diagnoseBody.innerHTML = `
      <div class="diag-ok">
        <span style="font-size:18px">✓</span>
        <div>
          <b>帧 #${f.index} 校验通过。</b><br/>
          <span class="muted">${f.data_chunks.length} 个像素数据块 CRC 正常，fcTL 控制块 CRC 与处置码合法，zlib 解压与 ${f.region.width}×${f.region.height} RGBA 扫描线反滤波均通过。</span>
        </div>
      </div>`;
    return;
  }

  const r = f.region;
  els.diagnoseBody.innerHTML = `
    <div class="diag-bad">
      <div class="diag-title">⚠ 帧 #${f.index} 像素块校验失败 <code>${escapeHtml(f.error.stage || "unknown")}</code></div>
      <p>${escapeHtml(f.error.message || "")}</p>
      <div class="diag-region">覆盖区域（fcTL）：x=${r.x}, y=${r.y}, w=${r.width}, h=${r.height} → 已标记为未知</div>
      <div class="diag-hint">该帧不产生可信像素；合成时仅把此矩形标为未知，其余帧继续检查。后续帧若以 SOURCE 覆盖该区域即可补齐；PREVIOUS 还原可能使未知区域重新出现。</div>
    </div>`;
}

function currentRects(f) {
  return state.mode === "post" ? f.unknown_post : f.unknown_display;
}

function renderUnknownList(f) {
  const rects = currentRects(f);
  const exactPx = state.mode === "post" ? f.unknown_pixels_post : f.unknown_pixels_display;
  if (!rects.length) {
    els.unknownList.innerHTML = `<div class="rect-empty">✓ 当前视图整幅预览完整，无未知区域。</div>`;
    return;
  }
  const summary = `<div class="rect-summary">共 <b>${exactPx ?? rects.reduce((n, u) => n + u.width * u.height, 0)}</b> 个未知像素 · ${rects.length} 个连通外接矩形（虚线框）</div>`;
  els.unknownList.innerHTML = summary + rects
    .map((u) => `
      <div class="rect-item">
        <span style="display:inline-flex;align-items:center;gap:8px">
          <span class="swatch"></span>
          <span>${u.width}×${u.height} @ (${u.x},${u.y})</span>
        </span>
        <span class="muted">${u.width * u.height} px（框面积）</span>
      </div>`)
    .join("");
}

function renderOverlay(f) {
  const r = state.report;
  const W = r.canvas.width;
  const H = r.canvas.height;
  els.overlaySvg.setAttribute("viewBox", `0 0 ${W} ${H}`);
  let html = "";
  if (els.toggleFrame.checked && f.control) {
    const g = f.region;
    html += `<rect class="frame-rect" x="${g.x}" y="${g.y}" width="${g.width}" height="${g.height}"/>`;
  }
  if (els.toggleMask.checked) {
    for (const u of currentRects(f)) {
      html += `<rect class="unknown-rect" x="${u.x}" y="${u.y}" width="${u.width}" height="${u.height}"/>`;
    }
  }
  els.overlayRects.innerHTML = html;
}

/* ---------------- 控件事件 ---------------- */

function setMode(mode) {
  if (state.mode === mode) return;
  state.mode = mode;
  if (state.report) selectFrame(state.index);
}
els.modeDisplay.addEventListener("click", () => setMode("display"));
els.modePost.addEventListener("click", () => setMode("post"));
els.toggleMask.addEventListener("change", () => state.report && renderOverlay(state.report.frames[state.index]));
els.toggleFrame.addEventListener("change", () => state.report && renderOverlay(state.report.frames[state.index]));

els.prevFrame.addEventListener("click", () => selectFrame(state.index - 1));
els.nextFrame.addEventListener("click", () => selectFrame(state.index + 1));
els.jumpBtn.addEventListener("click", () => selectFrame(Number(els.frameJump.value)));
els.frameJump.addEventListener("keydown", (e) => {
  if (e.key === "Enter") { e.preventDefault(); selectFrame(Number(els.frameJump.value)); }
});

window.addEventListener("keydown", (e) => {
  if (!state.report || els.workspace.hidden) return;
  const tag = (e.target && e.target.tagName) || "";
  if (tag === "INPUT" || tag === "TEXTAREA" || tag === "SELECT") return;
  if (e.key === "ArrowLeft") { e.preventDefault(); selectFrame(state.index - 1); }
  else if (e.key === "ArrowRight") { e.preventDefault(); selectFrame(state.index + 1); }
  else if (e.key === "Home") { e.preventDefault(); selectFrame(0); }
  else if (e.key === "End") { e.preventDefault(); selectFrame(state.report.frames.length - 1); }
});

/* 原始帧下载：坏帧时拦截并提示 */
els.rawFrameLink.addEventListener("click", async (e) => {
  const f = state.report && state.report.frames[state.index];
  if (!f || f.status === "ok") return; // 正常走浏览器默认导航（含仅处置码非法的帧）
  e.preventDefault();
  const reason = (f.control_issue && f.control_issue.message) || (f.error && f.error.message) || "";
  const code = (f.control_issue && f.control_issue.code) || (f.error && f.error.stage) || "frame_unavailable";
  showError(
    "frame_pixel_unavailable",
    `帧 #${state.index} 无法提供原始像素（${code}）：${reason}`
  );
});

/* ---------------- 启动 ---------------- */
checkHealth();
loadSamples();
