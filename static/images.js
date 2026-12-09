/* IMAGE_TOOL — independent photo workspace, no video UI state or components. */
"use strict";
const $ = (id) => document.getElementById(id);
const SIMILARITY_DEFAULTS = {threshold:.50,grid_size:4,global_weight:.55,aligned_weight:.15,coverage_weight:.30,block_threshold:.25,block_match_ratio:.55,block_thresholds:[],group_check:"both",scan_limit:0,inference_batch:2,candidate_lookback:20,center_priority:false,center_threshold:.60,center_match_ratio:.75,edge_priority:false,edge_threshold:.90,center_min_matches:3,center_block_threshold:.60,shift_priority:false,shift_threshold:.90,text_priority:false,text_global_threshold:.40,ocr_bottom_fraction:.30,ocr_min_confidence:.75,ocr_min_chars:2,color_guard:false,color_similarity_min:.60,scale_priority:false,scale_threshold:.80,scale_global_min:.50,scale_min_gain:.10};
const PARAMETER_FIELDS = [["threshold","thresholdInput",1],["grid_size","gridSizeInput",1],["global_weight","globalWeightInput",100],["aligned_weight","alignedWeightInput",100],["coverage_weight","coverageWeightInput",100],["block_match_ratio","blockMatchRatioInput",100],["group_check","groupCheckInput",1],["scan_limit","scanLimitInput",1],["inference_batch","inferenceBatchInput",1],["candidate_lookback","candidateLookbackInput",1],["center_min_matches","centerMinMatchesInput",1],["center_block_threshold","centerBlockThresholdInput",1],["edge_threshold","edgeThresholdInput",1],["shift_threshold","shiftThresholdInput",1],["text_global_threshold","textGlobalThresholdInput",1],["ocr_bottom_fraction","ocrBottomFractionInput",100],["ocr_min_confidence","ocrMinConfidenceInput",100],["ocr_min_chars","ocrMinCharsInput",1],["color_similarity_min","colorSimilarityMinInput",1],["scale_threshold","scaleThresholdInput",1],["scale_global_min","scaleGlobalMinInput",1],["scale_min_gain","scaleMinGainInput",1]];
const state = {
  mode: "preview",
  previewGroups: true,
  migrationPlan: null,
  root: "",
  path: "",
  items: [],
  similarity: null,
  groupRenderKey: "",
  groupShown: new Map(),
  parameters: {...SIMILARITY_DEFAULTS},
  parameterDefaults: {...SIMILARITY_DEFAULTS},
  settingsSaving: false,
  history: [],
  historyBusy: false,
  scanLimit:null,
  rules: [],
  folders: [],
  selected: new Set(),
  busy: false,
  loading: false,
  inspected: null,
  galleryLimit: 120,
  galleryKey: "",
  galleryPaths: [],
  job: null,
  plan: null,
  planPaths: [],
  undoPlan: null,
  request: 0,
  nativePicker: false,
  metadata: null,
  manual: [],
};

let pollTimer = null,
  toastTimer = null,
  dragPath = null;
function esc(value) {
  return String(value ?? "").replace(
    /[&<>"']/g,
    (c) =>
      ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" })[
        c
      ],
  );
}
function size(bytes) {
  if (bytes >= 1073741824) return (bytes / 1073741824).toFixed(1) + " GB";
  if (bytes >= 1048576) return (bytes / 1048576).toFixed(1) + " MB";
  return Math.max(1, Math.round(bytes / 1024)) + " KB";
}
function date(value) {
  return value ? value.replace("T", " ").slice(0, 19) : "—";
}
function toast(message, error = false) {
  clearTimeout(toastTimer);
  $("toast").textContent = message;
  $("toast").className = "toast" + (error ? " error" : "");
  $("toast").hidden = false;
  toastTimer = setTimeout(
    () => ($("toast").hidden = true),
    error ? 8000 : 4000,
  );
}
function notice(message, error = false) {
  $("notice").hidden = !message;
  $("noticeText").textContent = message;
  $("notice").className = "notice" + (error ? " error" : "");
}
async function api(url, body, method) {
  const response = await fetch(url, {
    method: method || (body === undefined ? "GET" : "POST"),
    headers: { "Content-Type": "application/json" },
    ...(body === undefined ? {} : { body: JSON.stringify(body) }),
  });
  const data = await response.json();
  if (!response.ok)
    throw new Error(
      typeof data.detail === "string"
        ? data.detail
        : Array.isArray(data.detail)?data.detail.map(item=>item.msg).join("；"):JSON.stringify(data.detail || "请求失败"),
    );
  return data;
}
function groupName(id) {return state.similarity?.groups.find(g=>g.id===id)?.name||"未分组";}

function thumb(item) {
  return (
    "/api/images/thumbnail?path=" +
    encodeURIComponent(item.path) +
    "&v=" +
    encodeURIComponent(item.fingerprint)
  );
}


function isListedGroup(group){return group.state==="proposed"&&group.paths.length>0&&["manual","similarity"].includes(group.method);}
function visibleItems() {
  const query = $("searchInput").value.trim().toLocaleLowerCase();
  const orientation = $("orientationFilter").value;
  const scopeGroups=state.mode==="grouped"?(state.similarity?.groups||[]).filter(isListedGroup):null;
  const scopedPaths=scopeGroups===null?null:new Set(scopeGroups.flatMap(group=>group.paths));
  const confirmedPaths=state.mode==="similarity"?new Set((state.similarity?.groups||[]).filter(group=>group.state==="confirmed").flatMap(group=>group.paths)):null;
  const items = state.items.filter(
    (item) =>
      (!scopedPaths||scopedPaths.has(item.path))&&
      (!confirmedPaths||!confirmedPaths.has(item.path))&&
      (!query ||
        [
          item.name,
          item.path,
          ...((state.similarity?.groups||[]).filter(g=>g.paths.includes(item.path)).map(g=>g.name)),
          ...(item.tags || []).map((tag) => tag.name),
        ].some((text) => text.toLocaleLowerCase().includes(query))) &&
      (!orientation ||
        (orientation === "landscape"
          ? item.width > item.height
          : orientation === "portrait"
            ? item.height > item.width
            : item.width === item.height)),
  );
  const mode = $("sortSelect").value;
  const ranks = new Map(state.manual.map((path, index) => [path, index]));
  return items.sort((a, b) =>
    mode === "date"
      ? a.date.localeCompare(b.date) || a.path.localeCompare(b.path)
      : mode === "newest"
        ? b.date.localeCompare(a.date) || a.path.localeCompare(b.path)
        : mode === "resolution"
          ? b.width * b.height - a.width * a.height ||
            a.path.localeCompare(b.path)
          : mode === "manual"
            ? (ranks.get(a.path) ?? 1e9) - (ranks.get(b.path) ?? 1e9) ||
              a.path.localeCompare(b.path, undefined, { numeric: true })
            : a.path.localeCompare(b.path, undefined, { numeric: true }),
  );
}
function controls() {
  const busy=state.busy||state.loading||state.historyBusy;
  $("libraryLoading").hidden=!state.loading;
  $("gallery").setAttribute("aria-busy",String(state.loading));
  $("emptyState").hidden=state.loading||state.items.length>0;
  $("scanButton").disabled=busy||!state.root||!state.items.length;
  $("rulesButton").disabled=state.busy||state.historyBusy;
  $("chooseRoot").disabled=state.busy||state.historyBusy;
  $("emptyChoose").disabled=state.busy||state.historyBusy;
  $("refreshButton").disabled=state.loading||state.historyBusy;
  $("organizeButton").disabled=busy||state.selected.size<2;
  $("organizeButton").textContent=state.selected.size?`合并所选 ${state.selected.size} 张`:"合并所选图片";
  $("gallery").querySelectorAll("[data-review-group]").forEach(b=>b.disabled=busy||b.dataset.locked==="true");
  $("recursiveInput").disabled=busy;
  $("selectVisible").disabled=busy||!visibleItems().length;
  $("undoButton").disabled=busy||!state.undoPlan;
  $("selectionCount").hidden=!state.selected.size;
  $("clearSelection").hidden=!state.selected.size;
  $("selectionCount").textContent=`已选 ${state.selected.size} 张`;
  $("trashButton").disabled=busy||!state.selected.size;
  $("migrationButton").disabled=busy||!state.root;
  $("trashButton").textContent=state.deleting?`正在移入回收站（${state.trashSelection?.length||0} 张）…`:"删除所选";
  const confirmable=selectedConfirmableGroups();
  $("batchConfirmButton").hidden=state.mode!=="grouped";
  $("batchConfirmButton").disabled=busy||!confirmable.length;
  $("batchConfirmButton").textContent=confirmable.length?`批量确认 ${confirmable.length} 个组`:"批量确认所选组";
  const allConfirmable=allConfirmableGroups();
  $("confirmAllGroupsButton").hidden=state.mode!=="grouped";
  $("confirmAllGroupsButton").disabled=busy||!allConfirmable.length;
  $("confirmAllGroupsButton").textContent=allConfirmable.length?`全部确认 ${allConfirmable.length} 个组`:"全部确认";
  $("gallery").querySelectorAll(".photo-card").forEach(card=>{
   const selected=state.selected.has(card.dataset.path),input=card.querySelector("input");
   card.classList.toggle("selected",selected);input.checked=selected;input.disabled=busy;
   card.querySelector("button").setAttribute("aria-pressed",String(selected));
  });
  $("gallery").querySelectorAll("[data-select-group]").forEach(button=>{
   const paths=groupPaths(button.dataset.selectGroup),all=paths.length&&paths.every(p=>state.selected.has(p));
   button.disabled=busy;button.textContent=all?"取消组全选":"组全选";button.setAttribute("aria-pressed",String(Boolean(all)));
  });
  renderHistory();
}
function renderSidebar() {
  $("sourceName").textContent=state.root?state.root.replace(/\\/g,'/').split('/').filter(Boolean).pop():"未选择图片目录";
  $("sourcePath").textContent=state.root;$("sourcePath").title=state.root;
  for(const [id,mode] of [["previewMode","preview"],["similarityMode","similarity"],["groupedMode","grouped"]]){
    const active=state.mode===mode;$(id).classList.toggle("active",active);$(id).setAttribute("aria-pressed",String(active));
  }
  $("scanScope").hidden=state.mode==="preview";
}
function setViewMode(mode){
  if(!["preview","similarity","grouped"].includes(mode))return;
  if(mode===state.mode)return;
  state.mode=mode;state.galleryLimit=120;state.galleryKey="";state.galleryPaths=[];state.groupRenderKey="";state.groupShown.clear();
  render();
}

