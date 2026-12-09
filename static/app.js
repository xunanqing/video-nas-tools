/* Video NAS Tools 前端逻辑 */
"use strict";

const $ = (id) => document.getElementById(id);
const state = {
  root: "",
  nativeFolderPicker: true,
  preferences: null,
  currentDir: "",
  parentDir: null,
  directoryFiles: [],
  files: [],           // {name, path, size, mtime}
  hiddenVideoExtensions: new Set((localStorage.getItem("hiddenVideoExtensions") || "").split(",").filter(Boolean)),
  dirs: [],
  selectedFile: null,  // 当前播放的文件对象
  checked: new Set(),  // 勾选的文件 path
  rotateDegree: 90,
  view: "list",        // list | grid
  sort: "name-asc",
  thumbVersion: 0,     // 任务完成后递增，用于缩略图破缓存
  showPreview: true,   // 由左侧工具栏按钮统一控制视频预览显隐
  concatOrder: [],     // 拼接顺序（勾选文件的 path 列表，可手动调整）
  previewBoxes: [],    // 当前预览视频的 AI 检测框（来自 detection.ai_boxes）
  previewBoxFrame: -1, // 当前显示的采样帧索引，避免 timeupdate 频繁重绘
};
const boxSel = { started: false, active: false, x0: 0, y0: 0, adding: false, base: new Set(), suppressClick: false };
let selBoxEl = null;  // 框选矩形（renderFiles 重建 DOM 后需重新挂载）

/* ---------- 工具 ---------- */

function fmtSize(bytes) {
  if (bytes >= 1 << 30) return (bytes / (1 << 30)).toFixed(2) + " GB";
  if (bytes >= 1 << 20) return (bytes / (1 << 20)).toFixed(1) + " MB";
  if (bytes >= 1 << 10) return (bytes / (1 << 10)).toFixed(0) + " KB";
  return bytes + " B";
}

function fmtTime(sec) {
  sec = Math.max(0, Math.round(sec));
  const h = Math.floor(sec / 3600), m = Math.floor((sec % 3600) / 60), s = sec % 60;
  const pad = (n) => String(n).padStart(2, "0");
  return h > 0 ? `${h}:${pad(m)}:${pad(s)}` : `${pad(m)}:${pad(s)}`;
}

function parseTime(str) {
  if (!str || !str.trim()) return null;
  const parts = str.trim().split(":").map(Number);
  if (parts.some(isNaN)) return null;
  if (parts.length === 1) return parts[0];
  return parts.reverse().reduce((acc, v, i) => acc + v * 60 ** i, 0);
}

function toast(msg, isErr = false) {
  const el = $("toast");
  el.textContent = msg;
  el.className = "toast show" + (isErr ? " err" : "");
  clearTimeout(toast._t);
  toast._t = setTimeout(() => (el.className = "toast"), 2600);
}

async function api(path, options = {}) {
  const res = await fetch(path, options);
  if (!res.ok) {
    let msg = `HTTP ${res.status}`;
    try { msg = (await res.json()).detail || msg; } catch { /* ignore */ }
    throw new Error(msg);
  }
  return res.json();
}

const getMode = (name) =>
  document.querySelector(`input[name=${name}]:checked`).value === "lossless";

function esc(s) {
  return s.replace(/[&<>"']/g, (c) =>
    ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));
}

/* ---------- 设置与目录选择 ---------- */

async function loadSettings() {
  try {
    const { root, native_folder_picker, video_extensions, preferences } = await api("/api/settings");
    state.root = root;
    state.nativeFolderPicker = native_folder_picker;
    state.preferences = preferences;
    document.querySelectorAll("[data-config-picker]").forEach((button) => {
      button.hidden = !native_folder_picker;
    });
    // 把偏好写进各 UI 控件属于辅助步骤：即使某个可选控件缺失或版本字段变化，
    // 也不应让核心配置（根目录 / 扩展名）被误判为「读取设置失败」。
    try {
      applyDedupDefaults();
      applySmartDefaults();
    } catch (err) {
      console.warn("应用界面默认值失败:", err);
    }
    $("rootInput").value = root;
    if (Array.isArray(video_extensions)) {
      $("fileExtensionOptions").innerHTML = video_extensions.map((extension) =>
        `<label><input type="checkbox" value="${esc(extension)}"> ${esc(extension)}</label>`
      ).join("");
      $("fileConfigBtn").disabled = !preferences;
    }
    if (!native_folder_picker) {
      $("rootInput").placeholder = "服务端视频目录，如 /media/videos";
      $("pickBtn").textContent = "输入路径";
      $("pickBtn").title = "输入 NAS 或容器内已挂载的视频目录";
    }
  } catch (e) { toast("读取设置失败: " + e.message, true); }
}

async function saveRoot() {
  if (recognitionRunning || tagMutationBusy) return toast("请等待当前识别或标签操作完成", true);
  try {
    const { root } = await api("/api/settings", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ root: $("rootInput").value.trim() }),
    });
    state.root = root;
    $("rootInput").value = root;
    state.currentDir = "";
    state.checked.clear();
    state.selectedFile = null;
    if (dedupActive) closeDedup();
    else stopPlayer();
    await browse("");
    ensureScanResultsRoot();
    if (smartTagActive) selectRecognitionPage(1);
    updateWorkspace();
    toast("根目录已保存: " + root);
  } catch (e) { toast(e.message, true); }
}

async function pickFolder(initial) {
  const { path } = await api("/api/pick-folder", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ initial: initial.trim() }),
  });
  return path;
}

async function pickRoot() {
  if (!state.nativeFolderPicker) {
    $("rootInput").select();
    $("rootInput").focus();
    toast("请填写服务端可访问的视频目录，然后保存");
    return;
  }
  const btn = $("pickBtn");
  btn.disabled = true;
  btn.textContent = "⏳ 选择中...";
  try {
    const path = await pickFolder($("rootInput").value);
    if (!path) { toast("已取消选择"); return; }
    $("rootInput").value = path;
    toast("路径已选择，点击「保存」后生效");
  } catch (e) {
    toast("打开目录选择失败: " + e.message, true);
  } finally {
    btn.disabled = false;
    btn.textContent = "📂 浏览";
  }
}

async function openCurrentDir() {
  try {
    const r = await api("/api/open-folder", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ path: state.currentDir }),
    });
    toast("已打开目录: " + r.path);
  } catch (e) { toast("打开目录失败: " + e.message, true); }
}

/* ---------- 侧栏面板互斥（查重 / 智能标签 / 标签库） ---------- */

let smartTagActive = false;
let tagLibActive = false;
let vocabLabels = [];
let vocabEditingId = null;

// 关闭除 keep 之外的所有侧栏面板，并恢复文件列表区。
function closeSidePanels(keep = null) {
  if (keep !== "dedup" && dedupActive) closeDedup(false);
  if (keep !== "smart" && smartTagActive) closeSmartTag(false);
  if (keep !== "taglib" && tagLibActive) closeTagLib(false);
}

// 在标签库里预览关联视频：暂存当前选中项，关闭面板后恢复。
let tagPreview = null;
let tagShowPreview = true;
let tagLibraryPreviewTime = 0;

function previewTaggedVideo(file) {
  if (!tagPreview) tagLibraryPreviewTime = $("player").currentTime;
  tagPreview = file;
  tagShowPreview = true;
  updatePreviewToggleBtn();
  updateWorkspace();
  showVideoPreview(file);
  if (smartTagActive) {
    const focused = document.activeElement?.dataset.scanOpen === file.path;
    renderScanResults();
    if (focused) {
      $("scanResults").querySelector(`[data-scan-open="${CSS.escape(file.path)}"]`)?.focus();
    }
  }
}

function restoreTagLibraryPreview() {
  if (!tagPreview) return;
  tagPreview = null;
  if (state.selectedFile) showVideoPreview(state.selectedFile, false, tagLibraryPreviewTime);
  else stopPlayer();
}

async function openSmartTag() {
  if (smartTagActive) { closeSmartTag(); return; }
  closeSidePanels("smart");
  smartTagActive = true;
  tagShowPreview = state.showPreview;
  $("smartTagPanel").hidden = false;
  $("libraryControls").hidden = true;
  $("fileList").hidden = true;
  $("smartTagBtn").setAttribute("aria-expanded", "true");
  updatePreviewToggleBtn();
  updateWorkspace();
  // 打开面板只选择范围，不提交识别任务。
  await loadVisionStatus();
  await loadVocabulary();
  if (!smartTagActive) return;
  if (recognitionRunning) {
    renderScanResults();
    return;
  }
  selectRecognitionPage(scanMeta.page);
}

function closeSmartTag(refocus = true) {
  smartTagActive = false;
  restoreTagLibraryPreview();
  $("smartTagPanel").hidden = true;
  $("libraryControls").hidden = false;
  $("fileList").hidden = false;
  $("smartTagBtn").setAttribute("aria-expanded", "false");
  updatePreviewToggleBtn();
  updateWorkspace();
  if (refocus) $("smartTagBtn").focus();
}

function openTagLib() {
  if (tagLibActive) { closeTagLib(); return; }
  closeSidePanels("taglib");
  tagLibActive = true;
  tagShowPreview = state.showPreview;
  $("tagLibPanel").hidden = false;
  $("libraryControls").hidden = true;
  $("fileList").hidden = true;
  $("tagLibBtn").setAttribute("aria-expanded", "true");
  updatePreviewToggleBtn();
  updateWorkspace();
  loadVocabulary();
}

function closeTagLib(refocus = true) {
  tagLibActive = false;
  restoreTagLibraryPreview();
  $("tagLibPanel").hidden = true;
  $("libraryControls").hidden = false;
  $("fileList").hidden = false;
  $("tagLibBtn").setAttribute("aria-expanded", "false");
  updatePreviewToggleBtn();
  updateWorkspace();
  if (refocus) $("tagLibBtn").focus();
}

async function loadVocabulary() {
  const request = ++vocabularyRequest;
  try {
    const data = await api("/api/vocabulary");
    if (request !== vocabularyRequest) return;
    vocabLabels = data.labels || [];
    renderVocabulary();
  } catch (e) {
    if (request !== vocabularyRequest) return;
    $("vocabList").textContent = "加载标签库失败：" + e.message;
  }
}

let vocabLinkedOpen = null;
let vocabLinkedFiles = null;
let vocabLinkedError = "";
let vocabLinkedRequest = 0;
let vocabularyRequest = 0;

function renderVocabulary() {
  const search = $("vocabSearch").value.trim().toLowerCase();
  const category = $("vocabCategory").value;
  const status = $("vocabStatusFilter").value;
  const labels = vocabLabels.filter((label) =>
    (!category || category === label.category) &&
    (!status || label.enabled === (status === "enabled")) &&
    (!search || [label.name, label.id, ...(label.prompts || [])].some((term) => term.toLowerCase().includes(search))));
  $("tagVocabCount").textContent = `显示 ${labels.length} / ${vocabLabels.length} 个标签`;
  const catText = {property: "属性", object: "物体", person: "人物", scene: "场景", action: "动作"};
  const ruleText = {filename: "文件名", dirname: "目录", resolution: "分辨率", fps: "帧率",
    codec: "编码", duration: "时长", audio: "音轨", rotation: "旋转", detection: "检测",
    vision: "视觉", object: "物体", face: "人脸", action: "动作", semantic: "统一扫描", dinov2: "统一扫描"};
  $("vocabList").innerHTML = labels.length ? labels.map((l) => {
    const count = l.linked_count || 0;
    const isOpen = vocabLinkedOpen === l.id;
    const scoreRule = l.category === "property" && ["vision", "object", "face", "action"].includes(l.rule);
    const posN = (l.positive_samples || []).length;
    const negN = (l.negative_samples || []).length;
    const calibrateBtn = scoreRule
      ? `<button class="vocab-calibrate-btn" data-vocab-calibrate="${esc(l.id)}" title="按反馈样本自动校准阈值">校准</button>` : "";
    const linked = isOpen ? `<div class="vocab-linked-files">${vocabLinkedFiles?.length
      ? vocabLinkedFiles.map((f) => `<button type="button" class="vocab-linked-file" data-vocab-preview="${esc(f)}"><span>${esc(f)}</span><span>预览</span></button>`).join("")
      : `<p role="status">${esc(vocabLinkedError || (vocabLinkedFiles === null ? "正在读取关联视频…" : "暂无关联视频"))}</p>`}</div>` : "";
    return `<div class="vocab-item ${l.enabled ? "" : "disabled"}">
      <span class="vocab-cat ${esc(l.category)}">${catText[l.category] || l.category}</span>
      <div class="vocab-item-main">
        <span class="vocab-item-name">${esc(l.name)}</span>
        <span class="vocab-item-meta">${l.category === "property" ? `${ruleText[l.rule] || l.rule} · 阈值 ${l.threshold}` : "统一扫描"} · 采纳 ${l.accepted || 0} / 纠正 ${l.rejected || 0}${scoreRule ? ` · 样本 +${posN}/-${negN}` : ""}</span>
      </div>
      ${calibrateBtn}
      <button class="vocab-linked-btn ${isOpen ? "open" : ""}" type="button" data-vocab-linked="${esc(l.id)}" aria-expanded="${isOpen}" title="查看关联视频">关联 ${count}</button>
      <label class="vocab-toggle"><input type="checkbox" data-vocab-enable="${esc(l.id)}" ${l.enabled ? "checked" : ""}>启用</label>
      <span class="vocab-item-actions">
        <button data-vocab-edit="${esc(l.id)}" type="button" aria-label="编辑 ${esc(l.name)}">编辑</button>
        <button class="danger" data-vocab-del="${esc(l.id)}" type="button" aria-label="删除 ${esc(l.name)}">删除</button>
      </span>
      ${linked}
    </div>`;
  }).join("") : '<div class="tag-empty">没有符合条件的标签</div>';
  $("vocabList").querySelectorAll("[data-vocab-enable]").forEach((el) =>
    el.addEventListener("change", () => updateVocab(el.dataset.vocabEnable, {enabled: el.checked})));
  $("vocabList").querySelectorAll("[data-vocab-edit]").forEach((el) =>
    el.addEventListener("click", () => openVocabDialog(el.dataset.vocabEdit)));
  $("vocabList").querySelectorAll("[data-vocab-del]").forEach((el) =>
    el.addEventListener("click", async () => {
      if (!confirm("删除该标签？已写入视频的标签不会受影响。")) return;
      try {
        await api("/api/vocabulary/" + encodeURIComponent(el.dataset.vocabDel), {method: "DELETE"});
        await loadVocabulary();
        rescanCurrentPage();
      } catch (e) { toast("删除失败: " + e.message, true); }
    }));
  $("vocabList").querySelectorAll("[data-vocab-calibrate]").forEach((el) =>
    el.addEventListener("click", async () => {
      try {
        const r = await api("/api/vocabulary/" + encodeURIComponent(el.dataset.vocabCalibrate)
          + "/calibrate", {method: "POST"});
        toast(r.applied
          ? `已校准：${r.current} → ${r.suggested}（${r.reason}）`
          : `未校准：${r.reason}`);
        await loadVocabulary();
      } catch (e) { toast("校准失败: " + e.message, true); }
    }));
  $("vocabList").querySelectorAll("[data-vocab-linked]").forEach((el) =>
    el.addEventListener("click", async () => {
      const id = el.dataset.vocabLinked;
      const request = ++vocabLinkedRequest;
      vocabLinkedFiles = null;
      vocabLinkedError = "";
      if (vocabLinkedOpen === id) {
        vocabLinkedOpen = null;
      } else {
        vocabLinkedOpen = id;
        renderVocabulary();
        const label = vocabLabels.find((l) => l.id === id);
        try {
          const files = await loadLinkedFiles(label ? label.name : id, id);
          if (request !== vocabLinkedRequest) return;
          vocabLinkedFiles = files;
        } catch (e) {
          if (request !== vocabLinkedRequest) return;
          vocabLinkedError = "读取关联视频失败：" + e.message;
        }
      }
      renderVocabulary();
    }));
  $("vocabList").querySelectorAll("[data-vocab-preview]").forEach((el) =>
    el.addEventListener("click", () => {
      const path = el.dataset.vocabPreview;
      previewTaggedVideo({path, name: path.split("/").pop(), size: 0});
    }));
}