function renderGallery() {
  $("previewGroupsOption").hidden=state.mode!=="preview";
  $("previewGroupsToggle").checked=state.previewGroups;
  $("gallery").classList.toggle("preview-results",state.mode==="preview");
  if(state.mode==="preview"&&state.previewGroups&&state.similarity?.groups.length){renderSimilarityGroups();return;}
  if(state.mode!=="preview"){
    if(state.similarity?.groups.length){renderSimilarityGroups();return;}
    $("gallery").classList.remove("similarity-results");
    state.groupRenderKey="";state.groupShown.clear();state.galleryKey="";state.galleryPaths=[];
    $("gallery").innerHTML=state.mode==="grouped"?'<p class="filter-empty">暂无可显示的分组。</p>':'<p class="filter-empty">暂无相似分组。点击顶部「相似分组」开始扫描。</p>';
    $("visibleCount").textContent=`${visibleItems().length} 张`;
    $("recognitionSummary").hidden=false;$("recognitionSummary").textContent=state.mode==="grouped"?"暂无已分组图片":"暂无分组";$("loadMore").hidden=true;
    return;
  }
  $("gallery").classList.remove("similarity-results");
  state.groupRenderKey="";state.groupShown.clear();
  const items = visibleItems();
  $("visibleCount").textContent =
    `${items.length}${items.length===state.items.length?"":" / "+state.items.length} 张`;
  $("loadMore").hidden = items.length <= state.galleryLimit;
  $("recognitionSummary").hidden=true;
  $("recognitionSummary").textContent="预览模式";
  $("loadMore").textContent =
    `继续显示图片（剩余 ${Math.max(0, items.length - state.galleryLimit)} 张）`;
  if (!items.length && state.items.length) {
    state.galleryKey="";state.galleryPaths=[];
    $("gallery").innerHTML =
      '<p class="filter-empty">暂无符合条件的图片。</p>';
    return;
  }
  const shown=items.slice(0,state.galleryLimit);
  const key=JSON.stringify(shown.map(p=>[p.path,p.fingerprint]));
  if(key===state.galleryKey){updateResults();return;}
  const paths=shown.map(p=>p.path);
  const append=state.galleryPaths.length>0&&paths.length>state.galleryPaths.length&&state.galleryPaths.every((p,i)=>p===paths[i])&&state.galleryKey===JSON.stringify(shown.slice(0,state.galleryPaths.length).map(p=>[p.path,p.fingerprint]));
  const oldCount=append?state.galleryPaths.length:0;
  const markup = shown.slice(oldCount)
    .map(
      (item) =>
        `<article class="photo-card ${state.selected.has(item.path)?"selected":""}" data-path="${esc(item.path)}" draggable="false"><input class="check-image" type="checkbox" ${state.selected.has(item.path)?"checked":""} aria-label="选择 ${esc(item.name)}" ${state.busy?"disabled":""}><button class="photo-image" data-open="${esc(item.path)}" title="${esc(item.path)} · 点击勾选"><img src="${thumb(item)}" alt="${esc(item.name)}" loading="lazy" decoding="async"></button><span class="photo-name" title="${esc(item.name)}">${esc(item.name)}</span><span class="photo-result" data-result="${esc(item.path)}"></span></article>`,
    )
    .join("");
  if(state.mergePreviewPatch){
    const existing=new Map([...$("gallery").querySelectorAll('.photo-card')].map(card=>[card.dataset.path,card]));
    const keep=new Set(paths);
    existing.forEach((card,path)=>{if(!keep.has(path)){card.remove();existing.delete(path);}});
    let previous=null;
    for(const item of shown){
      let card=existing.get(item.path);
      if(!card){$("gallery").insertAdjacentHTML('beforeend',photoMarkup(item));card=[...$("gallery").querySelectorAll('.photo-card')].find(card=>card.dataset.path===item.path);}
      const next=previous?previous.nextElementSibling:$("gallery").firstElementChild;
      if(card!==next)$("gallery").insertBefore(card,next);
      previous=card;
    }
  }else if(append)$("gallery").insertAdjacentHTML("beforeend",markup);else $("gallery").innerHTML=markup;
  state.galleryKey=key;state.galleryPaths=paths;
  updateResults();
  bindPhotoCards();
}
function bindPhotoCards(){
 $("gallery").querySelectorAll(".photo-card").forEach(card=>{
  if(card.dataset.bound)return;card.dataset.bound="true";
  const image=card.querySelector("img");
  image.draggable=false;
  image.addEventListener("load",()=>card.classList.add("image-ready"));
  image.addEventListener("error",()=>{card.classList.add("image-error");image.alt="预览读取失败";});
  if(image.complete&&image.naturalWidth)card.classList.add("image-ready");
  card.querySelector("input").addEventListener("change",event=>{
   if(state.busy||state.loading){controls();return;}
   event.target.checked?state.selected.add(card.dataset.path):state.selected.delete(card.dataset.path);controls();
  });
  card.addEventListener("click",event=>{
   if(event.target.closest("input")||Date.now()<suppressSelectionClick)return;
   togglePhoto(card.dataset.path);
  });
  card.addEventListener("dragstart",event=>event.preventDefault());
 });
}
function togglePhoto(path){
 if(state.busy||state.loading)return;
 state.selected.has(path)?state.selected.delete(path):state.selected.add(path);controls();
}
function groupPaths(id){
 if(id==="unscanned"){
  const grouped=new Set((state.similarity?.groups||[]).flatMap(g=>g.paths));
  return state.items.filter(p=>!grouped.has(p.path)).map(p=>p.path);
 }
 return state.similarity?.groups.find(g=>g.id===id)?.paths||[];
}
function selectGroup(id){
 if(state.busy||state.loading)return;
 const paths=groupPaths(id),all=paths.length&&paths.every(p=>state.selected.has(p));
 paths.forEach(p=>all?state.selected.delete(p):state.selected.add(p));controls();
}