async function updateVocab(id, changes) {
  try {
    await api("/api/vocabulary/" + encodeURIComponent(id), {
      method: "PUT", headers: {"Content-Type": "application/json"},
      body: JSON.stringify({changes}),
    });
    await loadVocabulary();
    rescanCurrentPage();
  } catch (e) { toast("更新失败: " + e.message, true); }
}


function syncVocabFields() {
  const property = $("vocabCat").value === "property";
  $("vocabRule").closest("label").hidden = !property;
  $("vocabThreshold").closest("label").hidden = !property;
  $("vocabPrompts").closest("label").hidden = false;
}

function openVocabDialog(id = null) {
  vocabEditingId = id;
  $("vocabError").textContent = "";
  const label = id ? vocabLabels.find((l) => l.id === id) : null;
  $("vocabDialogTitle").textContent = label ? "编辑标签" : "新建标签";
  $("vocabId").value = label ? label.id : "label_" + crypto.randomUUID();
  $("vocabId").disabled = !!label;
  $("vocabName").value = label ? label.name : "";
  $("vocabCat").value = label ? label.category : "scene";
  $("vocabRule").value = label?.category === "property" ? label.rule : "semantic";
  $("vocabPrompts").value = label ? (label.prompts || []).join("\n") : "";
  $("vocabThreshold").value = label ? (["semantic", "vision"].includes(label.rule) || label.category === "property" ? label.threshold : 0.25) : 0.25;
  $("vocabEnabled").checked = label ? label.enabled : true;
  syncVocabFields();
  $("vocabDialog").showModal();
}

async function saveVocabDialog() {
  $("vocabError").textContent = "";
  const prompts = $("vocabPrompts").value.split("\n").map((s) => s.trim()).filter(Boolean);
  const payload = {
    id: $("vocabId").value.trim(), name: $("vocabName").value.trim(),
    category: $("vocabCat").value, rule: $("vocabCat").value === "property" ? $("vocabRule").value : "semantic",
    prompts, threshold: Number($("vocabThreshold").value),
    enabled: $("vocabEnabled").checked,
  };
  try {
    if (vocabEditingId) {
      await api("/api/vocabulary/" + encodeURIComponent(vocabEditingId), {
        method: "PUT", headers: {"Content-Type": "application/json"},
        body: JSON.stringify({changes: {
          name: payload.name, category: payload.category, rule: payload.rule,
          prompts: payload.prompts, threshold: payload.threshold, enabled: payload.enabled,
        }}),
      });
    } else {
      await api("/api/vocabulary", {
        method: "POST", headers: {"Content-Type": "application/json"},
        body: JSON.stringify(payload),
      });
    }
    $("vocabDialog").close();
    await loadVocabulary();
    rescanCurrentPage();
  } catch (e) { $("vocabError").textContent = e.message; }
}

// 「当前视频建议」已整合进扫描结果：建议数据全部来自同一套扫描逻辑
// （/api/tags/scan 与 /api/metadata 共用）。选中文件只刷新高亮；
// 本体库规则变动则重扫当前页，保证建议随规则实时更新。
function renderSmartTagSuggest() {
  if (scanItems.length) renderScanResults();
}
function rescanCurrentPage() {
  // 规则变更后等待用户点击智能识别。
  if (smartTagActive && !recognitionRunning) selectRecognitionPage(scanMeta.page);
}

let tagMutationBusy = false;

async function writeSuggestion(s, path) {
  const root = state.root;
  if (s.meta?.rule === "filename" && !s.label_id) s.label_id = (await saveFilenameLabel(s)).id;
  if (state.root !== root) throw new Error("根目录已改变，请重新选择结果");
  const response = await api("/api/tags", {
    method: "POST", headers: {"Content-Type": "application/json"},
    body: JSON.stringify({path, name: s.name, source: s.source,
      confidence: s.confidence, meta: s.meta, label_id: s.label_id}),
  });
  const item = scanItems.find(x => x.path === path);
  if (item) item.tags = response.tags || [];
  persistScanResults();
}

async function acceptSuggestion(s, filePath = null) {
  const path = filePath || state.selectedFile?.path;
  if (!path || tagMutationBusy || recognitionRunning) return;
  tagMutationBusy = true;
  renderScanResults();
  try {
    await writeSuggestion(s, path);
    toast("已添加标签：" + s.name);
    await loadVocabulary();
    if (state.selectedFile?.path === path && currentOp() === "meta") await loadMetadata();
  } catch (e) { toast("添加失败: " + e.message, true); }
  finally { tagMutationBusy = false; renderScanResults(); }
}

function pendingScanSuggestions() {
  return scanItems.flatMap(item => {
    const accepted = new Set((item.tags || []).map(t => t.name));
    return item.suggestions.filter(s => !accepted.has(s.name)).map(s => ({path: item.path, suggestion: s}));
  });
}

async function acceptAllScanSuggestions() {
  if (recognitionRunning || tagMutationBusy) return;
  const pending = pendingScanSuggestions();
  if (!pending.length) return;
  tagMutationBusy = true;
  renderScanResults();
  let added = 0, failed = 0, firstError = "";
  try {
    for (const {path, suggestion} of pending) {
      try { await writeSuggestion(suggestion, path); added++; }
      catch (e) { failed++; firstError ||= e.message; }
      $("scanStatus").textContent = `添加标签 ${added + failed}/${pending.length} · 成功 ${added} · 失败 ${failed}`;
    }
    await loadVocabulary();
    if (state.selectedFile && currentOp() === "meta") await loadMetadata();
    toast(`已添加 ${added} 个标签${failed ? `，${failed} 个失败：${firstError}` : ""}`, failed > 0);
  } finally { tagMutationBusy = false; renderScanResults(); }
}

async function removeScanLabel(path, name) {
  if (recognitionRunning || tagMutationBusy) return;
  const item = scanItems.find(x => x.path === path);
  if (!item) return;
  const tag = (item.tags || []).find(t => t.name === name);
  const suggestion = item.suggestions.find(s => s.name === name);
  const labelId = tag?.meta?.label_id || suggestion?.label_id;
  tagMutationBusy = true;
  renderScanResults();
  try {
    if (tag) {
      const result = await api("/api/tags", {method: "DELETE", headers: {"Content-Type": "application/json"},
        body: JSON.stringify({path, name, label_id: labelId})});
      item.tags = result.tags || [];
    } else if (labelId) {
      await api("/api/vocabulary/" + encodeURIComponent(labelId) + "/feedback?accepted=false", {
        method: "POST", headers: {"Content-Type": "application/json"},
        body: JSON.stringify({path, score: suggestion?.confidence}),
      });
    }
    dismissedSuggestions.add(JSON.stringify([path, name]));
    item.suggestions = item.suggestions.filter(s => s.name !== name);
    persistScanResults();
    if (state.selectedFile?.path === path && currentOp() === "meta") await loadMetadata();
    await loadVocabulary();
    toast(tag ? "已从视频移除标签：" + name : "已排除建议：" + name);
  } catch (e) { toast("删除失败：" + e.message, true); }
  finally { tagMutationBusy = false; renderScanResults(); }
}

// 同名建议共用一次保存，避免快速点击多个文件时重复创建词条。
const savingFilenameLabels = new Map();
function saveFilenameLabel(s) {
  if (savingFilenameLabels.has(s.name)) return savingFilenameLabels.get(s.name);
  const pending = (async () => {
    const {labels} = await api("/api/vocabulary");
    const existing = labels.find(label => label.name === s.name);
    if (existing) return existing;
    const {label} = await api("/api/vocabulary", {
      method: "POST", headers: {"Content-Type": "application/json"},
      body: JSON.stringify({id: "name_" + crypto.randomUUID(), name: s.name,
        category: s.meta?.category || "person", rule: "semantic",
        prompts: [], threshold: 0.25, enabled: true}),
    });
    return label;
  })();
  savingFilenameLabels.set(s.name, pending);
  pending.finally(() => savingFilenameLabels.delete(s.name)).catch(() => {});
  return pending;
}

/* ---------- 智能识别：五项任务分别显示进度 ---------- */

let visionReady = false;
let engineStatus = {};
const AI_TASKS = [["clip", "CLIP 视觉"], ["object", "物体检测"], ["face", "人脸检测"], ["action", "动作识别"]];
let recognitionRunning = false;
let pendingRecognitionPage = null;

const ENGINE_TEXT = {clip: "CLIP", object: "物体", face: "人脸", action: "动作", dinov2: "DINOv2"};

async function loadVisionStatus() {
  try {
    const st = await api("/api/detectors/status");
    const engines = Object.fromEntries(Object.entries(st.engines || {}).filter(([name]) => AI_TASKS.some(([engine]) => engine === name)));
    engineStatus = engines;
    visionReady = Object.values(engines).some(engine => engine.ready);
    const readyNames = Object.entries(engines)
      .filter(([, v]) => v.ready).map(([k]) => ENGINE_TEXT[k] || k);
    const offNames = Object.entries(engines)
      .filter(([, v]) => !v.ready).map(([k]) => ENGINE_TEXT[k] || k);
    const el = $("tagVisionStatus");
    el.textContent = readyNames.length
      ? `识别引擎：${readyNames.join(" / ")} 就绪`
        + (offNames.length ? ` · ${offNames.join(" / ")} 未启用` : "")
      : "识别引擎均未就绪";
    el.classList.toggle("engine-ready", visionReady);
    el.classList.toggle("engine-off", !visionReady);
    el.title = Object.entries(engines)
      .map(([k, v]) => `${ENGINE_TEXT[k] || k}：${v.reason}`).join("\n");
    $("tagEngineSummary").textContent = readyNames.length ? `引擎详情 · ${readyNames.length} 项就绪` : "引擎详情 · 均未就绪";
    $("tagEngineDetails").innerHTML = Object.entries(engines).map(([key, engine]) =>
      `<li>${esc(ENGINE_TEXT[key] || key)} · ${esc(engine.reason || "")}${engine.providers?.length ? `（${esc(engine.providers.join("、"))}）` : ""}</li>`).join("");

  } catch (e) {
    visionReady = false;
    $("tagVisionStatus").textContent = "识别引擎状态读取失败";
  }
}

// 任务进度行：state = idle | running | done | failed | off
function setScanTask(which, state, text) {
  const row = $(which === "meta" ? "scanTaskMeta" : "scanTask" + which);
  const labels = {idle: "待运行", running: "进行中…", done: "完成",
    failed: "失败", off: "未启用"};
  row.className = "scan-task state-" + state;
  row.querySelector(".task-state").textContent = text || labels[state] || state;
}

function syncScanControls() {
  const busy = recognitionRunning || tagMutationBusy;
  $("smartScanBtn").disabled = busy;
  $("smartForceBtn").disabled = busy || !state.preferences?.smart_ai_enabled;
  $("scanPageSelect").disabled = busy;
  $("scanPageSize").disabled = busy;
  $("scanPageSizeMenuBtn").disabled = busy;
  $("scanClearBtn").disabled = busy || !scanItems.length;
  const pending = pendingScanSuggestions().length;
  $("scanAcceptAllBtn").disabled = busy || !pending;
  $("scanAcceptAllBtn").textContent = pending ? `全部添加标签（${pending}）` : "全部添加标签";
}

/**
 * 一键智能识别 = 规则扫描 + 四个独立引擎任务，结果统一回填列表。
 *  任务 1（/api/tags/scan）：probe 元数据 + 检测缓存 + 规则建议，立即渲染；
 *  任务 2（/api/ai/scan）：CLIP / 物体 / 人脸 / 动作多引擎打分写进检测缓存，
 *         完成后自动重扫当前页，把各引擎建议合并进同一列表。
 * 五个任务共用页码 / 每页数量，仅智能识别按钮触发执行。
 */
async function runSmartRecognition(page = scanMeta.page, force = false) {
  if (recognitionRunning || tagMutationBusy || !smartTagActive) return;
  ensureScanResultsRoot();
  recognitionRunning = true;
  syncScanControls();
  await loadVisionStatus();
  $("scanTaskProgress").hidden = false;
  setScanTask("meta", "running", "扫描中…");
  for (const [engine] of AI_TASKS) setScanTask(engine, "idle", "等待中…");
  $("scanStatus").textContent = "智能识别中（任务 1 / 5：元数据 / 检测）…";
  renderScanResults();

  // 任务 1：元数据 / 检测规则扫描
  const meta = await runDirectoryScan(page);
  if (!meta.ok) {
    setScanTask("meta", "failed", "失败");
    for (const [engine] of AI_TASKS) setScanTask(engine, "off", "已跳过");
    $("scanStatus").textContent = "任务 1 扫描失败，视觉识别未执行";
    finishRecognition();
    return;
  }
  setScanTask("meta", "done", `完成 · ${meta.hits} 条建议`);

  // 任务 2：AI 多引擎识别（引擎未就绪或配置中关闭时明确标记，不静默失败）
  if (!visionReady || !state.preferences?.smart_ai_enabled) {
    const reason = visionReady ? "配置中已关闭" : "引擎未启用";
    for (const [engine] of AI_TASKS) setScanTask(engine, "off", reason);
    $("scanStatus").textContent += " · 任务 2～5 " + reason;
    finishRecognition();
    return;
  }
  for (const [engine, name] of AI_TASKS) {
    if (!engineStatus[engine]?.ready) {
      setScanTask(engine, "off", engineStatus[engine]?.reason || "引擎未就绪");
      continue;
    }
    setScanTask(engine, "running", "识别中…");
    $("scanStatus").textContent = "智能识别中：" + name;
    try {
      const r = await api("/api/ai/scan", {
        method: "POST", headers: {"Content-Type": "application/json"},
        body: JSON.stringify({path: state.currentDir || "", page: scanMeta.page,
          page_size: getPageSize(), force, engine}),
      });
      if (r.skipped) {
        setScanTask(engine, "off", engine === "face"
          ? "人脸标签未启用，请在「标签库」启用人脸检测规则" : r.reason);
        continue;
      }
      const finished = await new Promise((resolve, reject) => pollVisionTask(r.taskId, {
        onDone: resolve, onFail: reject,
        onProgress: (t) => setScanTask(engine, "running", "识别中 · " + Math.round((t.progress || 0) * 100) + "%"),
      }));
      const counts = finished?.result?.engines?.[engine === "clip" ? "vision" : engine];
      setScanTask(engine, counts?.failed ? "partial" : "done", counts
        ? `成功 ${counts.scored} · 缓存 ${counts.cached} · 失败 ${counts.failed} · 跳过 ${counts.skipped}` : "完成 · 已回填列表");
      await runDirectoryScan(scanMeta.page);
      const preview = tagPreview || state.selectedFile;
      if (preview) loadPreviewBoxes(preview.path);
    } catch (e) {
      setScanTask(engine, "failed", e.message || String(e));
    }
  }
  finishRecognition();
}

function finishRecognition() {
  recognitionRunning = false;
  renderScanResults();
  const failures = $("scanTaskProgress").querySelectorAll(".state-failed, .state-partial").length;
  $("scanStatus").textContent = `识别已结束 · 保留 ${scanItems.length} 个视频结果 · ${pendingScanSuggestions().length} 个待添加标签`
    + (failures ? ` · ${failures} 项任务失败，请查看上方进度` : "");
  if (pendingRecognitionPage !== null && smartTagActive) {
    const p = pendingRecognitionPage;
    pendingRecognitionPage = null;
    selectRecognitionPage(p);
  }
}

function pollVisionTask(taskId, cb) {
  const poll = async () => {
    try {
      const task = await api(`/api/tasks/${encodeURIComponent(taskId)}`);
      if (task.status === "done") {
        cb.onDone?.(task);
        return;
      }
      if (task.status === "failed") {
        cb.onFail?.(task.error || "识别失败");
        return;
      }
      cb.onProgress?.(task);
      setTimeout(poll, 1500);
    } catch (e) {
      cb.onFail(e.message);
    }
  };
  setTimeout(poll, 1500);
}

/* ---------- 目录批量扫描（分页） ---------- */

// 建议来源小标：任务 1 检测 / 任务 2 各 AI 引擎
const SRC_MARKS = {
  filename: ["名", "文件名标签"],
  vision: ["视", "CLIP 视觉识别"], object: ["物", "物体检测"],
  face: ["面", "人脸检测"], action: ["动", "动作时序识别"],
  detection: ["检", "检测"],
  dinov2: ["似", "DINOv2 素材相似"],
};

let scanItems = [];
let scanMeta = {page: 1, pages: 1, total: 0, page_size: 20};
let scanResultsRoot = null;
let dismissedSuggestions = new Set();

function persistScanResults() {
  if (!scanResultsRoot) return;
  try {
    localStorage.setItem("smartResults:" + scanResultsRoot,
      JSON.stringify({items: scanItems, dismissed: [...dismissedSuggestions]}));
  } catch (e) { console.warn("识别结果缓存失败", e); }
}

function ensureScanResultsRoot() {
  if (scanResultsRoot === state.root) return;
  persistScanResults();
  scanResultsRoot = state.root;
  scanItems = [];
  dismissedSuggestions = new Set();
  try {
    const saved = JSON.parse(localStorage.getItem("smartResults:" + scanResultsRoot) || "{}");
    scanItems = (saved.items || []).filter(item => typeof item.path === "string" && Array.isArray(item.suggestions) && Array.isArray(item.tags));
    dismissedSuggestions = new Set(saved.dismissed || []);
  } catch (e) { console.warn("读取识别结果缓存失败", e); }
}

function mergeScanResults(items) {
  const byPath = new Map(scanItems.map(item => [item.path, item]));
  for (const item of items) {
    item.suggestions = item.suggestions.filter(s => !dismissedSuggestions.has(JSON.stringify([item.path, s.name])));
    byPath.set(item.path, item);
  }
  scanItems = [...byPath.values()];
  persistScanResults();
}

// 每页数量：允许手输，夹取到后端支持的 1~200；空/非法回退 20
function getPageSize() {
  const n = Number($("scanPageSize").value);
  if (!Number.isFinite(n) || n <= 0) return 20;
  return Math.min(200, Math.max(1, Math.trunc(n)));
}

function selectRecognitionPage(page = 1) {
  if (recognitionRunning || tagMutationBusy) return;
  ensureScanResultsRoot();
  scanMeta.total = (state.directoryFiles || []).length;
  scanMeta.page_size = getPageSize();
  scanMeta.pages = Math.max(1, Math.ceil(scanMeta.total / scanMeta.page_size));
  scanMeta.page = Math.min(scanMeta.pages, Math.max(1, page));
  renderPageSelect();
  renderScanResults();
  $("scanTaskProgress").hidden = true;
  $("scanStatus").textContent = "范围已选择，点击「智能识别」执行；下方保留此前结果";
}

// 按当前总页数重建页码下拉，保留（并夹取）当前页
function renderPageSelect() {
  const sel = $("scanPageSelect");
  const pages = Math.max(1, scanMeta.pages || 1);
  const cur = Math.min(Math.max(1, scanMeta.page || 1), pages);
  const opts = [];
  for (let i = 1; i <= pages; i++) opts.push(`<option value="${i}">第 ${i} 页</option>`);
  sel.innerHTML = opts.join("");
  sel.value = String(cur);
}

// 底层拉取：任务 1 调用；任务 2 完成后也用它重扫当前页合并视觉建议。
async function runDirectoryScan(page = 1) {
  ensureScanResultsRoot();
  $("scanDirName").textContent = state.currentDir || "根目录";
  const size = getPageSize();
  try {
    const r = await api("/api/tags/scan?path=" + encodeURIComponent(state.currentDir || "")
      + "&page=" + page + "&page_size=" + size);
    mergeScanResults(r.items || []);
    scanMeta = {page: r.page, pages: r.pages, total: r.total, page_size: r.page_size};
    renderPageSelect();
    const hits = (r.items || []).reduce((n, x) => n + x.suggestions.length, 0);
    $("scanStatus").textContent = `本页 ${(r.items || []).length} 个视频 / 命中 ${hits} 条建议 · `
      + `共 ${r.total} 个视频，第 ${r.page}/${r.pages} 页`;
    $("scanClearBtn").disabled = false;
    renderScanResults();
    return {ok: true, hits, total: r.total};
  } catch (e) {
    $("scanStatus").textContent = "扫描失败：" + e.message;
    renderScanResults();
    return {ok: false, hits: 0, total: 0};
  }
}

function clearScanResults() {
  if (recognitionRunning || tagMutationBusy) return;
  scanItems = [];
  dismissedSuggestions.clear();
  persistScanResults();
  renderPageSelect();
  renderScanResults();
  $("scanStatus").textContent = "尚未识别";
  $("scanClearBtn").disabled = true;
  $("scanTaskProgress").hidden = true;
  setScanTask("meta", "idle");
  for (const [engine] of AI_TASKS) setScanTask(engine, "idle");
  syncScanControls();
}

function renderScanResults() {
  const box = $("scanResults");
  syncScanControls();
  $("scanRetainedCount").textContent = `已保留 ${scanItems.length} 个视频结果 · ${pendingScanSuggestions().length} 个待添加标签；翻页、关闭面板和刷新均保留，点击清空移除结果。`;
  $("scanFilters").hidden = !scanItems.length;
  if (!scanItems.length) {
    box.innerHTML = '<div class="detect-empty">暂无结果，点击「🚀 智能识别」开始</div>';
    return;
  }
  const currentPath = (tagPreview || state.selectedFile)?.path;
  $("scanFilters").hidden = false;
  const query = $("scanSearch").value.trim().toLowerCase();
  const filter = $("scanResultFilter").value;
  const rows = scanItems.filter(item => {
    const saved = new Set((item.tags || []).map(t => t.name));
    const pending = item.suggestions.some(t => !saved.has(t.name));
    return (!query || [item.name, item.path, ...(item.tags || []).map(t => t.name), ...item.suggestions.map(t => t.name)].some(t => t.toLowerCase().includes(query)))
      && (!filter || (filter === "pending" ? pending : saved.size > 0));
  }).sort((a, b) => b.suggestions.length - a.suggestions.length);
  $("scanResultCount").textContent = `显示 ${rows.length} / ${scanItems.length} 个视频`;
  if (!rows.length) { box.innerHTML = '<div class="tag-empty">没有符合条件的视频</div>'; return; }
  box.innerHTML = rows.map((item) => {
    const accepted = new Set((item.tags || []).map((t) => t.name));
    const isCurrent = item.path === currentPath;
    const pills = item.suggestions.some(s => !accepted.has(s.name))
      ? item.suggestions.map((s, i) => {
          const hit = accepted.has(s.name);
          if (hit) return "";
          const rule = s.meta?.rule || "";
          const mark = SRC_MARKS[rule];
          const src = mark
            ? `<span class="pill-src" title="来自${({vision: "任务 2", object: "任务 3", face: "任务 4", action: "任务 5", dinov2: "任务 6"})[rule] || "任务 1"} · ${mark[1]}">${mark[0]}</span>`
            : "";
          return `<span class="scan-tag-actions"><span class="scan-tag-chip"><button type="button" class="smart-tag-pill" ${recognitionRunning || tagMutationBusy ? "disabled" : ""} `
            + `data-scan-path="${esc(item.path)}" data-scan-i="${i}" `
            + `title="${esc(s.meta?.reason || "")}">${hit ? "✓" : "＋"} ${esc(s.name)}`
            + src + ` <span class="tag-score">${Number(s.confidence).toFixed(2)}</span></button>`
            + `<button type="button" class="tag-remove" data-remove-path="${esc(item.path)}" data-remove-name="${esc(s.name)}" title="排除这条建议" aria-label="排除建议 ${esc(s.name)}" ${recognitionRunning || tagMutationBusy ? "disabled" : ""}>×</button></span>`
            + (rule === "dinov2" ? `<button type="button" class="btn ghost sm" data-match-path="${esc(item.path)}" data-match-time="${Number(s.meta.time)}" title="${esc(s.meta.reason)}">查看 ${Number(s.meta.time).toFixed(1)} 秒</button>` : "") + "</span>";
        }).join("")
      : '<span class="detect-empty">无待添加建议</span>';
    const tagNames = accepted.size
      ? `<div class="scan-file-tags"><b>已添加：</b>${[...accepted].map(name => `<span class="scan-tag-actions scan-tag-chip"><span class="saved-scan-tag">✓ ${esc(name)}</span><button type="button" class="tag-remove" data-remove-path="${esc(item.path)}" data-remove-name="${esc(name)}" title="从此视频删除标签" aria-label="删除标签 ${esc(name)}" ${recognitionRunning || tagMutationBusy ? "disabled" : ""}>×</button></span>`).join("")}</div>` : "";
    return `<div class="scan-file ${isCurrent ? "current" : ""}">
      <div class="scan-file-head">
        <span class="scan-file-name" data-scan-open="${esc(item.path)}" title="${esc(item.path)}">${esc(item.name)}</span>
        ${isCurrent ? '<span class="scan-file-current">当前预览</span>' : ""}
        <span class="scan-file-count">待添加 ${item.suggestions.filter(s => !accepted.has(s.name)).length} · 已添加 ${accepted.size}</span>
      </div>
      <div class="scan-file-pills">${pills}</div>
      ${tagNames}
    </div>`;
  }).join("");
  box.querySelectorAll("[data-scan-i]").forEach((el) =>
    el.addEventListener("click", () => {
      if (el.classList.contains("accepted")) return;
      const item = scanItems.find((x) => x.path === el.dataset.scanPath);
      const s = item && item.suggestions[Number(el.dataset.scanI)];
      if (s) acceptSuggestion(s, item.path);
    }));
  box.querySelectorAll("[data-scan-open]").forEach((el) =>
    el.addEventListener("click", () => {
      const item = scanItems.find((x) => x.path === el.dataset.scanOpen);
      if (item) previewScanFile(item.path);
    }));
  box.querySelectorAll("[data-match-path]").forEach(el => el.addEventListener("click", async () => {
    await previewScanFile(el.dataset.matchPath);
    const player = $("player");
    const seek = () => {
      if (player.dataset.previewPath === el.dataset.matchPath) player.currentTime = Number(el.dataset.matchTime);
    };
    if (player.readyState >= 1) seek();
    else player.addEventListener("loadedmetadata", seek, {once: true});
  }));
  box.querySelectorAll("[data-remove-path]").forEach(el => el.addEventListener("click", () =>
    removeScanLabel(el.dataset.removePath, el.dataset.removeName)));
}

async function previewScanFile(path) {
  const item = scanItems.find(item => item.path === path);
  if (item) previewTaggedVideo({path: item.path, name: item.name, size: 0});
}

async function loadLinkedFiles(name, labelId) {
  const r = await api("/api/tags/files?" + new URLSearchParams({name, label_id: labelId}));
  return r.files || [];
}

/* ---------- 视频查重 ---------- */

let dedupPollTimer = null;
let dedupStatusRequest = 0;
let dedupFolder = null;
let dedupReview = null;
let dedupActive = false;
let dedupPreview = null;
let dedupShowPreview = true;
let libraryPreviewTime = 0;
const dedupChecked = new Set();