function updateResults(){ $("gallery").querySelectorAll("[data-result]").forEach(node=>node.hidden=true); }
function render() {
  renderSidebar();
  $("emptyState").hidden=state.items.length>0;
  $("emptyChoose").textContent=state.root?"更换目录":"选择图片目录";
  $("gallery").style.setProperty("--columns",$("densityInput").value);
  renderGallery();controls();
}
async function refresh({selectMode=false}={}) {
  if (!state.root) {
    render();
    return;
  }
  const generation = ++state.request;
  state.loading = true;
  controls();
  try {
    const data = await api(
      "/api/images/library?path=" +
        encodeURIComponent(state.path) +
        "&recursive=" +
        $("recursiveInput").checked,
    );
    if (generation !== state.request) return;
    state.items = data.items;
    state.similarity = data.similarity || null;
    if(selectMode){
      const confirmed=new Set((state.similarity?.groups||[]).filter(group=>group.state==="confirmed").flatMap(group=>group.paths));
      state.mode=state.similarity?.groups.length&&state.items.some(item=>!confirmed.has(item.path))?"similarity":"preview";
      state.galleryLimit=120;state.galleryKey="";state.groupRenderKey="";
    }
    updateScanScope();
    state.folders = data.folders;
    state.rules = data.rules;
    const paths = new Set(state.items.map((p) => p.path));
    state.selected = new Set([...state.selected].filter((p) => paths.has(p)));
    if (data.errors.length)
      notice(
        `有 ${data.errors.length} 张图片读取失败，例如 ${data.errors[0].path}：${data.errors[0].error}`,
        true,
      );
    else if (data.truncated)
      notice("当前最多加载 20000 张图片，请进入子目录分批处理。");
    else notice("");
    render();
  } catch (error) {
    notice(error.message, true);
  } finally {
    if (generation === state.request) {
      state.loading = false;
      controls();
    }
  }
}


function updateScanScope(){
  const result=state.similarity;
  $("scanScope").textContent=result?.skipped_count!=null?`本次处理 ${result.scanned_count} 张 · 跳过已分组 ${result.skipped_count} 张 · 批次外未扫描 ${result.remaining_count} 张（新增上限 ${result.scan_limit||"不限"}）`:(result?.scan_limit?`扫描范围：按拍摄时间扫描前 ${result.scanned_count} / ${result.available_count} 张（上限 ${result.scan_limit}）`:(state.scanLimit?`跳过手动及已确认组，旧自动结果全部重算，另扫描最多 ${state.scanLimit} 张新图片`:"跳过手动及已确认组，扫描其余全部图片"));
  if(!state.scanLimit&&result)$("scanScope").textContent="下次扫描：当前目录范围内全部图片；"+$("scanScope").textContent.replace("本次处理","上次处理");
  if(result?.automatic_rescan_count!=null)$("scanScope").textContent+=`；旧结果重算 ${result.automatic_rescan_count} 张，新增 ${result.new_scan_count} 张`;
  if(result?.legacy_time_grouping)$("scanScope").textContent+="；旧结果含时间合组，请重新相似分组";
}

async function checkEngine() {
  try {const engine=await api("/api/images/engine");$("scanButton").title=engine.reason;$("similarityEngine").textContent=engine.reason;}
  catch {$("scanButton").title="点击开始识别";}
}
async function connectSettings() {
  const data = await api("/api/images/settings");
  state.root = data.configured||data.migration_job ? data.root : "";
  if(data.migration_job)state.job=data.migration_job;
  state.rules = data.rules;
  state.nativePicker = data.native_folder_picker;
  state.metadata = data.metadata_engine;
  $("migrationTarget").value=data.migration_target||"";
  state.nasEntry=data.nas_entry||"";$("nasEntry").value=state.nasEntry;
  if(!$("migrationTarget").value)$("migrationTarget").value=state.nasEntry;
  $("ocrRuleStatus").textContent=data.ocr_engine?.reason||"文字规则需要本地OCR模型";
  state.parameters={...SIMILARITY_DEFAULTS,...data.similarity_parameters};
  state.parameterDefaults={...SIMILARITY_DEFAULTS,...data.similarity_defaults};
  if(state.parameters.grid_size!==4)state.parameters={...state.parameters,grid_size:4,block_thresholds:[]};
  updateScanLimitHelp();
  try {
    state.manual = JSON.parse(
      localStorage.getItem("imageOrder:" + state.root) || "[]",
    );
    if (!Array.isArray(state.manual)) state.manual = [];
  } catch {
    state.manual = [];
  }
  render();
}
function rootDialog() {
  if (state.busy) return;
  $("rootPathInput").value = state.root;
  $("rootError").textContent = "";
  $("browseRoot").hidden = !state.nativePicker;
  $("rootDialog").showModal();
  $("rootPathInput").focus();
}
async function saveRoot(event) {
  event.preventDefault();
  const button = event.submitter;
  button.disabled = true;
  $("rootError").textContent = "";
  try {
    await changeRoot($("rootPathInput").value.trim());
    $("rootDialog").close();
  } catch (error) {
    $("rootError").textContent = error.message;
  } finally {
    button.disabled = false;
  }
}
function resetWorkspace(){
  ++state.request;clearTimeout(pollTimer);
  state.path="";state.job=null;state.undoPlan=null;state.plan=null;state.inspected=null;
  state.items=[];state.similarity=null;state.folders=[];state.galleryLimit=120;
  state.galleryKey="";state.galleryPaths=[];state.groupRenderKey="";state.groupShown.clear();
  state.selected.clear();state.mode="preview";state.loading=false;
  $("taskPanel").hidden=true;
}
async function changeRoot(root){
  state.historyBusy=true;controls();
  try{
    await api('/api/images/settings',{root});
    resetWorkspace();await connectSettings();
    await refresh({selectMode:true});await restoreJob();await updateUndo();await loadHistory();
  }finally{state.historyBusy=false;controls();}
}
function renderHistory(){
  const busy=state.busy||state.loading||state.historyBusy;
  $("directoryHistory").innerHTML=state.history.length?state.history.map(entry=>`<div class="history-entry ${entry.active?"active":""}"><button class="history-open" data-history-open="${esc(entry.id)}" title="${esc(entry.root)}" ${busy||!entry.available?"disabled":""}><strong>${esc(entry.name)}</strong><span>${esc(entry.root)}</span><small>${entry.available?`上次扫描 ${entry.scanned} 张`:"目录暂不可用"}</small></button><button class="history-delete" data-history-delete="${esc(entry.id)}" aria-label="删除目录历史 ${esc(entry.root)}" title="清除分组、缓存和撤销记录；图片与备份保留" ${busy?"disabled":""}>删除</button></div>`).join(""):'<p class="history-empty">暂无扫描历史</p>';
}
async function loadHistory(){
  try{const data=await api('/api/images/history');state.history=data.directories||[];renderHistory();}
  catch(error){console.warn('读取扫描历史失败',error);}
}
async function switchHistory(id){
  if(state.busy||state.loading||state.historyBusy)return;
  const entry=state.history.find(item=>item.id===id);if(!entry)return;
  try{await changeRoot(entry.root);}catch(error){toast('切换目录失败：'+error.message,true);}
}
async function deleteHistory(id){
  if(state.busy||state.loading||state.historyBusy)return;
  const entry=state.history.find(item=>item.id===id);if(!entry)return;
  if(!confirm(`删除目录历史「${entry.root}」？\n将清除分组、识别缓存和撤销记录，不能撤销此清理；图片和原图备份保持不变。`))return;
  state.historyBusy=true;controls();
  try{
    const result=await api('/api/images/history/'+encodeURIComponent(id),undefined,'DELETE');
    localStorage.removeItem?.('imageOrder:'+entry.root);
    if(result.cleared_current){resetWorkspace();await connectSettings();await refresh({selectMode:true});}
    await loadHistory();toast('目录历史和缓存已清除，图片与备份保持不变');
  }catch(error){toast('清理失败：'+error.message,true);}
  finally{state.historyBusy=false;controls();}
}
$("directoryHistory").addEventListener('click',event=>{
  const remove=event.target.closest('[data-history-delete]');
  if(remove){deleteHistory(remove.dataset.historyDelete);return;}
  const open=event.target.closest('[data-history-open]');
  if(open)switchHistory(open.dataset.historyOpen);
});
async function browseRoot() {
  const button = $("browseRoot");
  button.disabled = true;
  try {
    const result = await api("/api/pick-folder", {
      initial: $("rootPathInput").value,
    });
    if (result.path) $("rootPathInput").value = result.path;
  } catch (error) {
    $("rootError").textContent = error.message;
  } finally {
    button.disabled = false;
  }
}
$("migrationButton").addEventListener("click",()=>{
  if(state.busy||state.loading)return;
  state.migrationPlan=null;$("migrationStart").disabled=true;
  $("migrationSummary").textContent=`源目录：${state.root}`;$("migrationError").textContent="";
  $("migrationRetry").hidden=!(state.job?.kind==="migration"&&["failed","interrupted"].includes(state.job.state));
  $("migrationBrowse").hidden=false;$("nasBrowser").hidden=true;
  $("migrationDialog").showModal();
});
$("migrationTarget").addEventListener("input",()=>{state.migrationPlan=null;$("migrationStart").disabled=true;});
$("saveNasEntry").addEventListener("click",async()=>{
  try{
    const result=await api("/api/images/migration/config",{entry:$("nasEntry").value},"PUT");
    state.nasEntry=result.nas_entry;$("nasEntry").value=state.nasEntry;
    state.nasRequest=(state.nasRequest||0)+1;state.nasFolder=null;
    $("migrationTarget").value=state.nasEntry;state.migrationPlan=null;$("migrationStart").disabled=true;
    $("nasBrowser").hidden=true;$("migrationError").textContent="";toast("NAS 默认入口已保存");
  }catch(error){$("migrationError").textContent=error.message;}
});
async function browseNas(path){
  $("nasBrowser").hidden=false;$("nasFolders").textContent="正在读取 NAS 目录…";
  $("nasSelect").disabled=true;$("nasParent").disabled=true;$("migrationError").textContent="";
  const request=(state.nasRequest||0)+1;state.nasRequest=request;
  try{
    const result=await api("/api/images/migration/folders?path="+encodeURIComponent(path||state.nasEntry||""));
    if(request!==state.nasRequest)return;
    state.nasFolder=result;$("nasCurrent").textContent=result.path;
    $("nasSelect").disabled=!result.selectable;$("nasParent").disabled=!result.parent;
    $("nasFolders").innerHTML=result.folders.length?result.folders.map(folder=>`<button type="button" class="secondary" data-nas-folder="${esc(folder.path)}">📁 ${esc(folder.name)}</button>`).join(""):'<p class="small-note">没有下级文件夹</p>';
  }catch(error){if(request!==state.nasRequest)return;$("nasFolders").textContent="无法读取目录";$("migrationError").textContent=error.message;}
}
$("migrationBrowse").addEventListener("click",()=>browseNas(state.nasEntry));
$("nasFolders").addEventListener("click",event=>{const button=event.target.closest('[data-nas-folder]');if(button)browseNas(button.dataset.nasFolder);});
$("nasParent").addEventListener("click",()=>{if(state.nasFolder?.parent)browseNas(state.nasFolder.parent);});
$("nasSelect").addEventListener("click",()=>{
  if(!state.nasFolder?.selectable)return;
  $("migrationTarget").value=state.nasFolder.path;state.migrationPlan=null;$("migrationStart").disabled=true;$("nasBrowser").hidden=true;
});
$("migrationForm").addEventListener("submit",async event=>{
  event.preventDefault();if(state.busy)return;
  $("migrationPreview").disabled=true;$("migrationStart").disabled=true;$("migrationError").textContent="";
  state.migrationPlan=null;
  try{
    const target=$("migrationTarget").value,root=state.root;
    const result=await api("/api/images/migration/plan",{target});
    if(root!==state.root||target!==$("migrationTarget").value)return;
    state.migrationPlan=result;
    $("migrationSummary").textContent=`${result.root} → ${result.destination}；${result.photos} 张图片，合计 ${result.files} 个文件，${(result.bytes/1024/1024/1024).toFixed(2)} GB（含配套文件，不含 _IMAGE_TOOL）。校验全部成功后移除已迁移的本地原件，并清除源目录旧任务记录；备份保留本地。`;
    $("migrationStart").disabled=false;
  }catch(error){$("migrationError").textContent=error.message;}
  finally{$("migrationPreview").disabled=false;}
});
$("migrationStart").addEventListener("click",async()=>{
  if(state.busy||!state.migrationPlan)return;
  $("migrationStart").disabled=true;
  try{watch(await api(`/api/images/migration/${state.migrationPlan.id}/execute`,{}));$("migrationDialog").close();}
  catch(error){$("migrationError").textContent=error.message;$("migrationStart").disabled=false;}
});
$("migrationRetry").addEventListener("click",async()=>{
  if(state.busy||state.job?.kind!=="migration")return;
  try{watch(await api(`/api/images/migration/jobs/${state.job.id}/retry`,{}));$("migrationDialog").close();}
  catch(error){$("migrationError").textContent=error.message;}
});
async function startScan() {
  if (state.busy || !state.items.length) return;
  setViewMode("similarity");
  try {
    notice("");
    const job = await api("/api/images/scan", {
      path: state.path,
      recursive: $("recursiveInput").checked,
      force: false,
      parameters: {...state.parameters},
    });
    watch(job);
  } catch (error) {
    toast(error.message, true);
  }
}
function drawJob(job) {
  $("taskPanel").hidden = false;
  $("taskPanel").title = job.error || job.current || "";
  $("taskTitle").textContent =
    job.state === "done"
      ? job.kind === "scan"
        ? job.similarity_id ? "相似分组完成" : "旧扫描已完成，请相似分组"
        : job.kind === "migration" ? "迁移已完成" : "文件整理已完成"
      : job.state === "failed"
        ? "任务未完成"
        : job.phase ||
          (job.kind === "scan" ? "正在比较相似画面" : "正在处理文件");
  $("taskCurrent").textContent =
    job.error || job.current || "正在读取图片目录…";
  $("taskCount").textContent = `${job.completed || 0} / ${job.total || "—"}`;
  if(job.kind==="migration"&&job.transferred_bytes)$("taskCount").textContent+=` · ${(job.transferred_bytes/1024/1024).toFixed(0)} MB`;
  if (job.total) {
    $("taskProgress").max = job.total;
    $("taskProgress").value = job.completed || 0;
  } else $("taskProgress").removeAttribute("value");
}
function watch(job) {
  clearTimeout(pollTimer);
  state.job = job;
  state.busy = job.state === "running";
  drawJob(job);
  controls();
  if (state.busy) pollTimer = setTimeout(pollJob, 1000);
}
async function pollJob() {
  if (!state.job) return;
  const id = state.job.id;
  try {
    const job = await api("/api/images/jobs/" + id);
    if (state.job?.id !== id) return;
    watch(job);
    if (job.state !== "running") {
      state.busy = false;
      if(job.kind==="migration"&&job.state==="done"){
        await connectSettings();state.selected.clear();state.galleryLimit=120;state.galleryKey="";state.groupRenderKey="";
      }
      await refreshAfterConfirmation(job);
      if (job.warning) notice(job.warning);
      if (job.state === "failed" || job.state === "interrupted") {
        notice(job.error || "任务已中断", true);
        toast(job.error || "任务已中断", true);
      } else {
        toast(
          job.kind === "scan"
            ? `相似分组完成 · ${job.matched_groups||0} 个多图组`
            : job.kind==="migration"?"迁移完成，已切换到 NAS 目录":"操作完成，可在更多菜单中撤销上次修改",
        );
        if (job.rule_warnings?.length) notice(job.rule_warnings.join("；"),true);
        if (job.errors?.length)
          notice(
            `已记录 ${job.errors.length} 项读取/识别错误。${job.errors[0].path}：${job.errors[0].error}`,
            true,
          );
      }
      await updateUndo();
      await loadHistory();
    }
  } catch (error) {
    $("taskCurrent").textContent = "暂时无法连接，正在重试：" + error.message;
    pollTimer = setTimeout(pollJob, 2500);
  }
}
async function refreshAfterConfirmation(job) {
  if(job.kind!=="organize"||job.state!=="done"||!job.plan_id||!state.items.length)return refresh();
  const generation=++state.request,root=state.root,path=state.path;
  state.loading=true;controls();
  try {
    const data=await api(`/api/images/jobs/${encodeURIComponent(job.id)}/changes`,{paths:state.items.map(item=>item.path)});
    if(generation!==state.request||root!==state.root||path!==state.path)return;
    if(!Array.isArray(data.items)||!Array.isArray(data.removed))throw new Error("结果需重新加载");
    const removed=new Set(data.removed),mapping=data.mapping||{};
    state.items=[...state.items.filter(item=>!removed.has(item.path)),...data.items];
    state.similarity=data.similarity||null;
    const paths=new Set(state.items.map(item=>item.path));
    state.selected=new Set([...state.selected].map(p=>mapping[p]||p).filter(p=>paths.has(p)));
    state.manual=state.manual.map(p=>mapping[p]||p);
    state.galleryKey="";state.groupRenderKey="";
    notice("");render();
  } catch(error) {
    if(generation===state.request&&root===state.root&&path===state.path)await refresh();
  } finally {
    if(generation===state.request){state.loading=false;controls();}
  }
}
async function restoreJob() {
  if (!state.root) return;
  try {
    const data = await api("/api/images/jobs");
    const job = data.jobs[0];
    if (job?.state === "running") watch(job);
    else if(job) {
      state.job=job;
      drawJob(job);
      if(job.state === "interrupted"||job.state === "failed"){
        $("taskTitle").textContent=job.state==="failed"?"上次任务失败（历史记录）":"上次任务已中断（历史记录）";
        $("taskPanel").title="历史任务记录；详情："+(job.error||"未知错误");
      }
    }
  } catch (error) {
    notice(error.message, true);
  }
}
function inspect(path) {
  const item = state.items.find((p) => p.path === path);
  if (!item) return;
  state.inspected = path;
  $("inspectName").textContent = item.name;
  $("inspectPath").textContent = item.path;
  $("inspectImage").alt = item.name;
  $("inspectImage").onerror = () => {
    $("inspectImage").onerror = null;
    $("inspectImage").src = thumb(item);
  };
  $("inspectImage").src = (/\.(heic|heif|tif|tiff)$/i.test(path)||item.format==="HEIF") ? "/api/images/preview?path="+encodeURIComponent(path)+"&v="+encodeURIComponent(item.fingerprint) : "/api/images/file?path=" + encodeURIComponent(path);
  $("downloadImage").href = "/api/images/file?path=" + encodeURIComponent(path);
  $("downloadImage").download = item.name;
  $("inspectMetadata").innerHTML = [
    ["尺寸", `${item.width} × ${item.height}`],
    ["大小", size(item.size)],
    ["格式", item.format || item.name.split(".").pop()],
    ["拍摄时间", date(item.date)],
    ["时间来源", item.date_source],
  ]
    .map(([k, v]) => `<dt>${esc(k)}</dt><dd>${esc(v)}</dd>`)
    .join("");
  const matched=state.similarity?.groups.find(g=>g.paths.includes(path));
  $("inspectTags").textContent=matched?`${matched.name} · ${matched.paths.length} 张 · ${matched.state==="confirmed"?"已确认":"待复核"}`:"尚未相似分组";
  if (!$("inspectDialog").open) $("inspectDialog").showModal();
  controls();
}
function nextImage(step) {
  const items = visibleItems();
  if (!items.length) return;
  const index = items.findIndex((p) => p.path === state.inspected);
  inspect(items[(index + step + items.length) % items.length].path);
}