function updateDedupControls() {
  const exactOnly = $("dedupExactOnly").checked;
  $("dedupThreshold").disabled = exactOnly;
  $("dedupDecodeMode").disabled = exactOnly;
}

function applyDedupDefaults() {
  const preferences = state.preferences;
  if (!preferences) return;
  $("dedupThreshold").value = Number((preferences.dedup_threshold * 100).toFixed(1));
  $("dedupDecodeMode").value = preferences.dedup_decode_mode;
  $("dedupExactOnly").checked = preferences.dedup_exact_only;
  updateDedupControls();
}

// 智能识别任务默认参数：由「配置」对话框下发，启动时与保存后各应用一次
function applySmartDefaults() {
  const p = state.preferences;
  if (!p) return;
  if ($("scanPageSize") && !recognitionRunning) $("scanPageSize").value = p.smart_page_size;
  if ($("previewBoxToggle")) {
    $("previewBoxToggle").checked = !!p.preview_boxes;
    applyPreviewBoxToggle();
  }
}

function openDedup() {
  if (dedupActive) {
    closeDedup();
    return;
  }
  const label = state.currentDir ? `${state.root} / ${state.currentDir}` : state.root;
  if (dedupFolder?.root !== state.root || dedupFolder?.path !== state.currentDir) {
    if ($("dedupScanBtn").disabled) return toast("查重正在处理上一个目录，请稍候");
    dedupFolder = { root: state.root, path: state.currentDir };
    $("dedupFolder").textContent = label;
    $("dedupStatus").textContent = "";
    resetDedupResults();
  }
  libraryPreviewTime = $("player").currentTime;
  $("player").pause();
  setDedupView(true);
  if (dedupPreview) showVideoPreview(dedupPreview);
  else stopPlayer();
  restoreDedup();
  ($("dedupScanBtn").disabled ? $("dedupCloseBtn") : $("dedupScanBtn")).focus();
}

function closeDedup() {
  $("player").pause();
  setDedupView(false);
  if (state.selectedFile) showVideoPreview(state.selectedFile, false, libraryPreviewTime);
  else stopPlayer();
  $("dedupBtn").focus();
}

function setDedupView(active) {
  dedupActive = active;
  if (active) localStorage.setItem("dedupOpenRoot", state.root);
  else localStorage.removeItem("dedupOpenRoot");
  if (active) {
    if (smartTagActive) closeSmartTag(false);
    if (tagLibActive) closeTagLib(false);
  }
  $("dedupPanel").hidden = !active;
  $("libraryControls").hidden = active;
  $("fileList").hidden = active;
  $("dedupBtn").setAttribute("aria-expanded", String(active));
  updatePreviewToggleBtn();
  updateWorkspace();
}

function selectDedupPreview(relativePath) {
  const info = dedupReview?.files[relativePath];
  if (!dedupActive || !info || $("dedupScanBtn").disabled) return;
  dedupPreview = { path: info.path, name: relativePath, size: info.size };
  dedupShowPreview = true;
  updateDedupPreview();
  showVideoPreview(dedupPreview);
}

function updateDedupPreview() {
  for (const button of $("dedupResults").querySelectorAll("[data-preview-path]")) {
    button.setAttribute("aria-current", String(button.dataset.previewPath === dedupPreview?.name));
  }
  updatePreviewToggleBtn();
  updateWorkspace();
}

function renderDedupProgress(job) {
  const progress = job.progress;
  const visible = !!progress && job.status === "running";
  $("dedupProgress").hidden = !visible;
  if (!visible) return;
  const phases = {discover: "遍历目录", hash: "完全相同检查", frames: "抽帧分析", compare: "相似度比较", review: "整理结果"};
  const done = progress.completed || 0;
  const total = progress.total;
  const knownTotal = Number.isFinite(total) && total > 0;
  const percent = knownTotal ? Math.min(100, Math.floor(done / total * 100)) : null;
  const counts = knownTotal ? `${done} / ${total} · ${percent}%`
    : progress.phase === "compare" ? `已比较 ${done} 对` : progress.phase === "discover" ? `已发现 ${done} 个视频` : `已处理 ${done} 个`;
  const elapsed = job.started_at ? ` · 已用时 ${fmtTime(Date.now() / 1000 - job.started_at)}` : "";
  $("dedupProgressText").textContent = `${phases[progress.phase] || "扫描中"} · ${counts}${elapsed}`;
  const bar = $("dedupProgressBar");
  if (knownTotal) {
    bar.max = total;
    bar.value = done;
  } else {
    bar.removeAttribute("value");
  }
  $("dedupProgressFile").textContent = progress.current ? `当前：${progress.current}` : "";
}

function applyDedupStatus(job) {
  const status = $("dedupStatus");
  const running = job.status === "running" || job.status === "busy";
  $("dedupScanBtn").disabled = running;
  if (job.root === state.root && job.path !== undefined) {
    dedupFolder = {root: state.root, path: job.path};
    $("dedupFolder").textContent = job.path ? `${state.root} / ${job.path}` : state.root;
  }
  if (running) {
    status.textContent = job.status === "busy" ? "其他根目录的查重仍在运行，正在等待…" : "正在扫描…刷新页面后会继续恢复结果";
  } else if (job.status === "done" && job.result) {
    const review = job.result;
    if (dedupReview?.review_id !== review.review_id) {
      resetDedupResults();
      review.selected.forEach(path => dedupChecked.add(path));
    }
    dedupReview = review;
    const {summary, matches} = review;
    const total = summary.exact_groups + summary.visual_pairs;
    const count = renderDedupResults();
    status.textContent = `已扫描 ${summary.files} 个视频，展示 ${count} 组重复结果`
      + (summary.errors ? `，${summary.errors} 项读取失败` : "")
      + (matches.length < total ? `。当前展示 ${matches.length} 条匹配依据，共找到 ${total} 条。` : "。");
  } else if (job.status === "failed") {
    status.textContent = "扫描失败：" + job.error;
  }
  updateDedupSelection();
  renderDedupProgress(job);
  return running;
}

function scheduleDedupRestore() {
  clearTimeout(dedupPollTimer);
  dedupPollTimer = setTimeout(restoreDedup, 1500);
}

async function restoreDedup() {
  const requestId = ++dedupStatusRequest;
  const root = state.root;
  clearTimeout(dedupPollTimer);
  $("dedupScanBtn").disabled = true;
  try {
    const job = await api("/api/dedup/status");
    if (requestId !== dedupStatusRequest || root !== state.root) return;
    if (applyDedupStatus(job)) scheduleDedupRestore();
  } catch (e) {
    if (requestId !== dedupStatusRequest || root !== state.root) return;
    $("dedupStatus").textContent = "暂时无法读取查重状态，正在重试：" + e.message;
    scheduleDedupRestore();
  }
}

async function startDedup(event) {
  event.preventDefault();
  if ($("dedupScanBtn").disabled || !dedupFolder) return;
  const folder = dedupFolder;
  ++dedupStatusRequest;
  clearTimeout(dedupPollTimer);
  $("dedupScanBtn").disabled = true;
  $("dedupStatus").textContent = "正在扫描…";
  renderDedupProgress({status: "running", progress: {phase: "discover", completed: 0, total: null}});
  resetDedupResults();
  try {
    const request = {path: folder.path, exact_only: $("dedupExactOnly").checked, background: true};
    if (!request.exact_only) {
      request.threshold = $("dedupThreshold").valueAsNumber / 100;
      request.decode_mode = $("dedupDecodeMode").value;
    }
    const job = await api("/api/dedup/scan", {
      method: "POST",
      headers: {"Content-Type": "application/json"},
      body: JSON.stringify(request),
    });
    if (state.root !== folder.root) return;
    if (applyDedupStatus(job)) scheduleDedupRestore();
  } catch (e) {
    // A response can be lost after the server accepted the scan. Reconnect first.
    if (state.root !== folder.root) return;
    $("dedupStatus").textContent = "正在重新连接查重任务：" + e.message;
    scheduleDedupRestore();
  }
}

function resetDedupResults() {
  dedupReview = null;
  dedupPreview = null;
  dedupChecked.clear();
  $("dedupActions").hidden = true;
  $("dedupFeedback").textContent = "";
  $("dedupResults").replaceChildren();
  if (dedupActive) {
    stopPlayer();
    updateWorkspace();
  }
}

function groupDedupMatches(matches) {
  // A file appears once per group. Keep the underlying matches for cleanup validation.
  const byFile = new Map();
  for (const match of matches) {
    for (const path of match.paths) {
      if (!byFile.has(path)) byFile.set(path, []);
      byFile.get(path).push(match);
    }
  }

  const unvisited = new Set(matches);
  const groups = [];
  for (const first of matches) {
    if (!unvisited.delete(first)) continue;
    const evidence = [first];
    const paths = new Set();
    for (let index = 0; index < evidence.length; index++) {
      for (const path of evidence[index].paths) {
        if (paths.has(path)) continue;
        paths.add(path);
        for (const related of byFile.get(path)) {
          if (unvisited.delete(related)) evidence.push(related);
        }
      }
    }
    groups.push({ paths: [...paths], evidence });
  }
  return groups;
}

function formatDedupSimilarity(value) {
  return `${(value * 100).toFixed(1)}%`;
}

function renderDedupResults() {
  const results = $("dedupResults");
  results.replaceChildren();
  const suggested = new Set(dedupReview.selected);
  const groups = groupDedupMatches(dedupReview.matches);
  groups.forEach(({ paths, evidence }, index) => {
    const row = document.createElement("li");
    const visual = evidence.filter((match) => match.type === "visual");
    const heading = document.createElement("h3");
    heading.className = "dedup-group-heading";
    heading.textContent = `第 ${index + 1} 组 · ${visual.length ? "内容相似" : "完全相同"} · ${paths.length} 个视频`;
    row.append(heading);

    if (visual.length) {
      const similarities = visual.map((match) => match.similarity);
      const low = formatDedupSimilarity(Math.min(...similarities));
      const high = formatDedupSimilarity(Math.max(...similarities));
      const details = document.createElement("details");
      details.className = "dedup-evidence";
      const summary = document.createElement("summary");
      summary.textContent = `直接相似度 ${low === high ? low : `${low}–${high}`} · 查看匹配依据`;
      const list = document.createElement("ul");
      for (const match of evidence) {
        const item = document.createElement("li");
        const label = match.type === "exact" ? "完全相同" : formatDedupSimilarity(match.similarity);
        item.textContent = `${label} · ${match.paths.join("、")}`;
        list.append(item);
      }
      details.append(summary, list);
      row.append(details);
    }

    const files = document.createElement("ul");
    files.className = "dedup-group-files";
    paths.sort((a, b) => Number(suggested.has(a)) - Number(suggested.has(b)));
    for (const path of paths) {
      const info = dedupReview.files[path];
      const item = document.createElement("li");
      item.className = "dedup-file";
      const checkbox = document.createElement("input");
      checkbox.type = "checkbox";
      checkbox.dataset.path = path;
      checkbox.setAttribute("aria-label", `选中 ${path} 移入回收站`);

      const preview = document.createElement("button");
      preview.type = "button";
      preview.className = "dedup-preview";
      preview.dataset.previewPath = path;
      preview.setAttribute("aria-label", `预览 ${path}`);
      preview.setAttribute("aria-current", String(dedupPreview?.name === path));

      const cover = document.createElement("span");
      cover.className = "dedup-cover";
      const image = document.createElement("img");
      image.alt = "";
      image.loading = "lazy";
      image.src = `/api/thumbnail?path=${encodeURIComponent(info.path)}&v=${info.thumbnail_version}`;
      image.addEventListener("error", () => { cover.textContent = "无缩略图"; }, { once: true });
      cover.append(image);

      const details = document.createElement("span");
      const name = document.createElement("strong");
      name.textContent = path;
      if (!suggested.has(path)) {
        const badge = document.createElement("span");
        badge.className = "dedup-keep";
        badge.textContent = "推荐保留";
        name.append(" ", badge);
      }
      const properties = document.createElement("span");
      properties.className = "dedup-properties";
      const specs = [];
      if (info.width && info.height) specs.push(`${info.width}×${info.height}`);
      if (info.duration) specs.push(fmtTime(info.duration));
      if (info.bitrate) specs.push(`${Math.round(info.bitrate / 1000)} kb/s`);
      specs.push(fmtSize(info.size));
      properties.textContent = specs.join(" · ");
      const date = document.createElement("span");
      date.className = "dedup-properties";
      const source = { metadata: "视频创建", birth: "文件创建", modified: "文件修改" }[info.time_source];
      date.textContent = `${source} ${new Date(info.original_time * 1000).toLocaleString("zh-CN", { hour12: false })}`;
      details.append(name, properties, date);
      preview.append(cover, details);
      item.append(checkbox, preview);
      files.append(item);
    }
    row.append(files);
    if (evidence.some((match) => match.paths.length < match.path_count)) {
      const rest = document.createElement("p");
      rest.className = "dedup-properties";
      rest.textContent = "部分完全相同的视频未展开。";
      row.append(rest);
    }
    results.append(row);
  });
  $("dedupActions").hidden = !groups.length;
  updateDedupSelection();
  return groups.length;
}

function updateDedupSelection() {
  if (!dedupReview) return;
  const busy = $("dedupScanBtn").disabled;
  for (const checkbox of $("dedupResults").querySelectorAll("input[data-path]")) {
    checkbox.checked = dedupChecked.has(checkbox.dataset.path);
    checkbox.disabled = busy;
  }
  for (const preview of $("dedupResults").querySelectorAll("[data-preview-path]")) preview.disabled = busy;
  const safe = new Set();
  for (const { paths } of dedupReview.matches) {
    if (paths.some((path) => !dedupChecked.has(path))) paths.forEach((path) => safe.add(path));
  }
  const missingKeeper = [...dedupChecked].some((path) => !safe.has(path));
  $("dedupSelection").textContent = `已选 ${dedupChecked.size} 个文件`
    + (missingKeeper ? "，请为每个待清理文件保留至少一个直接匹配项" : "");
  $("dedupTrashBtn").disabled = !dedupChecked.size || missingKeeper || busy;
}