function fillParameterForm(parameters){
  parameters={...SIMILARITY_DEFAULTS,...parameters};
  if(parameters.grid_size!==4)parameters.block_thresholds=[];
  parameters.grid_size=4;
  $("centerPriorityInput").checked=parameters.center_priority;
  $("edgePriorityInput").checked=parameters.edge_priority;
  $("shiftPriorityInput").checked=parameters.shift_priority;
  $("textPriorityInput").checked=parameters.text_priority;
  $("colorGuardInput").checked=parameters.color_guard;
  $("scalePriorityInput").checked=parameters.scale_priority;
  for(const [key,id,scale] of PARAMETER_FIELDS) $(id).value=key==="group_check"?parameters[key]:String(Math.round(parameters[key]*scale*1000000)/1000000);
  renderBlockThresholds(parameters.grid_size,parameters.block_thresholds,parameters.block_threshold);
  $("similaritySettingsError").textContent="";
}

function renderBlockThresholds(gridSize,overrides=[],initial=SIMILARITY_DEFAULTS.block_threshold){
  $("blockThresholdGrid").style.setProperty("--block-columns",String(gridSize));
  for(let i=0;i<16;i++){
    $("blockThresholdCell"+(i+1)).hidden=i>=gridSize*gridSize;
    const central=i%gridSize>=Math.floor((gridSize-1)/2)&&i%gridSize<=Math.floor(gridSize/2);
    $("blockThresholdLabel"+(i+1)).textContent=`${Math.floor(i/gridSize)+1} 行 ${i%gridSize+1} 列${central?" · 中间":""}`;
    $("blockThreshold"+(i+1)).value=overrides?.[i]??initial;
    $("blockThreshold"+(i+1)).disabled=i>=gridSize*gridSize;
    $("blockThreshold"+(i+1)).required=i<gridSize*gridSize;
  }
}

function updateScanLimitHelp(){
  state.scanLimit=state.parameters.scan_limit||null;
  $("scanLimitHelp").textContent=state.scanLimit?`跳过手动和已确认组后，旧自动结果全部重新分组，另扫描最多 ${state.scanLimit} 张新图片。` : "跳过手动和已确认组，扫描其余全部图片。";
}

function showRules(){ if(state.busy||state.settingsSaving)return;fillParameterForm(state.parameters);$("moreMenu").open=false;$("rulesDialog").showModal(); }