async function trashDuplicates() {
  if (!dedupReview || $("dedupTrashBtn").disabled) return;
  const paths = [...dedupChecked];
  if (!confirm(`将选中的 ${paths.length} 个视频移入回收站？\n\n请核对选中的文件。网络位置可能无法从回收站恢复。`)) return;

  $("dedupScanBtn").disabled = true;
  updateDedupSelection();
  if (paths.includes(dedupPreview?.name)) {
    dedupPreview = null;
    if (dedupActive) stopPlayer();
    updateDedupPreview();
  }
  const feedback = $("dedupFeedback");
  feedback.dataset.state = "running";
  feedback.textContent = "正在移入回收站…";
  try {
    const { deleted_paths, errors } = await api("/api/dedup/trash", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ review_id: dedupReview.review_id, paths }),
    });
    const deleted = new Set(deleted_paths);
    const remaining = new Set();
    dedupReview.matches = dedupReview.matches.flatMap((match) => {
      const paths = match.paths.filter((path) => !deleted.has(path));
      if (paths.length < 2) return [];
      paths.forEach((path) => remaining.add(path));
      return [{ ...match, paths, path_count: match.path_count - (match.paths.length - paths.length) }];
    });
    for (const path of dedupChecked) {
      if (!remaining.has(path)) dedupChecked.delete(path);
    }
    const groupCount = renderDedupResults();
    if (deleted.size) {
      $("dedupStatus").textContent = groupCount ? `剩余 ${groupCount} 组重复结果。` : "没有剩余的已展示匹配。";
      await browse(state.currentDir);
    }
    feedback.textContent = `已移入回收站 ${deleted.size} 个视频`
      + (errors.length ? `，${errors.length} 个失败。 ${errors[0]}` : "。");
    feedback.dataset.state = errors.length ? "error" : "done";
    toast(feedback.textContent, errors.length > 0);
    if (errors.length) feedback.scrollIntoView({block: "nearest"});
  } catch (e) {
    feedback.textContent = `清理失败：${e.message}`;
    feedback.dataset.state = "error";
    toast(feedback.textContent, true);
    feedback.scrollIntoView({block: "nearest"});
  } finally {
    $("dedupScanBtn").disabled = false;
    updateDedupSelection();
  }
}

/* ---------- 文件浏览 ---------- */

async function browse(path) {
  try {
    const data = await api(`/api/files?path=${encodeURIComponent(path)}`);
    state.currentDir = data.path;
    localStorage.setItem("lastDir", data.path);  // 刷新后恢复上次浏览目录
    state.parentDir = data.parent;
    state.dirs = data.dirs;
    state.directoryFiles = data.files;
    renderDirs();
    applyFileExtensionFilter();
  } catch (e) { toast(e.message, true); }
}

function applyFileExtensionFilter() {
  state.files = state.directoryFiles.filter((file) => {
    const extension = file.name.slice(file.name.lastIndexOf(".")).toLowerCase();
    return !state.hiddenVideoExtensions.has(extension);
  });
  const visiblePaths = new Set(state.files.map((file) => file.path));
  for (const path of state.checked) {
    if (!visiblePaths.has(path)) state.checked.delete(path);
  }
  if (state.selectedFile && !visiblePaths.has(state.selectedFile.path)) {
    state.selectedFile = null;
    if (!dedupActive && !tagPreview) stopPlayer();
  }
  renderFiles();
  updateBatchCount();
}

function renderDirs() {
  $("dirList").innerHTML = state.dirs
    .map((d) => `<div class="dir-item" data-p="${d.path}">📁 <span class="name">${esc(d.name)}</span></div>`)
    .join("");
  $("dirList").querySelectorAll(".dir-item").forEach((el) =>
    el.addEventListener("click", () => browse(el.dataset.p)));
}

function sortedFiles() {
  const list = [...state.files];
  const [key, dir] = state.sort.split("-");
  const mult = dir === "desc" ? -1 : 1;
  return list.sort((a, b) => {
    if (key === "name") return a.name.localeCompare(b.name, "zh-CN") * mult;
    if (key === "time") return (a.mtime - b.mtime) * mult;
    if (key === "size") return (a.size - b.size) * mult;
    return 0;
  });
}

function renderFiles() {
  const files = sortedFiles();
  const listEl = $("fileList");
  listEl.className = state.view === "grid" ? "file-grid" : "file-list";
  listEl.innerHTML = files.map((f) => {
    const active = state.selectedFile?.path === f.path ? " active" : "";
    const checked = state.checked.has(f.path) ? "checked" : "";
    if (state.view === "grid") {
      return `<div class="grid-item${active}" data-p="${f.path}">
        <input type="checkbox" ${checked} data-cb="${f.path}">
        <img src="/api/thumbnail?path=${encodeURIComponent(f.path)}&v=${f.ctime || state.thumbVersion}" alt="" loading="lazy" draggable="false">
        <div class="grid-name" title="${esc(f.path)}">${esc(f.name)}</div>
        <div class="grid-size">${fmtSize(f.size)}</div>
      </div>`;
    }
    return `<div class="file-item${active}" data-p="${f.path}">
      <input type="checkbox" ${checked} data-cb="${f.path}">
      <span>🎬</span><span class="name" title="${esc(f.path)}">${esc(f.name)}</span>
      <span class="size">${fmtSize(f.size)}</span>
    </div>`;
  }).join("");

  if (selBoxEl) listEl.appendChild(selBoxEl);  // 重建 innerHTML 后重新挂载框选矩形
  listEl.querySelectorAll(state.view === "grid" ? ".grid-item" : ".file-item").forEach((el) => {
    el.addEventListener("click", (e) => {
      if (boxSel.suppressClick) return;  // 框选结束后抑制误触的单击预览
      if (e.target.dataset.cb === undefined && e.target.type !== "checkbox")
        selectFile(el.dataset.p, false, true);  // 再次点击取消勾选
    });
    const cb = el.querySelector('input[type=checkbox]');
    cb.addEventListener("click", (e) => e.stopPropagation());
    cb.addEventListener("change", (e) => {
      if (e.target.checked) state.checked.add(e.target.dataset.cb);
      else state.checked.delete(e.target.dataset.cb);
      updateBatchCount();
    });
  });
}

/* ---------- 框选（列表 / 缩略图通用） ---------- */

function initBoxSelection() {
  const container = $("fileList");
  selBoxEl = document.createElement("div");
  selBoxEl.className = "select-box";
  selBoxEl.hidden = true;
  container.appendChild(selBoxEl);

  // mousedown：在列表空白区按下即开始（点在文件项/复选框上不启动，避免干扰单击预览与勾选）
  container.addEventListener("mousedown", (e) => {
    if (e.button !== 0) return;
    if (e.target.closest(".file-item, .grid-item, input")) return;
    const r = container.getBoundingClientRect();
    boxSel.started = true;
    boxSel.active = false;
    boxSel.x0 = e.clientX - r.left + container.scrollLeft;
    boxSel.y0 = e.clientY - r.top + container.scrollTop;
    boxSel.adding = e.shiftKey || e.ctrlKey || e.metaKey;
    boxSel.base = new Set(state.checked);
    e.preventDefault();  // 阻止文本选择
  });

  document.addEventListener("mousemove", (e) => {
    if (!boxSel.started) return;
    const r = container.getBoundingClientRect();
    const x = e.clientX - r.left + container.scrollLeft;
    const y = e.clientY - r.top + container.scrollTop;
    if (!boxSel.active) {
      if (Math.hypot(x - boxSel.x0, y - boxSel.y0) < 5) return;  // 阈值：避免单击误触
      boxSel.active = true;
      selBoxEl.hidden = false;
      document.body.classList.add("selecting-files");
    }
    const left = Math.min(x, boxSel.x0), top = Math.min(y, boxSel.y0);
    const w = Math.abs(x - boxSel.x0), h = Math.abs(y - boxSel.y0);
    Object.assign(selBoxEl.style, { left: left + "px", top: top + "px", width: w + "px", height: h + "px" });
    // 命中检测：容器坐标 vs 各项相对容器的位置
    container.querySelectorAll(".file-item, .grid-item").forEach((el) => {
      if (el === selBoxEl) return;
      const er = el.getBoundingClientRect();
      const elx = er.left - r.left + container.scrollLeft;
      const ely = er.top - r.top + container.scrollTop;
      const hit = elx < left + w && elx + er.width > left && ely < top + h && ely + er.height > top;
      el.classList.toggle("box-hit", hit);
    });
  });

  document.addEventListener("mouseup", () => {
    if (!boxSel.started) return;
    boxSel.started = false;
    if (!boxSel.active) return;  // 未激活：保留普通单击行为
    boxSel.active = false;
    selBoxEl.hidden = true;
    document.body.classList.remove("selecting-files");
    const hit = [...container.querySelectorAll(".box-hit")].map((el) => el.dataset.p);
    container.querySelectorAll(".box-hit").forEach((el) => el.classList.remove("box-hit"));
    // 应用勾选：Shift/Ctrl 追加，否则替换
    if (!boxSel.adding) state.checked.clear();
    hit.forEach((p) => state.checked.add(p));
    // 同步复选框
    container.querySelectorAll(".file-item, .grid-item").forEach((el) => {
      const cb = el.querySelector('input[type=checkbox]');
      if (cb) cb.checked = state.checked.has(el.dataset.p);
    });
    updateBatchCount();
    // 抑制框选松手时浏览器补发的 click（否则会误触发预览）
    boxSel.suppressClick = true;
    setTimeout(() => { boxSel.suppressClick = false; }, 0);
  });
}

function updateBatchCount() {
  updateFileToolbar();
  updateWorkspace();
  updateRenamePreview();
  syncConcatOrder();
}

/* ---------- 拼接顺序：与勾选集合同步，保留已排好的相对顺序 ---------- */

function syncConcatOrder() {
  const valid = new Set([...state.checked]);
  state.concatOrder = state.concatOrder.filter((p) => valid.has(p));  // 移除取消勾选的
  for (const f of state.files) {                                      // 追加新勾选的
    if (state.checked.has(f.path) && !state.concatOrder.includes(f.path))
      state.concatOrder.push(f.path);
  }
  renderConcatList();
}

function renderConcatList() {
  const el = $("concatList");
  if (!el) return;
  const paths = state.concatOrder;
  if (!paths.length) { el.innerHTML = '<div class="concat-empty">请先勾选文件</div>'; return; }
  el.innerHTML = paths.map((p, i) => `
    <div class="concat-row-item" draggable="true" data-i="${i}">
      <span class="chandle" title="拖拽调整顺序">⠿</span>
      <span class="cidx">${i + 1}</span>
      <span class="cname" title="${esc(p)}">${esc(p.split("/").pop())}</span>
    </div>`).join("");
  // 拖拽排序（整行为拖拽区）
  let dragIdx = null;
  el.querySelectorAll(".concat-row-item").forEach((row) => {
    row.addEventListener("dragstart", (e) => {
      dragIdx = Number(row.dataset.i);
      row.classList.add("dragging");
      e.dataTransfer.effectAllowed = "move";
      e.dataTransfer.setData("text/plain", String(dragIdx));
    });
    row.addEventListener("dragend", () => {
      row.classList.remove("dragging", "drag-over");
      dragIdx = null;
    });
    row.addEventListener("dragover", (e) => {
      e.preventDefault(); e.dataTransfer.dropEffect = "move"; row.classList.add("drag-over");
    });
    row.addEventListener("dragleave", (e) => {
      if (!row.contains(e.relatedTarget)) row.classList.remove("drag-over");
    });
    row.addEventListener("drop", (e) => {
      e.preventDefault();
      row.classList.remove("drag-over");
      const from = dragIdx ?? Number(e.dataTransfer.getData("text/plain"));
      const to = Number(row.dataset.i);
      if (Number.isInteger(from) && from !== to) {
        const [item] = state.concatOrder.splice(from, 1);
        state.concatOrder.splice(to, 0, item);
        renderConcatList();
      }
      dragIdx = null;
    });
  });
}

/* ---------- 右侧工作区显隐 ---------- */

function updateWorkspace() {
  if (dedupActive) {
    const visible = !!dedupPreview && dedupShowPreview;
    $("previewArea").hidden = !visible;
    $("selectedPanel").hidden = true;
    $("emptyState").hidden = visible;
    $("emptyPreviewMessage").textContent = dedupShowPreview ? "点击左侧查重结果预览视频" : "视频预览已隐藏";
    $("emptyPreviewHint").hidden = true;
    return;
  }
  if (smartTagActive || tagLibActive) {
    const visible = !!(tagPreview || state.selectedFile) && tagShowPreview;
    $("previewArea").hidden = !visible;
    $("selectedPanel").hidden = true;
    $("emptyState").hidden = visible;
    $("emptyPreviewMessage").textContent = !tagShowPreview ? "视频预览已隐藏" :
      (smartTagActive ? "点击左侧视频在这里预览" : "展开标签的关联视频即可预览");
    $("emptyPreviewHint").hidden = true;
    return;
  }
  const hasPreview = !!state.selectedFile;
  const hasChecked = state.checked.size > 0;
  $("previewArea").hidden = !hasPreview || !state.showPreview;
  $("selectedPanel").hidden = !hasChecked;
  $("emptyState").hidden = hasPreview || hasChecked;
  $("emptyPreviewMessage").textContent = "从左侧选择一个视频文件开始预览";
  $("emptyPreviewHint").hidden = false;
  // 勾选了文件但尚未预览时，提示可点击文件名预览
  $("previewHint").hidden = hasPreview || !hasChecked;
}

let previewRequest = 0;

function stopPlayer() {
  previewRequest++;
  const v = $("player");
  delete v.dataset.previewPath;
  try { v.pause(); v.removeAttribute("src"); v.load(); } catch { /* ignore */ }
}

/* ---------- 全选 / 取消全选 ---------- */

function updateFileToolbar() {
  const total = state.files.length;
  const n = state.files.filter((f) => state.checked.has(f.path)).length;
  $("fileCount").textContent = `文件 ${total}`;
  const btn = $("selectAllBtn");
  btn.textContent = total && n === total ? "☒ 取消全选" : "☑ 全选";
  btn.disabled = !total;
}

function selectAllToggle() {
  const all = state.files.every((f) => state.checked.has(f.path));
  if (all) state.files.forEach((f) => state.checked.delete(f.path));
  else state.files.forEach((f) => state.checked.add(f.path));
  renderFiles();
  updateBatchCount();
}

/* ---------- 预览与元信息 ---------- */

async function selectFile(path, force = false, toggleCheck = false) {
  const f = state.files.find((x) => x.path === path);
  if (!f || dedupActive) return;
  state.selectedFile = f;
  // 文件列表/缩略图点击：勾选状态取反（再次点击取消勾选）；其余调用点仍为追加勾选
  if (toggleCheck) {
    if (state.checked.has(path)) state.checked.delete(path);
    else state.checked.add(path);
  } else {
    state.checked.add(path);
  }
  renderFiles();
  updateBatchCount();  // 同步工具栏、功能区与重命名预览的勾选状态
  const current = await showVideoPreview(f, force);
  if (!current || dedupActive) return;
  if (currentOp() === "detect") loadDetectResult();
  if (currentOp() === "meta") loadMetadata();
}

async function showVideoPreview(file, force = false, position = null) {
  const request = ++previewRequest;
  const player = $("player");
  const pathChanged = player.dataset.previewPath !== file.path || force;
  $("previewTitle").textContent = "🎬 " + file.name;
  if (pathChanged) {
    player.dataset.previewPath = file.path;
    player.src = `/api/stream?path=${encodeURIComponent(file.path)}${force ? `&t=${Date.now()}` : ""}`;
    $("metaInfo").replaceChildren();
  }
  if (position !== null) player.currentTime = position;

  let info = {};
  try { info = await api(`/api/probe?path=${encodeURIComponent(file.path)}`); }
  catch (e) {
    if (request === previewRequest) toast("读取元信息失败: " + e.message, true);
  }
  if (request !== previewRequest) return false;
  const bits = [
    info.width && info.height ? `${info.width}×${info.height}` : null,
    info.duration ? `时长 ${fmtTime(info.duration)}` : null,
    info.codec ? info.codec : null,
    info.rotation ? `旋转 ${(360 - info.rotation) % 360}°` : null,
    info.bitrate ? `${(info.bitrate / 1e6).toFixed(1)} Mbps` : null,
    fmtSize(info.size || file.size),
  ].filter(Boolean);
  $("metaInfo").innerHTML = bits.map((b) => `<span>${esc(b)}</span>`).join("");
  if (pathChanged) loadPreviewBoxes(file.path, request);
  return true;
}

/* ---------- 预览检测框叠加（来自任务 2 的 ai_boxes） ---------- */

async function loadPreviewBoxes(path, request = previewRequest) {
  state.previewBoxes = [];
  state.previewBoxFrame = -1;
  renderPreviewBoxes();
  try {
    const r = await api(`/api/detect?path=${encodeURIComponent(path)}`);
    if (request !== previewRequest) return;
    state.previewBoxes = (r.result?.ai_boxes || []).filter(
      (f) => Array.isArray(f.objects) && f.objects.length);
    renderPreviewBoxes();
  } catch (e) {
    // 检测缓存未生成时静默：预览本身不应因缺 AI 结果而报错
  }
}

function applyPreviewBoxToggle() {
  const overlay = $("boxOverlay");
  if (!overlay) return;
  const on = !!$("previewBoxToggle")?.checked;
  overlay.hidden = !on;
  if (on) { state.previewBoxFrame = -1; renderPreviewBoxes(); }
}

// 框坐标已归一化到原视频画面；这里按播放器实际 contain 区域换算到像素
function renderPreviewBoxes() {
  const overlay = $("boxOverlay");
  if (!overlay || overlay.hidden) return;
  const player = $("player");
  const frames = state.previewBoxes;
  if (!frames.length || !player.videoWidth || !player.videoHeight) {
    overlay.replaceChildren();
    return;
  }
  let nearest = 0;
  let best = Infinity;
  for (let i = 0; i < frames.length; i++) {
    const diff = Math.abs(frames[i].t - player.currentTime);
    if (diff < best) { best = diff; nearest = i; }
  }
  // 抽样框只在该采样点附近显示，不能跨越无物体的镜头。
  if (best > 0.5) {
    if (overlay.firstChild) overlay.replaceChildren();
    state.previewBoxFrame = -1;
    return;
  }
  if (nearest === state.previewBoxFrame) return;
  state.previewBoxFrame = nearest;
  const cw = player.clientWidth, ch = player.clientHeight;
  const scale = Math.min(cw / player.videoWidth, ch / player.videoHeight);
  const dispW = player.videoWidth * scale, dispH = player.videoHeight * scale;
  const offX = (cw - dispW) / 2, offY = (ch - dispH) / 2;
  const minScore = state.preferences?.box_min_score ?? 0.25;
  overlay.innerHTML = frames[nearest].objects.filter((o) => o.score >= minScore).map((o) => {
    const [x1, y1, x2, y2] = o.box || [];
    if ([x1, y1, x2, y2].some((v) => typeof v !== "number")) return "";
    const left = offX + x1 * dispW, top = offY + y1 * dispH;
    const width = Math.max(2, (x2 - x1) * dispW);
    const height = Math.max(2, (y2 - y1) * dispH);
    const label = o.label || o.name || "";
    const score = Number(o.score || 0).toFixed(2);
    return `<div class="detect-box" style="left:${left.toFixed(1)}px;top:${top.toFixed(1)}px;`
      + `width:${width.toFixed(1)}px;height:${height.toFixed(1)}px">`
      + `<span>${esc(label)} ${score}</span></div>`;
  }).join("");
}

/* ---------- 截取 / 旋转（统一按勾选文件批量执行） ---------- */

function markCurrentTime(inputId) {
  if (!state.selectedFile) return toast("请先点击文件开始预览", true);
  $(inputId).value = fmtTime($("player").currentTime);
}

function playRange() {
  const s = parseTime($("batchStart").value), e = parseTime($("batchEnd").value);
  if (s === null || e === null || e <= s) return toast("请先设置有效的起点/终点", true);
  const v = $("player");
  v.currentTime = s;
  v.play();
  const stopAt = () => { if (v.currentTime >= e) { v.pause(); v.removeEventListener("timeupdate", stopAt); } };
  v.addEventListener("timeupdate", stopAt);
}

function requireChecked() {
  const paths = [...state.checked];
  if (!paths.length) { toast("请先在左侧勾选文件", true); return null; }
  return paths;
}

async function doBatch(action) {
  const paths = requireChecked();
  if (!paths) return;
  const body = { action, paths, lossless: getMode(action === "cut" ? "batchCutMode" : "batchRotMode") };
  if (action === "cut") {
    const start = parseTime($("batchStart").value), end = parseTime($("batchEnd").value);
    if (start === null || end === null || end <= start)
      return toast("请输入有效的起点/终点（终点需大于起点）", true);
    Object.assign(body, { start, end });
  } else {
    body.degree = state.rotateDegree;
    // 旋转会原地替换文件：若当前预览的文件在批次中，先停播释放文件句柄。
    // 保留 selectedFile 引用，pollTasks 才能在任务完成后识别并自动重播最新画面。
    if (state.selectedFile && paths.includes(state.selectedFile.path)) {
      stopPlayer();
    }
  }
  try {
    const r = await api("/api/batch", {
      method: "POST", headers: { "Content-Type": "application/json" },
      body: JSON.stringify(body),
    });
    toast(`已提交 ${r.count} 个${action === "cut" ? "截取" : "旋转"}任务`);
    clearSelection();  // 任务已提交，自动取消勾选，避免对同一文件重复操作
    pollTasks();
  } catch (e) { toast(e.message, true); }
}

/* ---------- 批量删除 ---------- */

async function doDelete() {
  const paths = requireChecked();
  if (!paths) return;
  const note = paths.length > 1
    ? `确定删除已选择的 ${paths.length} 个文件吗？`
    : `确定删除「${paths[0].split("/").pop()}」吗？`;
  if (!confirm(note + "\n\n本地磁盘文件将移入回收站（可恢复）；网络位置可能被直接删除。")) return;
  try {
    const r = await api("/api/delete", {
      method: "POST", headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ paths }),
    });
    if (r.failed) toast(`已删除 ${r.deleted} 个，${r.failed} 个失败：${r.errors[0] || ""}`, true);
    else toast(`已删除 ${r.deleted} 个文件（已移入回收站）`);
    clearSelection();  // 删除完成后取消勾选（失败项也一并取消，避免误操作残留文件）
    await browse(state.currentDir);
  } catch (e) { toast("删除失败: " + e.message, true); }
}

/* ---------- 批量重命名 ---------- */

function renamePaths() {
  // 按当前文件列表顺序取勾选项，保证「第一个文件」与用户所见一致
  return state.files.filter((f) => state.checked.has(f.path)).map((f) => f.path);
}

function renameBaseName() {
  const mode = document.querySelector('input[name="renameBaseMode"]:checked')?.value || "first";
  if (mode === "custom") return $("renameBase").value.trim();
  const first = renamePaths()[0];
  if (!first) return "";
  const name = first.split("/").pop();
  return name.replace(/\.[^.]+$/, "");
}

function updateRenamePreview() {
  const el = $("renamePreview");
  if (!el) return;
  const paths = renamePaths();
  if (!paths.length) { el.innerHTML = '<span class="rp-more">请先勾选文件</span>'; return; }
  // 输入框始终显示「第一个文件名」作为默认基础名；切到自定义模式时直接带入、可编辑
  const mode = document.querySelector('input[name="renameBaseMode"]:checked')?.value || "first";
  if (mode === "first") $("renameBase").value = renameBaseName();
  const base = renameBaseName();
  if (!base) { el.innerHTML = '<span class="rp-more">请输入基础文件名</span>'; return; }
  const start = Math.max(0, parseInt($("renameStart").value, 10) || 0);
  const digits = parseInt($("renameDigits").value, 10) || 0;
  const rows = paths.slice(0, 6).map((p, i) => {
    const name = p.split("/").pop();
    const dot = name.lastIndexOf(".");
    const ext = dot > 0 ? name.slice(dot) : "";
    const num = String(start + i).padStart(digits, "0");
    return `<div class="rp-row"><span class="rp-new">${esc(base)}_${num}${esc(ext)}</span><span class="rp-old">← ${esc(name)}</span></div>`;
  });
  if (paths.length > 6) rows.push(`<div class="rp-more">… 共 ${paths.length} 个文件</div>`);
  el.innerHTML = rows.join("");
}

async function doRename() {
  const paths = renamePaths();
  if (!paths.length) return toast("请先在左侧勾选文件", true);
  const mode = document.querySelector('input[name="renameBaseMode"]:checked')?.value || "first";
  const custom = $("renameBase").value.trim();
  if (mode === "custom" && !custom) return toast("请输入基础文件名", true);
  const start = parseInt($("renameStart").value, 10);
  if (!Number.isInteger(start) || start < 0) return toast("起始序号需为非负整数", true);
  const digits = parseInt($("renameDigits").value, 10) || 0;
  if (![0, 2, 3].includes(digits)) return toast("补零位数无效", true);
  const label = mode === "custom" ? `「${custom}_序号」` : "第一个文件名 + 序号";
  if (!confirm(`确定将选中的 ${paths.length} 个文件按 ${label} 重命名吗？原扩展名保持不变。`)) return;

  try {
    const r = await api("/api/rename", {
      method: "POST", headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ paths, base: mode === "custom" ? custom : "", start, digits }),
    });
    // 同步勾选集合与当前预览的文件路径，避免重命名后出现「文件不存在」
    const map = new Map(r.items.map((x) => [x.from, x.to]));
    state.checked = new Set([...state.checked].map((p) => map.get(p) || p));
    const cur = state.selectedFile?.path;
    if (cur && map.has(cur)) { state.selectedFile = null; stopPlayer(); }
    await browse(state.currentDir);
    if (cur && map.has(cur) && state.files.some((f) => f.path === map.get(cur)))
      await selectFile(map.get(cur), true);
    state.thumbVersion++;
    updateRenamePreview();
    if (r.failed) toast(`已重命名 ${r.renamed} 个，${r.failed} 个失败：${r.errors[0] || ""}`, true);
    else toast(`已重命名 ${r.renamed} 个文件${r.skipped ? `（${r.skipped} 个无需改动）` : ""}`);
  } catch (e) { toast("重命名失败: " + e.message, true); }
}

/* ---------- 视频拼接 ---------- */

async function doConcat() {
  const paths = state.concatOrder.slice();
  if (paths.length < 2) return toast("拼接至少需要勾选 2 个视频", true);
  const mode = document.querySelector('input[name="concatMode"]:checked')?.value || "copy";
  try {
    const r = await api("/api/concat", {
      method: "POST", headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ paths, mode }),  // name 留空：后端用第一个文件名 + _拼接
    });
    toast(`已提交拼接任务：${r.output.split(/[\\/]/).pop()}`);
    clearSelection();  // 任务已提交，自动取消勾选
    pollTasks();
  } catch (e) { toast("拼接失败: " + e.message, true); }
}

/* ---------- 智能检测 ---------- */

function currentOp() {
  return document.querySelector(".op-tab.active")?.dataset.op || "";
}

function timeLabel(t) {
  const m = Math.floor(t / 60);
  const s = t % 60;
  return `${m}:${s.toFixed(2).padStart(5, "0")}`;
}

async function loadDetectResult() {
  const f = state.selectedFile;
  const box = $("detectResult");
  if (!f) {
    box.innerHTML = '<div class="detect-empty">请先预览一个视频</div>';
    $("detectStatus").textContent = "";
    return;
  }
  try {
    const r = await api("/api/detect?path=" + encodeURIComponent(f.path));
    if (r.status === "done") {
      renderDetectResult(r.result);
      $("detectStatus").textContent = "检测结果已就绪";
    } else {
      box.innerHTML = '<div class="detect-empty">尚未检测，点击「开始检测」分析当前视频</div>';
      $("detectStatus").textContent = "";
    }
  } catch (e) {
    box.innerHTML = '<div class="detect-empty">读取检测结果失败</div>';
    $("detectStatus").textContent = "";
  }
}

function renderDetectResult(result) {
  const box = $("detectResult");
  if (!result) { box.innerHTML = ""; return; }
  const parts = [];
  const groups = [["black", "黑帧区间", false], ["silence", "静音区间", false],
                  ["scene", "场景切换点", true]];
  for (const [key, title, isPoint] of groups) {
    const items = result[key] || [];
    if (!items.length) continue;
    parts.push(`<div><div class="detect-group-title">${title}（${items.length}）</div>`);
    for (const it of items) {
      const t = isPoint ? it.time : it.start;
      const label = isPoint
        ? `${timeLabel(it.time)} · 分数 ${Number(it.score).toFixed(2)}`
        : `${timeLabel(it.start)} → ${timeLabel(it.end)} · ${Number(it.duration).toFixed(2)}s`;
      parts.push(`<div class="detect-row" data-t="${t}"><span class="dr-time">${label}</span><span class="dr-dur">点击定位</span></div>`);
    }
    parts.push("</div>");
  }
  if (result.errors && Object.keys(result.errors).length) {
    parts.push(`<div class="detect-empty">部分检测失败：${esc(Object.values(result.errors).join("；"))}</div>`);
  }
  box.innerHTML = parts.length ? parts.join("")
    : '<div class="detect-empty">未检测到黑帧 / 静音 / 场景切换</div>';
  box.querySelectorAll(".detect-row").forEach((row) =>
    row.addEventListener("click", () => {
      const v = $("player");
      v.currentTime = Number(row.dataset.t);
      v.play();
    }));
}