async function saveRules(event){
  event.preventDefault();
  if(state.busy||state.settingsSaving)return;
  const parameters={center_priority:$("centerPriorityInput").checked,edge_priority:$("edgePriorityInput").checked,shift_priority:$("shiftPriorityInput").checked,text_priority:$("textPriorityInput").checked,color_guard:$("colorGuardInput").checked,scale_priority:$("scalePriorityInput").checked};
  for(const [key,id,scale] of PARAMETER_FIELDS){
    const raw=$(id).value;
    parameters[key]=key==="group_check"?raw:(String(raw).trim()===""?NaN:Number(raw)/scale);
  }
  if(parameters.grid_size!==4){
    $("similaritySettingsError").textContent="当前固定使用4×4分块";return;
  }
  const overrides=Array.from({length:parameters.grid_size**2},(_,i)=>{
    const raw=$("blockThreshold"+(i+1)).value;
    return String(raw).trim()===""?NaN:Number(raw);
  });
  parameters.block_thresholds=overrides;
  parameters.block_threshold=state.parameters.block_threshold??SIMILARITY_DEFAULTS.block_threshold; // legacy API compatibility, explicit cells take precedence
  const invalid=PARAMETER_FIELDS.some(([key])=>key!=="group_check"&&!Number.isFinite(parameters[key]));
  const weightSum=parameters.global_weight+parameters.aligned_weight+parameters.coverage_weight;
  const message=invalid?"请填写有效数值":Math.abs(weightSum-1)>1e-6?"三项相似度权重之和必须为 100%":
    parameters.threshold<0||parameters.threshold>1?"相似阈值应在 0～1 之间":
    parameters.block_match_ratio<0||parameters.block_match_ratio>1?"最低匹配比例应在 0～100% 之间":
    parameters.center_block_threshold<0||parameters.center_block_threshold>1?"中间计数块下限应在0～1之间":
    parameters.color_similarity_min<0||parameters.color_similarity_min>1?"颜色复核下限应在0～1之间":
    parameters.edge_threshold<0||parameters.edge_threshold>1?"周边高相似阈值应在 0～1 之间":
    !Number.isInteger(parameters.center_min_matches)||parameters.center_min_matches<1||parameters.center_min_matches>16?"中间命中块数应为1～16的整数":
    parameters.center_priority&&parameters.center_min_matches>parameters.grid_size*(parameters.grid_size%2===0?2:1)?"命中块数不能超过中间列块数":
    parameters.shift_threshold<0||parameters.shift_threshold>1?"偏移阈值应在0～1之间":
    parameters.text_global_threshold<0||parameters.text_global_threshold>1?"文字规则整图阈值应在0～1之间":
    parameters.ocr_bottom_fraction<=0||parameters.ocr_bottom_fraction>1?"文字区域高度应在0～100%之间且大于0":
    parameters.ocr_min_confidence<0||parameters.ocr_min_confidence>1?"文字可信度应在0～100%之间":
    !Number.isInteger(parameters.ocr_min_chars)||parameters.ocr_min_chars<1||parameters.ocr_min_chars>100?"最少字符应为1～100的整数":
    overrides.some(value=>!Number.isFinite(value)||value<0||value>1)?"请为每个分块填写 0～1 之间的独立阈值":
    ["global_weight","aligned_weight","coverage_weight"].some(key=>parameters[key]<0||parameters[key]>1)?"每项权重应在 0～100% 之间":
    parameters.grid_size!==4?"当前固定使用4×4分块":
    !Number.isInteger(parameters.scan_limit)||parameters.scan_limit<0||parameters.scan_limit>10000?"扫描上限应为 0～10000 的整数":
    !Number.isInteger(parameters.candidate_lookback)||parameters.candidate_lookback<0||parameters.candidate_lookback>10000?"候选回看范围应为0～10000的整数":
    !Number.isInteger(parameters.inference_batch)||parameters.inference_batch<1||parameters.inference_batch>8?"推理批量应为 1～8 的整数":
    !["both","head","center"].includes(parameters.group_check)?"请选择有效的组检查方式":"";
  $("similaritySettingsError").textContent=message;
  if(message)return;
  state.settingsSaving=true;$("saveSimilaritySettings").disabled=true;$("resetSimilaritySettings").disabled=true;
  try{
    const result=await api("/api/images/similarity-settings",parameters,"PUT");
    state.parameters={...result.parameters};
    $("rulesDialog").close();$("moreMenu").open=false;
    try{updateScanLimitHelp();}catch(error){console.warn("更新扫描范围提示失败",error);}
    toast("参数已保存，点击相似分组后生效");
  }catch(error){$("similaritySettingsError").textContent=error.message;}
  finally{state.settingsSaving=false;$("saveSimilaritySettings").disabled=false;$("resetSimilaritySettings").disabled=false;}
}
function invalidatePlan() {
  state.planVersion = (state.planVersion || 0) + 1;
  state.plan = null;
  $("confirmPlan").checked = false;
  $("confirmPlan").disabled = true;
  $("executePlan").disabled = true;
  $("planTable").replaceChildren();
  $("planStatus").textContent = "规则已调整，请重新生成预览。";
  $("planOutput").textContent = "";
}
async function showPlan() {
  $("planDialog").classList.remove("group-confirmation");
  $("executePlan").textContent="应用到原图";
  $("planPattern").value="first_seq";
  state.planPaths = state.selected.size
    ? visibleItems()
        .filter((p) => state.selected.has(p.path))
        .map((p) => p.path)
    : visibleItems().map((p) => p.path);
  if (state.selected.size) {
    const missing = [...state.selected].filter(
      (p) => !state.planPaths.includes(p),
    );
    state.planPaths.push(...missing);
  }
  if (!state.planPaths.length) return;
  $("planSort").value =
    $("sortSelect").value === "manual"
      ? "manual"
      : $("sortSelect").value === "resolution"
        ? "resolution"
        : $("sortSelect").value === "name"
          ? "name"
          : "date";
  const selected = state.items.filter((p) => state.planPaths.includes(p.path));
  $("planStart").value =
    selected
      .map((p) => p.date)
      .sort()[0]
      ?.slice(0, 19) || "";
  invalidatePlan();
  $("planStatus").textContent =
    `本次处理 ${state.planPaths.length} 张原图。确认排序方式后生成完整预览。`;
  $("planDialog").showModal();
  await buildPlan();
}
async function buildPlan() {
  const button = $("buildPlan");
  button.disabled = true;
  invalidatePlan();
  const version = state.planVersion;
  $("planStatus").textContent = "正在检查图片与命名冲突…";
  try {
    const plan = await api("/api/images/plans", {
      paths: state.planPaths,
      sort: $("planSort").value,
      pattern: $("planPattern").value,
      write_exif: $("planExif").checked,
      write_mtime: $("planMtime").checked,
      start_time: $("planStart").value || null,
      interval: Number($("planInterval").value),
      start_number: Number($("planNumber").value),
    });
    if (version !== state.planVersion) return;
    state.plan = plan;
    $("planStatus").textContent =
      `${plan.items.length} 张原图 · ${plan.groups} 个分组 · 完整备份约 ${size(plan.bytes)} · 原目录内重命名`;
    $("planTable").innerHTML =
      `<table><thead><tr><th>原文件</th><th>新文件名</th><th>排序时间</th><th>元数据</th></tr></thead><tbody>${plan.items.map((item) => `<tr><td>${esc(item.source)}<small>原时间 ${esc(date(item.old_time))} · ${esc(item.date_source)}</small></td><td>${esc(item.destination)}</td><td>${item.metadata_action === "保留元数据" ? "保持不变" : esc(date(item.sort_time))}</td><td>${esc(item.metadata_action)}</td></tr>`).join("")}</tbody></table>`;
    $("planOutput").textContent =
      `原图完整备份：${state.root.replace(/[\\/]$/, "")}/${plan.backup_directory}。不覆盖已有文件；执行前会再次核对原图。NAS 的拍摄时间排序可能需要重新索引。`;
    $("confirmPlan").disabled = false;
    if ($("planExif").checked && !state.metadata?.ready)
      $("planStatus").textContent +=
        " · 注意：元数据工具未就绪，请先配置 ExifTool 或取消拍摄时间写入";
  } catch (error) {
    $("planStatus").textContent = "预览失败：" + error.message;
    toast(error.message, true);
  } finally {
    button.disabled = false;
  }
}
async function executePlan() {
  if (!state.plan || !$("confirmPlan").checked) return;
  $("executePlan").disabled = true;
  try {
    const job = await api(`/api/images/plans/${state.plan.id}/execute`, {});
    $("planDialog").close();
    watch(job);
  } catch (error) {
    toast(error.message, true);
    $("executePlan").disabled = false;
  }
}

document
  .querySelectorAll("[data-close]")
  .forEach((button) =>
    button.addEventListener("click", () => $(button.dataset.close).close()),
  );
$("chooseRoot").addEventListener("click", rootDialog);
$("emptyChoose").addEventListener("click", rootDialog);
$("rootForm").addEventListener("submit", saveRoot);
$("browseRoot").addEventListener("click", browseRoot);
$("scanButton").addEventListener("click", startScan);
$("rulesButton").addEventListener("click", showRules);
$("rulesForm").addEventListener("submit", saveRules);
$("resetSimilaritySettings").addEventListener("click",()=>fillParameterForm(state.parameterDefaults));
$("refreshButton").addEventListener("click", ()=>refresh({selectMode:true}));
$("loadMore").addEventListener("click", () => {
  state.galleryLimit += 120;
  renderGallery();
  controls();
});
$("recursiveInput").addEventListener("change", () => {
  state.selected.clear();
  refresh();
});
$("previewMode").addEventListener("click",()=>setViewMode("preview"));
$("previewGroupsToggle").addEventListener("change",()=>{
  state.previewGroups=$("previewGroupsToggle").checked;
  state.galleryKey="";state.galleryPaths=[];state.groupRenderKey="";state.groupShown.clear();
  renderGallery();controls();
});
$("similarityMode").addEventListener("click",()=>setViewMode("similarity"));
$("groupedMode").addEventListener("click",()=>setViewMode("grouped"));
$("searchInput").addEventListener("input", () => {
  state.galleryLimit = 120;
  render();
});
$("sortSelect").addEventListener("change", () => {
  state.galleryLimit = 120;
  render();
});
$("orientationFilter").addEventListener("change", render);
$("densityInput").addEventListener("input", render);
$("selectVisible").addEventListener("click", () => {
  const items = visibleItems();
  const all = items.every((p) => state.selected.has(p.path));
  items.forEach((p) =>
    all ? state.selected.delete(p.path) : state.selected.add(p.path),
  );
  render();
});
$("clearSelection").addEventListener("click", () => {
  state.selected.clear();
  render();
});
$("previousImage").addEventListener("click", () => nextImage(-1));
$("nextImage").addEventListener("click", () => nextImage(1));
$("inspectDialog").addEventListener("keydown", (event) => {
  if (event.target.matches("select,input")) return;
  if (event.key === "ArrowLeft") nextImage(-1);
  if (event.key === "ArrowRight") nextImage(1);
});
$("organizeButton").addEventListener("click", mergeSelected);
$("buildPlan").addEventListener("click", buildPlan);
$("executePlan").addEventListener("click", executePlan);
$("confirmPlan").addEventListener(
  "change",
  () =>
    ($("executePlan").disabled =
      !state.plan || !$("confirmPlan").checked || state.busy),
);
for (const id of [
  "planSort",
  "planPattern",
  "planStart",
  "planInterval",
  "planNumber",
  "planExif",
  "planMtime",
])
  $(id).addEventListener("change", invalidatePlan);
(async () => {
  try {
    await connectSettings();
    await refresh({selectMode:true});
    await restoreJob();
    await updateUndo();
    await loadHistory();
    checkEngine();
  } catch (error) {
    notice(error.message, true);
  }
})();

async function updateUndo() {
  if(!state.root){state.undoPlan=null;controls();return;}
  try{const data=await api("/api/images/plans");state.undoPlan=data.plans.find(p=>["done","partial","interrupted"].includes(p.state)&&p.applied_count>0)||null;}
  catch{state.undoPlan=null;}
  controls();
}
async function undoLast() {
  if(state.busy||!state.undoPlan)return;
  if(!confirm(`恢复上次修改的 ${state.undoPlan.applied_count} 张原图的文件名、元数据与时间？`))return;
  try{watch(await api(`/api/images/plans/${state.undoPlan.id}/undo`,{}));$("moreMenu").open=false;}
  catch(error){toast(error.message,true);}
}
$("undoButton").addEventListener("click",undoLast);


// Observe the existing load control; keep it clickable as a fallback.
if(typeof IntersectionObserver!=="undefined"){
  const nextBatch=new IntersectionObserver(entries=>{
    if(entries.some(e=>e.isIntersecting)&&!state.loading&&!$("loadMore").hidden){
      state.galleryLimit+=120;renderGallery();controls();
    }
  },{rootMargin:"400px 0px"});
  nextBatch.observe($("loadMore"));
}

function photoMarkup(item){
 return `<article class="photo-card ${state.selected.has(item.path)?"selected":""}" data-path="${esc(item.path)}"><input class="check-image" type="checkbox" ${state.selected.has(item.path)?"checked":""} aria-label="选择 ${esc(item.name)}"><button class="photo-image" title="${esc(item.path)}"><img src="${thumb(item)}" alt="${esc(item.name)}" loading="lazy" decoding="async"></button><span class="photo-name" title="${esc(item.name)}">${esc(item.name)}</span></article>`;
}
function renderSimilarityGroups(){
 const items=visibleItems(), allowed=new Map(items.map(p=>[p.path,p]));
 const groups=state.similarity.groups.map(g=>({...g,shown:g.paths.filter(p=>allowed.has(p))})).filter(g=>g.shown.length);
 const grouped=new Set(state.similarity.groups.flatMap(g=>g.paths));
 const unscanned=items.filter(p=>!grouped.has(p.path));
 if(unscanned.length&&state.mode!=="grouped")groups.push({id:"unscanned",name:"未分组图片",state:"unscanned",shown:unscanned.map(p=>p.path),paths:unscanned.map(p=>p.path)});
 const count=groups.reduce((n,g)=>n+g.shown.length,0);
 $("visibleCount").textContent=`${items.length} 张`;
 $("recognitionSummary").hidden=false;
 $("recognitionSummary").textContent=state.mode==="grouped"?`${groups.length} 个已分组 · ${count} 张图片`:`${groups.filter(g=>g.paths.length>1&&g.state!=="unscanned").length} 个多图组 · ${groups.filter(g=>g.paths.length===1&&g.state!=="unscanned").length} 张单图`;
 $("loadMore").hidden=state.mode==="grouped"||count<=state.galleryLimit;
 $("loadMore").textContent=`继续加载（剩余 ${Math.max(0,count-state.galleryLimit)} 张）`;
 const key=JSON.stringify([state.mode,state.similarity.id,groups.map(g=>[g.id,g.state,g.shown.map(p=>[p,allowed.get(p).fingerprint])])]);
 if(!state.groupRenderKey){$("gallery").innerHTML="";state.groupShown.clear();}
 state.groupRenderKey=key;state.galleryKey="";state.galleryPaths=[];
 $("gallery").classList.add("similarity-results");
 if(!groups.length){$("gallery").innerHTML="";state.groupShown.clear();$("gallery").innerHTML=`<p class="filter-empty">${state.mode==="grouped"?"暂无符合条件的分组。":"暂无待复核分组。"}</p>`;return;}
 $("gallery").querySelectorAll('.filter-empty').forEach(node=>node.remove());
 let budget=state.mode==="grouped"?count:state.galleryLimit;
 let plannedBudget=budget;const planned=new Set();
 for(const group of groups){if(plannedBudget<=0)break;planned.add(group.id);plannedBudget-=Math.min(group.shown.length,plannedBudget);}
 $("gallery").querySelectorAll('.similarity-group').forEach(section=>{
  if(!planned.has(section.dataset.groupId)){state.groupShown.delete(section.dataset.groupId);section.remove();}
 });
 const displayed=new Set();let previousSection=null;
 for(const group of groups){
  if(budget<=0)break;
  const paths=group.shown.slice(0,budget);budget-=paths.length;
  let section=$("gallery").querySelector(`[data-group-id="${group.id}"]`);
  const header=JSON.stringify([state.mode,group.name,group.state,group.method,group.paths.length]);
  const stamps=paths.map(path=>[path,allowed.get(path).fingerprint]);
  if(section&&(section._groupHeader!==header||!section._groupPaths?.every((entry,index)=>stamps[index]?.[0]===entry[0]&&stamps[index]?.[1]===entry[1]))){
   section.remove();section=null;state.groupShown.delete(group.id);
  }
  if(!section){
   const locked=group.state!=="proposed";
   const label=group.state==="confirmed"?"已确认":group.state==="stale"?"文件已变化，请重新分组":group.state==="unscanned"?"点击相似分组":group.paths.length===1?"单张图片":group.method==="manual"?"手动合组 · 待确认":group.method==="creation_time"?"旧创建时间分组 · 请重新扫描":group.method==="time"?"旧时间分组 · 请重新扫描":"待确认相似组";
   $("gallery").insertAdjacentHTML("beforeend",`<section class="similarity-group" data-group-id="${group.id}"><header><div><strong>${esc(group.name)}</strong><span>${group.paths.length} 张 · ${label}</span></div><div class="group-actions"><button class="secondary" data-select-group="${group.id}">组全选</button>${state.mode!=="grouped"||group.state==="unscanned"?"":`<button class="secondary" data-review-group="${group.id}" data-locked="${locked}" ${locked?"disabled":""}>${group.state==="confirmed"?"已确认":`确认整组 ${group.paths.length} 张`}</button>`}</div></header><div class="group-photos"></div></section>`);
   section=$("gallery").querySelector(`[data-group-id="${group.id}"]`);
   section.querySelector("[data-select-group]").addEventListener("click",()=>selectGroup(group.id));
   section.querySelector("[data-review-group]")?.addEventListener("click",()=>reviewGroup(group.id));
  }
  const previous=state.groupShown.get(group.id)||0;
  section.querySelector(".group-photos").insertAdjacentHTML("beforeend",paths.slice(previous).map(p=>photoMarkup(allowed.get(p))).join(""));
  state.groupShown.set(group.id,paths.length);
  section._groupHeader=header;section._groupPaths=stamps;
  displayed.add(group.id);
  const next=previousSection?previousSection.nextElementSibling:$("gallery").firstElementChild;
  if(section!==next)$("gallery").insertBefore(section,next);
  previousSection=section;
 }
 $("gallery").querySelectorAll('.similarity-group').forEach(section=>{
  if(!displayed.has(section.dataset.groupId)){state.groupShown.delete(section.dataset.groupId);section.remove();}
 });
 bindPhotoCards();controls();
}
function displayGroupPlan(plan){
 state.plan=plan;state.planPaths=plan.items.map(p=>p.source);
 $("planStatus").textContent=`确认这 ${plan.items.length} 张为一组：${plan.items[0]?.group}。保留 ${plan.items.length-(plan.renamed_count??plan.items.length)} 张原名，改名 ${plan.renamed_count??plan.items.length} 张；排序时间按下表写入。`;
 $("planTable").innerHTML=`<table><thead><tr><th>原文件</th><th>新文件名</th><th>排序时间</th><th>元数据</th></tr></thead><tbody>${plan.items.map(p=>`<tr><td>${esc(p.source)}</td><td>${esc(p.destination)}</td><td>${esc(date(p.sort_time))}</td><td>${esc(p.metadata_action)}</td></tr>`).join("")}</tbody></table>`;
 $("planOutput").textContent=`完整原图备份：${plan.backup_directory}；可在更多菜单撤销。保留单图及已有数字编号文件名，无编号规律的组使用首图名加序号；拍摄时间索引可能需要刷新。`;
 $("confirmPlan").disabled=false;$("confirmPlan").checked=true;
 $("executePlan").disabled=false;$("executePlan").textContent="确认并整理整组";
}
async function reviewGroup(id){
 if(state.busy||state.loading||state.mode!=="grouped")return;
 state.busy=true;controls();
 try{
  const plan=await api(`/api/images/groups/${state.similarity.id}/${id}/plan`,{});
  const job=await api(`/api/images/plans/${plan.id}/execute`,{});
  watch(job);
 }catch(error){state.busy=false;controls();toast("整组整理失败："+error.message,true);}
}