async function runDetect() {
  const f = state.selectedFile;
  if (!f) return toast("请先预览一个视频", true);
  const types = [...document.querySelectorAll("[data-detect-type]:checked")]
    .map((el) => el.dataset.detectType);
  if (!types.length) return toast("请至少选择一种检测类型", true);
  const options = {
    black_min: Number($("detectBlackMin").value) || 1,
    black_pix_th: 0.1,
    silence_noise: $("detectNoise").value.trim() || "-40dB",
    silence_min: Number($("detectSilenceMin").value) || 1,
    scene_threshold: Number($("detectSceneTh").value) || 0.4,
  };
  try {
    await api("/api/detect", {
      method: "POST", headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ path: f.path, types, options }),
    });
    $("detectStatus").textContent = "检测任务已提交";
    toast("检测任务已提交，完成后自动显示结果");
    pollTasks();
  } catch (e) { toast("检测失败: " + e.message, true); }
}

/* ---------- 元数据与标签 ---------- */

const TAG_SOURCE_TEXT = {manual: "手动", auto: "自动", detected: "检测", imported: "导入"};

async function loadMetadata() {
  const f = state.selectedFile;
  if (!f) {
    $("metaDetail").innerHTML = '<div class="md-row">请先预览一个视频</div>';
    $("tagList").innerHTML = "";
    $("tagSuggest").textContent = "";
    return;
  }
  try {
    const info = await api("/api/metadata?path=" + encodeURIComponent(f.path));
    if (scanResultsRoot === state.root) {
      const item = scanItems.find(item => item.path === f.path);
      if (item) {
        item.tags = info.tags || [];
        persistScanResults();
        if (smartTagActive) renderScanResults();
      }
    }
    const tags = info.format_tags || {};
    $("metaTitle").value = tags.title || "";
    $("metaComment").value = tags.comment || "";
    $("metaArtist").value = tags.artist || "";
    const audio = (info.streams || []).find((s) => s.codec_type === "audio");
    $("metaLanguage").value = (audio && audio.tags && audio.tags.language) || "";
    renderTags(info.tags || [], info.suggestions || []);
    const rows = [
      `容器：${info.format_name || "-"}`,
      `时长：${fmtTime(info.duration || 0)}`,
      `分辨率：${info.width}×${info.height}`,
      `编码：${info.codec || "-"}`,
      `流数量：${(info.streams || []).length}`,
      `章节：${(info.chapters || []).length}`,
    ];
    const extra = Object.entries(tags)
      .filter(([k]) => !["title", "comment", "artist"].includes(k))
      .map(([k, v]) => `${k}：${v}`);
    $("metaDetail").innerHTML = [...rows, ...extra]
      .map((s) => `<div class="md-row">${esc(s)}</div>`).join("");
  } catch (e) {
    $("metaDetail").innerHTML = `<div class="md-row">读取失败：${esc(e.message)}</div>`;
  }
}

function renderTags(tags, suggestions) {
  $("tagList").innerHTML = tags.length ? tags.map((t, i) => `
    <span class="tag-pill ${t.source !== "manual" ? "auto" : ""}">
      ${esc(t.name)} <span class="tag-src">${TAG_SOURCE_TEXT[t.source] || t.source}</span>
      <button class="tag-del" data-i="${i}" title="删除标签">×</button>
    </span>`).join("") : '<span class="detect-empty">暂无标签</span>';
  $("tagList").querySelectorAll(".tag-del").forEach((btn) =>
    btn.addEventListener("click", () =>
      deleteTag(tags[Number(btn.dataset.i)])));
  const accepted = new Set(tags.map((t) => t.name));
  const pending = suggestions.filter((s) => !accepted.has(s.name));
  $("tagSuggest").innerHTML = pending.length
    ? "建议：" + pending.map((s, i) => `<button class="tag-suggest-pill" data-s-i="${i}" title="${esc(s.meta?.reason || "")}">＋ ${esc(s.name)}</button>`).join("")
    : "";
  $("tagSuggest").querySelectorAll("[data-s-i]").forEach((el) =>
    el.addEventListener("click", () => acceptSuggestion(pending[Number(el.dataset.sI)])));
}

async function deleteTag(tag) {
  const f = state.selectedFile;
  if (!f) return;
  if (scanResultsRoot === state.root && scanItems.some(item => item.path === f.path)) {
    return removeScanLabel(f.path, tag.name);
  }
  try {
    await api("/api/tags", {
      method: "DELETE", headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ path: f.path, name: tag.name, source: tag.source,
        label_id: tag.meta?.label_id || null }),
    });
    await loadMetadata();
    if (smartTagActive) renderSmartTagSuggest();
  } catch (e) { toast("删除标签失败: " + e.message, true); }
}

async function addTag() {
  const f = state.selectedFile;
  const name = $("tagNameInput").value.trim();
  if (!f) return toast("请先预览一个视频", true);
  if (!name) return toast("请输入标签名", true);
  try {
    await api("/api/tags", {
      method: "POST", headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ path: f.path, name, source: "manual", confidence: 1 }),
    });
    $("tagNameInput").value = "";
    await loadMetadata();
  } catch (e) { toast("添加标签失败: " + e.message, true); }
}

async function saveMetadata() {
  const f = state.selectedFile;
  if (!f) return toast("请先预览一个视频", true);
  const format_tags = {};
  for (const [key, id] of [["title", "metaTitle"], ["comment", "metaComment"],
                           ["artist", "metaArtist"]]) {
    const v = $(id).value.trim();
    if (v) format_tags[key] = v;
  }
  const stream_tags = {};
  const lang = $("metaLanguage").value.trim();
  if (lang) {
    try {
      const info = await api("/api/metadata?path=" + encodeURIComponent(f.path));
      const audio = (info.streams || []).find((s) => s.codec_type === "audio");
      if (audio) stream_tags[String(audio.index)] = {language: lang};
    } catch { /* 读取失败则跳过流标签 */ }
  }
  try {
    await api("/api/metadata", {
      method: "POST", headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ path: f.path, format_tags, stream_tags }),
    });
    toast("元数据更新任务已提交");
    pollTasks();
  } catch (e) { toast("保存失败: " + e.message, true); }
}

/* ---------- 任务队列 ---------- */

const STATUS_TEXT = { queued: "排队中", running: "处理中", done: "完成", failed: "失败" };
let pollTimer = null;
let seenDoneIds = null;   // 已知完成的任务 ID，用于检测「新完成」以回刷预览

async function pollTasks() {
  try {
    const { tasks } = await api("/api/tasks");
    renderTasks(tasks);
    const active = tasks.some((t) => t.status === "queued" || t.status === "running");
    if (active) {
      if (!pollTimer) pollTimer = setInterval(pollTasks, 1500);
    } else if (pollTimer) {
      clearInterval(pollTimer);
      pollTimer = null;
    }

    // 检测新完成的任务：刷新文件列表，并回刷正在预览的相关文件
    const doneIds = new Set(tasks.filter((t) => t.status === "done").map((t) => t.id));
    if (seenDoneIds === null) {
      seenDoneIds = doneIds;  // 首次轮询只记录，避免页面加载时误回刷
    } else {
      const fresh = tasks.filter((t) => t.status === "done" && !seenDoneIds.has(t.id));
      seenDoneIds = doneIds;
      if (fresh.length) {
        const cur = state.selectedFile?.path;
        // 旋转会原地替换，截取会新增文件——两者均需重播当前文件以看到最新内容
        const related = cur && fresh.some((t) =>
          t.source === cur || t.output === cur || (t.sources || []).includes(cur));
        // 主动清掉相关文件的旧缩略图：旋转保留 mtime，后端缓存 key 不会自己变化
        const touched = [...new Set(fresh.flatMap((t) =>
          [t.source, t.external_output ? null : t.output, ...(t.sources || [])]).filter(Boolean))];
        if (touched.length) {
          try {
            await api("/api/thumbnail/invalidate", {
              method: "POST", headers: { "Content-Type": "application/json" },
              body: JSON.stringify({ paths: touched }),
            });
          } catch { /* 失效失败不阻断列表刷新 */ }
        }
        state.thumbVersion++;  // 递增版本号，刷新缩略图（破浏览器缓存）
        await browse(state.currentDir);
        if (related && state.files.some((f) => f.path === cur)) {
          // 仅重播刷新画面，不重新勾选（保持"任务后自动取消勾选"）
          state.selectedFile = state.files.find((f) => f.path === cur);
          await showVideoPreview(state.selectedFile, true);  // force 破缓存
        } else if (cur && !state.files.some((f) => f.path === cur))
          toast("预览文件已不存在，已刷新列表", true);
        // 检测/元数据任务完成后刷新当前面板（无需重播视频）
        if (fresh.some((t) => t.kind === "detect") && currentOp() === "detect")
          loadDetectResult();
        if (fresh.some((t) => t.kind === "metadata") && currentOp() === "meta")
          loadMetadata();
      }
    }
    const done = tasks.filter((t) => t.status === "done").length;
    $("taskSummary").textContent = tasks.length ? `${done}/${tasks.length} 完成` : "";
    const running = tasks.filter((t) => t.status === "queued" || t.status === "running").length;
    $("fabBadge").hidden = running === 0;
    $("fabBadge").textContent = running;
  } catch { /* 后端不可达时静默 */ }
}

function renderTasks(tasks) {
  $("taskList").innerHTML = tasks.map((t) => `
    <div class="task-item">
      <div class="task-title">
        <span class="t" title="${esc(t.title)}">${esc(t.title)}</span>
        <span class="task-status ${t.status}">${STATUS_TEXT[t.status]}${t.status === "running" ? ` ${Math.round(t.progress * 100)}%` : ""}</span>
      </div>
      <div class="progress-bar"><div class="progress-fill ${t.status}" style="width:${Math.round(t.progress * 100)}%"></div></div>
      ${t.output && t.status === "done" ? (t.external_output
        ? `<a class="task-output" href="/api/tasks/${encodeURIComponent(t.id)}/output" target="_blank" rel="noopener" title="在新标签页预览">↳ ${esc(t.output)}</a>`
        : `<div class="task-output" data-p="${esc(t.output)}" title="点击预览">↳ ${esc(t.output)}</div>`) : ""}
      ${t.error ? `<div class="task-error">${esc(t.error)}</div>` : ""}
    </div>`).join("");
  $("taskList").querySelectorAll(".task-output[data-p]").forEach((el) =>
    el.addEventListener("click", () => { selectFile(el.dataset.p); }));
}

/* ---------- 事件绑定 ---------- */