function selectedConfirmableGroups(){
 return (state.similarity?.groups||[]).filter(group=>isListedGroup(group)&&group.state==="proposed"&&group.paths.length&&group.paths.every(path=>state.selected.has(path)));
}

function allConfirmableGroups(){
 if(state.mode!=="grouped")return [];
 const visible=new Set(visibleItems().map(item=>item.path));
 return (state.similarity?.groups||[]).filter(group=>isListedGroup(group)&&group.paths.some(path=>visible.has(path)));
}

async function submitGroupConfirmation(groups){
 if(state.busy||state.loading||state.mode!=="grouped")return;
 if(!groups.length)return;
 state.busy=true;controls();
 try{watch(await api("/api/images/groups/confirm",{scan_id:state.similarity.id,group_ids:groups.map(group=>group.id)}));}
 catch(error){state.busy=false;controls();toast("批量确认失败："+error.message,true);}
}
function confirmSelectedGroups(){return submitGroupConfirmation(selectedConfirmableGroups());}
function confirmAllGroups(){return submitGroupConfirmation(allConfirmableGroups());}
$("batchConfirmButton").addEventListener("click",confirmSelectedGroups);
$("confirmAllGroupsButton").addEventListener("click",confirmAllGroups);

async function mergeSelected(){
 if(state.busy||state.loading||state.selected.size<2)return;
 const root=state.root,mode=state.mode,position=captureMergePosition();
 state.busy=true;controls();
 try{
  const result=await api("/api/images/groups/merge",{paths:[...state.selected],scan_id:state.similarity?.id||null});
  if(state.root!==root)return;
  state.selected.clear();
  if(Array.isArray(result.groups)){
   state.similarity=result;updateScanScope();state.mergePreviewPatch=true;
   try{render();}finally{state.mergePreviewPatch=false;}
  }else await refresh();
  if(state.mode===mode)restoreMergePosition(position);
  toast("已手动合为一组，可到「已分组」确认或批量确认");
 }catch(error){toast(error.message,true);}
 finally{state.busy=false;controls();}
}
function captureMergePosition(){
 if(typeof window==='undefined')return null;
 const cards=[...$("gallery").querySelectorAll('.photo-card')];
 const card=cards.find(card=>!state.selected.has(card.dataset.path)&&card.getBoundingClientRect().bottom>0&&card.getBoundingClientRect().top<window.innerHeight);
 return {path:card?.dataset.path,top:card?.getBoundingClientRect().top,x:window.scrollX,y:window.scrollY};
}
function restoreMergePosition(position){
 if(!position||typeof window==='undefined')return;
 const card=[...$("gallery").querySelectorAll('.photo-card')].find(card=>card.dataset.path===position.path);
 window.scrollTo({left:position.x,top:card?window.scrollY+card.getBoundingClientRect().top-position.top:position.y,behavior:'instant'});
}

let selectionDrag=null,suppressSelectionClick=0;
function selectionStart(event){
 if(event.button!==0||event.pointerType==="touch"||state.busy||state.loading)return;
 if(event.target.closest("input,select,header")||event.target.closest("button:not(.photo-image)"))return;
 selectionDrag={id:event.pointerId,x:event.pageX,y:event.pageY,original:new Set(state.selected),base:new Set(state.selected),active:false,box:null};
}
function selectionMove(event){
 const drag=selectionDrag;if(!drag||drag.id!==event.pointerId)return;
 if(!drag.active&&Math.hypot(event.pageX-drag.x,event.pageY-drag.y)<5)return;
 event.preventDefault();
 if(!drag.active){drag.active=true;drag.box=document.createElement("div");drag.box.className="selection-rectangle";document.body.appendChild(drag.box);$("gallery").setPointerCapture(event.pointerId);}
 const left=Math.min(drag.x,event.pageX),top=Math.min(drag.y,event.pageY),right=Math.max(drag.x,event.pageX),bottom=Math.max(drag.y,event.pageY);
 Object.assign(drag.box.style,{left:left+"px",top:top+"px",width:(right-left)+"px",height:(bottom-top)+"px"});
 const chosen=new Set(drag.base);
 $("gallery").querySelectorAll(".photo-card").forEach(card=>{
  const r=card.getBoundingClientRect();
  if(r.right+window.scrollX>left&&r.left+window.scrollX<right&&r.bottom+window.scrollY>top&&r.top+window.scrollY<bottom)chosen.add(card.dataset.path);
 });
 state.selected=chosen;controls();
}
function selectionEnd(event,cancel=false){
 const drag=selectionDrag;if(!drag||(event.pointerId!==undefined&&drag.id!==event.pointerId))return;
 if(drag.active){event.preventDefault();suppressSelectionClick=Date.now()+300;drag.box.remove();if($("gallery").hasPointerCapture(drag.id))$("gallery").releasePointerCapture(drag.id);}
 if(cancel)state.selected=drag.original;
 selectionDrag=null;controls();
}
$("gallery").addEventListener("pointerdown",selectionStart);
$("gallery").addEventListener("pointermove",selectionMove);
$("gallery").addEventListener("pointerup",event=>selectionEnd(event));
$("gallery").addEventListener("pointercancel",event=>selectionEnd(event,true));
$("gallery").addEventListener("keydown",event=>{if(event.key==="Escape")selectionEnd(event,true);});
$("gallery").addEventListener("click",event=>{if(Date.now()<suppressSelectionClick){event.preventDefault();event.stopPropagation();}},true);
async function deleteSelected(){
 if(state.busy||state.loading||!state.selected.size)return;
 state.trashSelection=state.items.filter(p=>state.selected.has(p.path)).map(p=>({path:p.path,fingerprint:p.fingerprint}));
 state.trashRoot=state.root;
 await trashSelected();
}
async function trashSelected(){
 if(state.busy||state.loading||!state.trashSelection?.length)return;
 if(state.trashRoot!==state.root){toast("目录已变化，请重新选择图片",true);return;}
 state.busy=true;state.deleting=true;controls();
 try{
  const outcome=await api("/api/images/trash",{items:state.trashSelection});
  const removed=new Set(outcome.deleted_paths||[]),position=captureMergePosition();
  removed.forEach(path=>state.selected.delete(path));
  state.trashSelection=[];
  if(removed.size){
   state.items=state.items.filter(item=>!removed.has(item.path));
   state.manual=state.manual.filter(path=>!removed.has(path));
   if(Object.prototype.hasOwnProperty.call(outcome,'similarity'))state.similarity=outcome.similarity;
   else if(state.similarity)state.similarity={...state.similarity,groups:state.similarity.groups.map(group=>{
    const paths=group.paths.filter(path=>!removed.has(path));
    if(!paths.length)return null;
    const first=paths.includes(group.first)?group.first:paths[0];
    return {...group,paths,first,name:removed.has(group.first)?first.split('/').pop().replace(/\.[^.]+$/,''):group.name,
      fingerprints:Object.fromEntries(Object.entries(group.fingerprints||{}).filter(([path])=>!removed.has(path)))};
   }).filter(Boolean)};
   state.mergePreviewPatch=true;
   try{updateScanScope();render();}finally{state.mergePreviewPatch=false;}
   restoreMergePosition(position);
  }
  toast(`已移入回收站 ${outcome.deleted} 张${outcome.errors.length?`，${outcome.errors.length} 张失败，已保留勾选`:""}`,Boolean(outcome.errors.length));
  if(outcome.errors.length)notice(outcome.errors[0].path+"："+outcome.errors[0].error,true);
 }catch(error){toast(error.message,true);}
 finally{state.busy=false;state.deleting=false;controls();}
}
$("trashButton").addEventListener("click",deleteSelected);

$("noticeDismiss").addEventListener("click",()=>notice(""));