$("rootSaveBtn").addEventListener("click", saveRoot);
$("openDirBtn").addEventListener("click", openCurrentDir);
$("previewBoxToggle").addEventListener("change", applyPreviewBoxToggle);
$("player").addEventListener("timeupdate", renderPreviewBoxes);
$("player").addEventListener("seeked", renderPreviewBoxes);
$("player").addEventListener("loadedmetadata", () => {
  state.previewBoxFrame = -1;
  renderPreviewBoxes();
});
const extensionOptions = () => Array.from($("fileExtensionOptions").querySelectorAll('input[type="checkbox"]'));
$("fileConfigBtn").addEventListener("click", () => {
  const preferences = state.preferences;
  $("ffmpegDirInput").value = preferences.ffmpeg_dir;
  $("configDedupThreshold").value = Number((preferences.dedup_threshold * 100).toFixed(1));
  $("configDedupDecode").value = preferences.dedup_decode_mode;
  $("configDedupExactOnly").checked = preferences.dedup_exact_only;
  $("configDedupExclusions").value = preferences.dedup_excluded_dirs.join("\n");
  $("configDedupWorkers").value = preferences.dedup_workers;
  $("configProcessingWorkers").value = preferences.processing_workers;
  $("configOutputDir").value = preferences.output_dir;
  $("configCacheDir").value = preferences.cache_dir;
  $("configSmartPageSize").value = preferences.smart_page_size;
  $("configAiEnabled").checked = preferences.smart_ai_enabled;
  $("configBoxMinScore").value = Number((preferences.box_min_score * 100).toFixed(1));
  $("configPreviewBoxes").checked = preferences.preview_boxes;
  $("fileConfigError").textContent = "";
  for (const option of extensionOptions()) option.checked = !state.hiddenVideoExtensions.has(option.value);
  $("fileConfigDialog").showModal();
});
$("selectAllExtensionsBtn").addEventListener("click", () => {
  for (const option of extensionOptions()) option.checked = true;
});
$("cancelFileConfigBtn").addEventListener("click", () => $("fileConfigDialog").close());
$("fileConfigDialog").addEventListener("cancel", (event) => {
  if ($("cancelFileConfigBtn").disabled) event.preventDefault();
});
function setFileConfigBusy(busy) {
  $("fileConfigForm").querySelectorAll("fieldset, .file-config-actions button").forEach((element) => {
    element.disabled = busy;
  });
}
document.querySelectorAll("[data-config-picker]").forEach((picker) => {
  picker.addEventListener("click", async () => {
    const input = $(picker.dataset.configPicker);
    setFileConfigBusy(true);
    $("fileConfigError").textContent = "";
    try {
      const path = await pickFolder(input.value);
      if (path) input.value = path;
    } catch (err) {
      $("fileConfigError").textContent = err.message;
    } finally {
      setFileConfigBusy(false);
      input.focus();
    }
  });
});
$("fileConfigForm").addEventListener("submit", async (event) => {
  event.preventDefault();
  if ($("saveFileConfigBtn").disabled) return;
  const hiddenExtensions = extensionOptions().filter((option) => !option.checked).map((option) => option.value);
  const settings = {
    ffmpeg_dir: $("ffmpegDirInput").value.trim(),
    dedup_threshold: $("configDedupThreshold").valueAsNumber / 100,
    dedup_decode_mode: $("configDedupDecode").value,
    dedup_exact_only: $("configDedupExactOnly").checked,
    dedup_excluded_dirs: $("configDedupExclusions").value.split(/\r?\n/),
    dedup_workers: $("configDedupWorkers").valueAsNumber,
    processing_workers: $("configProcessingWorkers").valueAsNumber,
    output_dir: $("configOutputDir").value.trim(),
    cache_dir: $("configCacheDir").value.trim(),
    smart_page_size: $("configSmartPageSize").valueAsNumber,
    smart_ai_enabled: $("configAiEnabled").checked,
    preview_boxes: $("configPreviewBoxes").checked,
    box_min_score: $("configBoxMinScore").valueAsNumber / 100,
  };
  $("fileConfigError").textContent = "";
  setFileConfigBusy(true);
  try {
    const { preferences } = await api("/api/settings/preferences", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(settings),
    });
    state.preferences = preferences;
    applyDedupDefaults();
    applySmartDefaults();
    localStorage.setItem("hiddenVideoExtensions", hiddenExtensions.join(","));
    state.hiddenVideoExtensions = new Set(hiddenExtensions);
    $("fileConfigDialog").close();
    applyFileExtensionFilter();
  } catch (err) {
    $("fileConfigError").textContent = err.message;
    $("fileConfigError").scrollIntoView({ block: "nearest" });
  } finally {
    setFileConfigBusy(false);
  }
});
$("rootInput").addEventListener("keydown", (e) => e.key === "Enter" && saveRoot());
$("pickBtn").addEventListener("click", pickRoot);
$("dedupBtn").addEventListener("click", openDedup);
$("dedupCloseBtn").addEventListener("click", closeDedup);
$("smartTagBtn").addEventListener("click", openSmartTag);
$("smartTagCloseBtn").addEventListener("click", closeSmartTag);
$("tagLibBtn").addEventListener("click", openTagLib);
$("tagLibCloseBtn").addEventListener("click", closeTagLib);
// 单一入口：一次点击运行两项任务，结果都回填同一个列表
$("smartForceBtn").addEventListener("click", () => runSmartRecognition(scanMeta.page, true));
$("scanSearch").addEventListener("input", renderScanResults);
$("scanResultFilter").addEventListener("change", renderScanResults);
$("vocabSearch").addEventListener("input", renderVocabulary);
$("vocabCategory").addEventListener("change", renderVocabulary);
$("vocabStatusFilter").addEventListener("change", renderVocabulary);
$("smartScanBtn").addEventListener("click", () => runSmartRecognition(scanMeta.page));
$("scanClearBtn").addEventListener("click", clearScanResults);
$("scanAcceptAllBtn").addEventListener("click", acceptAllScanSuggestions);
$("scanPageSelect").addEventListener("change", (e) => selectRecognitionPage(Number(e.target.value)));
$("scanPageSize").addEventListener("change", () => {
  $("scanPageSize").value = getPageSize();
  selectRecognitionPage(1);
});
// 「每页」快捷菜单：点 ▾ 展开 20/50/100，选中后写入输入框并触发重扫
(function () {
  const menu = $("scanPageSizeMenu");
  const btn = $("scanPageSizeMenuBtn");
  const setMenu = (open) => {
    menu.hidden = !open;
    btn.setAttribute("aria-expanded", String(open));
  };
  btn.addEventListener("click", (e) => {
    e.stopPropagation();
    setMenu(menu.hidden);
  });
  menu.querySelectorAll("[data-page-size]").forEach((el) =>
    el.addEventListener("click", () => {
      $("scanPageSize").value = el.dataset.pageSize;
      setMenu(false);
      $("scanPageSize").dispatchEvent(new Event("change"));
    }));
  document.addEventListener("click", (e) => {
    if (!menu.hidden && !e.target.closest(".page-size-box")) setMenu(false);
  });
})();
$("vocabCategory").addEventListener("change", loadVocabulary);
$("vocabRefreshBtn").addEventListener("click", loadVocabulary);
$("vocabAddBtn").addEventListener("click", () => openVocabDialog());
$("vocabCat").addEventListener("change", () => {
  if ($("vocabCat").value === "property" && $("vocabRule").value === "semantic") {
    $("vocabRule").value = "filename";
  }
  syncVocabFields();
});
$("vocabRule").addEventListener("change", syncVocabFields);
$("vocabCancelBtn").addEventListener("click", () => $("vocabDialog").close());
$("vocabForm").addEventListener("submit", (e) => { e.preventDefault(); saveVocabDialog(); });
$("dedupForm").addEventListener("submit", startDedup);
$("dedupTrashBtn").addEventListener("click", trashDuplicates);
$("dedupResults").addEventListener("click", ({ target }) => {
  const preview = target.closest("[data-preview-path]");
  if (preview) selectDedupPreview(preview.dataset.previewPath);
});
$("dedupResults").addEventListener("change", ({ target }) => {
  const path = target.dataset.path;
  if (path === undefined) return;
  if (target.checked) dedupChecked.add(path);
  else dedupChecked.delete(path);
  updateDedupSelection();
});
$("dedupExactOnly").addEventListener("change", updateDedupControls);
$("playRangeBtn").addEventListener("click", playRange);

function previewEnabled() {
  if (dedupActive) return dedupShowPreview;
  if (smartTagActive || tagLibActive) return tagShowPreview;
  return state.showPreview;
}

function updatePreviewToggleBtn() {
  const visible = previewEnabled();
  $("previewToggleBtn").textContent = visible ? "🎬 隐藏预览" : "🎬 显示预览";
}
$("previewToggleBtn").addEventListener("click", () => {
  if (dedupActive) dedupShowPreview = !dedupShowPreview;
  else if (smartTagActive || tagLibActive) tagShowPreview = !tagShowPreview;
  else {
    state.showPreview = !state.showPreview;
    localStorage.setItem("showPreview", state.showPreview ? "1" : "0");
  }
  if (!previewEnabled()) $("player").pause();
  updatePreviewToggleBtn();
  updateWorkspace();
});
$("batchCutBtn").addEventListener("click", () => doBatch("cut"));
$("batchRotateBtn").addEventListener("click", () => doBatch("rotate"));
$("batchDeleteBtn").addEventListener("click", doDelete);
$("batchRenameBtn").addEventListener("click", doRename);
$("batchConcatBtn").addEventListener("click", doConcat);
$("runDetectBtn").addEventListener("click", runDetect);
$("saveMetaBtn").addEventListener("click", saveMetadata);
$("addTagBtn").addEventListener("click", addTag);
$("tagNameInput").addEventListener("keydown", (e) => { if (e.key === "Enter") addTag(); });
$("concatClearOrderBtn").addEventListener("click", () => {
  state.concatOrder = [];
  syncConcatOrder();  // 按当前文件列表顺序重建
});
document.querySelectorAll('input[name="renameBaseMode"]').forEach((el) => {
  el.addEventListener("change", () => {
    $("renameBase").disabled = el.value !== "custom" || !el.checked;
    if (el.checked && el.value === "custom") $("renameBase").focus();
    updateRenamePreview();
  });
});
["renameBase", "renameStart", "renameDigits"].forEach((id) =>
  $(id).addEventListener("input", updateRenamePreview));
$("selectAllBtn").addEventListener("click", selectAllToggle);
$("sortSelect").addEventListener("change", (e) => { state.sort = e.target.value; renderFiles(); });
$("viewListBtn").addEventListener("click", () => switchView("list"));
$("viewGridBtn").addEventListener("click", () => switchView("grid"));

function switchView(view) {
  state.view = view;
  $("viewListBtn").classList.toggle("active", view === "list");
  $("viewGridBtn").classList.toggle("active", view === "grid");
  renderFiles();
}
function clearSelection() {
  state.checked.clear();
  renderFiles();
  updateBatchCount();
}
$("clearCheckBtn").addEventListener("click", clearSelection);

/* ---------- 视频方向检查 / 一键转正 ---------- */
let orientationResult = null;  // 最近一次检查结果（含需转正列表）

async function checkOrientation() {
  const btn = $("orientationBtn");
  const summary = $("orientationSummary");
  const list = $("orientationList");
  const apply = $("orientationApplyBtn");
  btn.disabled = true;
  apply.disabled = true;
  orientationResult = null;
  summary.textContent = "正在检查当前目录所有视频的方向，请稍候…";
  list.innerHTML = "";
  $("orientationDialog").showModal();
  try {
    const r = await api("/api/orientation/check", {
      method: "POST", headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ path: state.currentDir || "" }),
    });
    orientationResult = r;
    const lines = [
      `共检查 ${r.total} 个视频：横向 ${r.landscape_count} 个，竖屏 ${r.portrait_count} 个`
      + (r.failed_count ? `，探测失败 ${r.failed_count} 个` : "") + "。",
    ];
    if (!r.portrait_count) lines.push("没有需要转正的竖屏视频。");
    else lines.push("下列竖屏视频可一键顺时针旋转 90° 转为横向（无损，仅写旋转元数据）：");
    summary.textContent = lines.join(" ");

    const rows = r.portrait.map((f) => {
      const size = f.display_width && f.display_height
        ? `${f.display_width}×${f.display_height}` : "未知";
      return `<div class="orientation-row">
        <img src="/api/thumbnail?path=${encodeURIComponent(f.path)}" alt="" loading="lazy">
        <span class="orientation-name" title="${esc(f.path)}">${esc(f.name)}</span>
        <span class="orientation-size">${esc(size)}</span>
      </div>`;
    });
    list.innerHTML = rows.join("")
      + (r.failed.length ? `<div class="orientation-failed">探测失败：${esc(r.failed.map((f) => f.name).join("、"))}</div>` : "");
    apply.disabled = r.portrait_count === 0;
  } catch (e) {
    summary.textContent = "检查失败: " + e.message;
    toast("方向检查失败: " + e.message, true);
  } finally {
    btn.disabled = false;
  }
}

async function applyOrientation() {
  if (!orientationResult?.portrait?.length) return;
  const paths = orientationResult.portrait.map((f) => f.path);
  const apply = $("orientationApplyBtn");
  apply.disabled = true;
  apply.textContent = `正在提交 ${paths.length} 个转正任务…`;
  try {
    // /api/batch 单次最多 200 个，分批提交
    const BATCH = 200;
    let submitted = 0;
    for (let i = 0; i < paths.length; i += BATCH) {
      await api("/api/batch", {
        method: "POST", headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ action: "rotate", paths: paths.slice(i, i + BATCH),
                               degree: 90, lossless: true }),
      });
      submitted += Math.min(BATCH, paths.length - i);
    }
    $("orientationDialog").close();
    toast(`已提交 ${submitted} 个转正任务`);
    pollTasks();
  } catch (e) {
    toast("转正任务提交失败: " + e.message, true);
  } finally {
    apply.textContent = "🔄 一键全部转正（顺时针 90°）";
    apply.disabled = false;
  }
}

$("orientationBtn").addEventListener("click", checkOrientation);
$("orientationCloseBtn").addEventListener("click", () => $("orientationDialog").close());
$("orientationApplyBtn").addEventListener("click", applyOrientation);

/* 已选择面板：功能标签切换 + 各功能独立折叠 */
$("opTabs").querySelectorAll(".op-tab").forEach((tab) => {
  tab.addEventListener("click", () => {
    const op = tab.dataset.op;
    $("opTabs").querySelectorAll(".op-tab").forEach((b) => b.classList.toggle("active", b === tab));
    document.querySelectorAll("[data-op-card]").forEach((card) => {
      card.hidden = card.dataset.opCard !== op;
    });
    if (op === "concat") syncConcatOrder();  // 切到拼接时按勾选实时重建顺序列表
    if (op === "detect") loadDetectResult();
    if (op === "meta") loadMetadata();
  });
});
$("taskFab").addEventListener("click", () => {
  $("taskFab").hidden = true;
  $("taskPanel").hidden = false;
});
$("collapseTasksBtn").addEventListener("click", () => {
  $("taskPanel").hidden = true;
  $("taskFab").hidden = false;
});
$("clearTasksBtn").addEventListener("click", async () => {
  try {
    const r = await api("/api/tasks", { method: "DELETE" });
    renderTasks([]);
    $("taskSummary").textContent = "";
    $("fabBadge").hidden = true;
    toast(`已清除 ${r.cleared} 条任务记录`);
  } catch (err) { toast(err.message, true); }
});

document.querySelectorAll("[data-mark]").forEach((btn) =>
  btn.addEventListener("click", () => markCurrentTime(btn.dataset.mark)));

document.querySelectorAll(".degree-group button").forEach((btn) => {
  btn.addEventListener("click", () => {
    btn.parentElement.querySelectorAll("button").forEach((b) => b.classList.remove("active"));
    btn.classList.add("active");
    state.rotateDegree = Number(btn.dataset.bdeg);
  });
});

/* ---------- 左右分栏拖拽 ---------- */

function initSplitter() {
  const bar = $("splitter"), sidebar = $("sidebar");
  const saved = Number(localStorage.getItem("sidebarWidthPct"));
  if (saved >= 20 && saved <= 80) sidebar.style.setProperty("--sidebar-width", `${saved}%`);

  bar.addEventListener("mousedown", (e) => {
    e.preventDefault();
    bar.classList.add("dragging");
    document.body.classList.add("resizing");
    const move = (ev) => {
      const rect = document.querySelector("main").getBoundingClientRect();
      let pct = (ev.clientX - rect.left) / rect.width * 100;
      pct = Math.max(20, Math.min(80, pct));  // 两侧至少各留 20%
      sidebar.style.setProperty("--sidebar-width", `${pct}%`);
      localStorage.setItem("sidebarWidthPct", String(pct));
    };
    const up = () => {
      bar.classList.remove("dragging");
      document.body.classList.remove("resizing");
      document.removeEventListener("mousemove", move);
      document.removeEventListener("mouseup", up);
    };
    document.addEventListener("mousemove", move);
    document.addEventListener("mouseup", up);
  });
}

/* ---------- 启动 ---------- */

const savedShowPreview = localStorage.getItem("showPreview");
if (savedShowPreview !== null) state.showPreview = savedShowPreview === "1";
else if (localStorage.getItem("previewCollapsed") === "1") state.showPreview = false;
updatePreviewToggleBtn();

loadSettings().then(async () => {
  const last = localStorage.getItem("lastDir");
  if (last !== null) {
    await browse(last);
    // 上次目录已失效（换根目录/被删除）时回退到根目录
    if (state.currentDir !== last) await browse("");
  } else {
    await browse("");
  }
  if (localStorage.getItem("dedupOpenRoot") === state.root) openDedup();
});
pollTasks();
setInterval(() => { if (!pollTimer) pollTasks(); }, 10000); // 空闲时低频轮询
initSplitter();
initBoxSelection();
