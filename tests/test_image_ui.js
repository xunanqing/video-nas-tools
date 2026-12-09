// Smoke-test the complete independent UI startup with strict DOM IDs.
const assert = require("node:assert/strict"),
  fs = require("node:fs"),
  vm = require("node:vm");
const html = fs.readFileSync("static/images.html", "utf8"),
  source = fs.readFileSync("static/images.js", "utf8");
const nodes = new Map(
  [...html.matchAll(/id="([^"]+)"/g)].map((m) => [
    m[1],
    {
      value: "",
      checked: false,
      hidden: false,
      disabled: false,
      innerHTML: "",
      textContent: "",
      dataset: {},
      style: { setProperty() {} },
      classList: { toggle() {},add(){},remove(){} },
      addEventListener(event,handler) {(this.listeners??={})[event]=handler;},
      insertAdjacentHTML(position,html){this.innerHTML+=html;},
      querySelectorAll() {
        return [];
      },
      querySelector() {
        return { textContent: "" };
      },
      setAttribute() {},
      removeAttribute() {},
      replaceChildren() {},
      showModal() {
        this.open = true;
      },
      close() {
        this.open = false;
      },
      focus() {},
    },
  ]),
);
for (const [id, value] of [
  ["sortSelect", "date"],
  ["planSort", "date"],
  ["planPattern", "first_seq"],
  ["planInterval", "60"],
  ["planNumber", "1"],
  ["densityInput", "4"],
])
  nodes.get(id).value = value;
nodes.get("recursiveInput").checked = true;
let intersect;
const calls = [],
  timers = [];
const items = [
  {
    path: "img10.jpg",
    name: "img10.jpg",
    width: 100,
    height: 50,
    date: "2024-01-02T03:04:05",
    date_source: "EXIF 拍摄时间",
    size: 1000,
    group: "nature",
    tags: [],
    analyzed: true,
    fingerprint: "x",
  },
  {
    path: "img2.jpg",
    name: "img2.jpg",
    width: 50,
    height: 100,
    date: "2024-01-03T03:04:05",
    date_source: "文件修改时间",
    size: 1000,
    group: "unclassified",
    tags: [],
    analyzed: false,
    fingerprint: "y",
  },
];
const rules = [
  { id: "nature", name: "自然风景", prompts: ["landscape"], keywords: [] },
];
const ctx = vm.createContext({
  console,
  IntersectionObserver:class {constructor(callback){intersect=callback;}observe(){}},
  URLSearchParams,
  Set,
  Map,
  Date,
  JSON,
  Number,
  Math,
  encodeURIComponent,
  crypto: { randomUUID: () => "one" },
  document: {
    getElementById(id) {
      assert.ok(nodes.has(id), "Missing actual DOM ID: " + id);
      return nodes.get(id);
    },
    querySelectorAll() {
      return [];
    },
  },
  localStorage: { getItem: () => null, setItem() {} },
  setTimeout: (fn) => {
    timers.push(fn);
    return timers.length;
  },
  clearTimeout() {},
  confirm: () => true,
  fetch: async (url, options) => {
    calls.push({ url, options });
    let data =
      url === "/api/images/settings"
        ? {
            root: "photos",
            configured: true,
            rules,
            native_folder_picker: false,
          }
        : url.startsWith("/api/images/library")
          ? { items, folders: [], rules, errors: [], truncated: false, similarity:{id:"confirmed-start",groups:[{id:"confirmed",name:"confirmed",paths:items.map(item=>item.path),state:"confirmed"}]} }
          : url === "/api/images/jobs"
            ? { jobs: [] }
            : url === "/api/images/engine"
              ? { ready: true, reason: "ready" }
              : { id: "job", state: "running", kind: "scan" };
    return { ok: true, json: async () => data };
  },
});
(async () => {
  vm.runInContext(source, ctx);
  await new Promise(setImmediate);
  await new Promise(setImmediate);
  assert.equal(vm.runInContext('state.previewGroups',ctx),true);
  // Early lightweight DOM checks exercise the optional flat preview.
  vm.runInContext('state.previewGroups=false',ctx);
  assert.equal(nodes.get("visibleCount").textContent, "2 张");
  assert.ok(
    calls.every((c) => c.options.method === "GET"),
    "Opening the image tool must never start scanning or write files",
  );
  assert.equal(vm.runInContext("visibleItems()[0].name", ctx), "img10.jpg", "Default follows capture date");
  nodes.get("sortSelect").value="name";
  assert.equal(vm.runInContext("visibleItems()[0].name", ctx), "img2.jpg");
  for(const id of ["groupNavigation","historyBoard","totalMetric","selectionBar"]) assert.ok(!nodes.has(id));
  vm.runInContext('state.items[0].path="sample.HEIC";inspect("sample.HEIC")', ctx);
  assert.match(nodes.get("inspectImage").src,/^\/api\/images\/preview\?/);
  assert.match(nodes.get("downloadImage").href,/^\/api\/images\/file\?/);
  vm.runInContext('state.items[0].path="img10.jpg"',ctx);
  nodes.get("searchInput").value = "img10";
  vm.runInContext("render()", ctx);
  assert.match(nodes.get("visibleCount").textContent, /1 \/ 2/);
  nodes.get("searchInput").value = "";
  vm.runInContext('state.selected.add("img2.jpg"); render()', ctx);
  assert.equal(nodes.get("selectionCount").hidden, false);
  assert.equal(nodes.get("recognitionSummary").textContent,"预览模式");
  const savedItems=vm.runInContext("state.items",ctx);
  ctx.startSimilarity=vm.runInContext("state.similarity",ctx);
  ctx.manyItems=Array.from({length:300},(_,i)=>({...items[0],path:`photo${i}.jpg`,name:`photo${i}.jpg`}));
  vm.runInContext('state.items=manyItems;state.similarity={id:"many",groups:[{id:"many",name:"many",paths:manyItems.map(item=>item.path),state:"confirmed"}]};state.galleryLimit=120;render()',ctx);
  intersect([{isIntersecting:true}]);
  assert.equal(vm.runInContext("state.galleryLimit",ctx),240);
  vm.runInContext("state.loading=true;controls()",ctx);
  assert.equal(nodes.get("libraryLoading").hidden,false);
  intersect([{isIntersecting:true}]);
  assert.equal(vm.runInContext("state.galleryLimit",ctx),240,"Do not append while directory is loading");
  ctx.savedItems=savedItems;
  vm.runInContext("state.items=savedItems;state.similarity=startSimilarity;state.loading=false;render();drawJob({state:'done',kind:'scan',completed:2,total:2,similarity_id:'group-scan'})",ctx);
  assert.equal(nodes.get("taskPanel").hidden,false,"Completion stays visible");
  assert.equal(nodes.get("taskTitle").textContent,"相似分组完成");
  vm.runInContext('state.plan={id:"preview"};invalidatePlan()', ctx);
  assert.equal(nodes.get("executePlan").disabled, true);
  vm.runInContext('state.similarity=null',ctx);
  await vm.runInContext("startScan()", ctx);
  assert.equal(calls.at(-1).options.method, "POST");
  assert.equal(calls.at(-1).url, "/api/images/scan");
  assert.equal(JSON.parse(calls.at(-1).options.body).parameters.threshold,.50);
  assert.equal(JSON.parse(calls.at(-1).options.body).parameters.grid_size,4);
  assert.ok(!("time_window" in JSON.parse(calls.at(-1).options.body)));
  assert.ok(!nodes.has("timeWindowInput"));
  assert.ok(!nodes.has("timeBasisInput"));
  assert.equal(vm.runInContext("state.busy", ctx), true);
  assert.equal(nodes.get("scanButton").disabled, true);
  vm.runInContext('state.busy=false;state.mode="preview";state.planPaths=["img2.jpg"]', ctx);
  let finishPreview;
  ctx.fetch = () =>
    new Promise((resolve) => {
      finishPreview = resolve;
    });
  const pendingPreview = vm.runInContext("buildPlan()", ctx);
  vm.runInContext("invalidatePlan()", ctx);
  finishPreview({
    ok: true,
    json: async () => ({ id: "outdated", items: [], groups: 0, bytes: 0 }),
  });
  await pendingPreview;
  assert.equal(
    vm.runInContext("state.plan", ctx),
    null,
    "An outdated async preview must never become executable",
  );
  assert.equal(nodes.get("executePlan").disabled, true);
  const pendingLibrary=vm.runInContext("refresh()",ctx);
  assert.equal(nodes.get("libraryLoading").hidden,false,"Directory request shows loading immediately");
  assert.equal(nodes.get("emptyState").hidden,true,"Loading never pretends the directory is empty");
  finishPreview({ok:true,json:async()=>({items,folders:[],rules,errors:[],truncated:false})});
  await pendingLibrary;
  assert.equal(nodes.get("libraryLoading").hidden,true);
  assert.equal(nodes.get("recognitionSummary").textContent,"预览模式");
  const sections=new Map(),gallery=nodes.get("gallery");
  let galleryClears=0;
  const movedSections=[];
  Object.defineProperty(gallery,'firstElementChild',{get(){return [...sections.values()][0]||null;}});
  gallery.querySelectorAll=selector=>selector==='.similarity-group'?[...sections.values()]:[];
  gallery.insertBefore=(section,next)=>{
    movedSections.push(section.dataset.groupId);
    const entries=[...sections.entries()].filter(([,value])=>value!==section);
    const index=next?entries.findIndex(([,value])=>value===next):entries.length;
    entries.splice(index<0?entries.length:index,0,[section.dataset.groupId,section]);
    sections.clear();entries.forEach(([key,value])=>sections.set(key,value));
  };
  Object.defineProperty(gallery,"innerHTML",{get(){return "";},set(value){if(!value){galleryClears++;sections.clear();}}});
  gallery.insertAdjacentHTML=(where,markup)=>{
    const id=markup.match(/data-group-id="([^"]+)"/)[1];
    const deck={html:"",insertAdjacentHTML(where,html){this.html+=html;}};
    const section={markup,deck,dataset:{groupId:id},remove(){sections.delete(id);},querySelector(selector){return selector===".group-photos"?deck:{addEventListener(){}};}};
    Object.defineProperty(section,'nextElementSibling',{get(){const values=[...sections.values()];return values[values.indexOf(section)+1]||null;}});
    sections.set(id,section);
  };
  gallery.querySelector=selector=>sections.get(selector.match(/data-group-id="([^"]+)"/)[1])||null;
  vm.runInContext('state.previewGroups=true',ctx);
  vm.runInContext('state.mode="similarity";state.similarity={id:"scan",groups:[{id:"pair",name:"img10",paths:["img10.jpg","img2.jpg"],state:"proposed"}]};state.galleryLimit=1;render()',ctx);
  assert.equal(sections.size,1);
  assert.doesNotMatch(sections.get("pair").markup,/data-review-group|确认整组/);
  assert.equal((sections.get("pair").deck.html.match(/<article/g)||[]).length,1);
  vm.runInContext("state.galleryLimit=2;render()",ctx);
  assert.equal(sections.size,1,"Appending photos preserves group containers");
  assert.equal((sections.get("pair").deck.html.match(/<article/g)||[]).length,2);
  vm.runInContext("render()",ctx);
  assert.equal((sections.get("pair").deck.html.match(/<article/g)||[]).length,2,"Repeated result rendering does not duplicate photos");
  assert.match(nodes.get("recognitionSummary").textContent,/1 个多图组/);
  let modeRequests=0;
  ctx.fetch=async()=>{modeRequests++;throw new Error("Mode switches must not fetch or scan");};
  vm.runInContext('state.selected.add("img10.jpg");setViewMode("preview")',ctx);
  assert.equal(vm.runInContext("state.mode",ctx),"preview");
  assert.equal(nodes.get("recognitionSummary").hidden,false);
  assert.ok(sections.has('pair'),'Preview preserves existing groups');
  vm.runInContext('setViewMode("similarity")',ctx);
  assert.equal(sections.size,1);
  assert.equal(vm.runInContext('state.selected.has("img10.jpg")',ctx),true,"Selection survives switching modes");
  assert.equal(modeRequests,0,"Switching modes never submits a scan or reloads the library");
  ctx.priorSimilarity=vm.runInContext("state.similarity",ctx);
  vm.runInContext('state.similarity={id:"reviewed-only",groups:[{id:"human",name:"human",paths:["img10.jpg"],state:"proposed",method:"manual"}]};setViewMode("grouped")',ctx);
  assert.deepEqual(Array.from(vm.runInContext("visibleItems().map(item=>item.path)",ctx)),["img10.jpg"]);
  assert.ok(!vm.runInContext('state.groupRenderKey.includes("unscanned")',ctx));
  vm.runInContext('setViewMode("similarity")',ctx);
  assert.equal(vm.runInContext("visibleItems().length",ctx),2,"Similarity retains manually grouped photos");
  assert.doesNotMatch(sections.get("human").markup,/data-review-group/);
  vm.runInContext('state.similarity.groups[0].state="confirmed";setViewMode("grouped")',ctx);
  assert.equal(vm.runInContext("visibleItems().length",ctx),0,'Confirmed groups leave grouped mode');
  vm.runInContext('setViewMode("similarity")',ctx);
  assert.equal(vm.runInContext('visibleItems().length',ctx),1,'Similarity mode also excludes confirmed group members');
  vm.runInContext('setViewMode("preview")',ctx);
  assert.equal(vm.runInContext('visibleItems().length',ctx),2,'Preview includes grouped and ungrouped photos');
  assert.ok(sections.has('human'),'Confirmed groups remain visible for regrouping');
  assert.ok(sections.has('unscanned'),'Ungrouped photos remain visible');
  assert.doesNotMatch(sections.get('human').markup,/data-review-group/);
  assert.equal((sections.get('human').deck.html.match(/<article/g)||[]).length,1);
  assert.equal((sections.get('unscanned').deck.html.match(/<article/g)||[]).length,1,'Each preview photo is rendered once');
  vm.runInContext('state.selected.clear();selectGroup("human");selectGroup("unscanned")',ctx);
  assert.equal(vm.runInContext('state.selected.size',ctx),2,'Confirmed and ungrouped photos can be selected together for regrouping');
  assert.equal(nodes.get('organizeButton').disabled,false);
  vm.runInContext('state.selected.clear()',ctx);
  assert.equal(modeRequests,0);
  ctx.savedReviewItems=vm.runInContext('state.items',ctx);
  ctx.autoViewItems=[...items,{...items[0],path:'extra.jpg',name:'extra.jpg'},{...items[0],path:'unscanned.jpg',name:'unscanned.jpg'}];
  vm.runInContext('state.items=autoViewItems;state.similarity={id:"automatic",groups:[{id:"auto",name:"auto",paths:["img10.jpg","img2.jpg"],state:"proposed",method:"similarity"},{id:"single",name:"single",paths:["extra.jpg"],state:"proposed",method:"similarity"}]};setViewMode("preview");setViewMode("grouped");state.selected=new Set(["img10.jpg","img2.jpg"]);controls()',ctx);
  assert.equal(vm.runInContext('visibleItems().length',ctx),3,'Automatic singleton and multi-image groups appear; unscanned files do not');
  assert.match(sections.get('single').markup,/data-review-group/);
  assert.deepEqual(Array.from(vm.runInContext('allConfirmableGroups().map(group=>group.id)',ctx)),['auto','single']);
  assert.deepEqual(Array.from(vm.runInContext('selectedConfirmableGroups().map(group=>group.id)',ctx)),['auto']);
  vm.runInContext('state.selected.add("extra.jpg")',ctx);
  assert.deepEqual(Array.from(vm.runInContext('selectedConfirmableGroups().map(group=>group.id)',ctx)),['auto','single']);
  vm.runInContext('state.selected.delete("extra.jpg")',ctx);
  nodes.get('searchInput').value='img10';
  assert.equal(vm.runInContext('allConfirmableGroups()[0].paths.length',ctx),2,'Confirm-all keeps entire groups when a search shows only one member');
  nodes.get('searchInput').value='no-match';
  assert.equal(vm.runInContext('allConfirmableGroups().length',ctx),0,'Confirm-all follows the current list filters');
  nodes.get('searchInput').value='';
  assert.equal(nodes.get('batchConfirmButton').disabled,false);
  assert.ok(html.indexOf('id="similarityMode"')<html.indexOf('id="groupedMode"')&&html.indexOf('id="groupedMode"')<html.indexOf('id="previewMode"'));
  ctx.allGroupedItems=Array.from({length:150},(_,i)=>({...items[0],path:`grouped${i}.jpg`,name:`grouped${i}.jpg`}));
  vm.runInContext('state.items=allGroupedItems;state.similarity={id:"all-grouped",groups:[{id:"all-grouped",name:"all-grouped",paths:allGroupedItems.map(item=>item.path),state:"proposed",method:"similarity"}]};state.galleryLimit=1;state.groupRenderKey="";state.groupShown.clear();render()',ctx);
  assert.equal((sections.get('all-grouped').deck.html.match(/<article/g)||[]).length,150,'Grouped mode renders every member without pagination');
  assert.equal(nodes.get('loadMore').hidden,true);
  vm.runInContext('state.items=savedReviewItems;state.selected.clear()',ctx);
  vm.runInContext('state.similarity=priorSimilarity;setViewMode("similarity")',ctx);
  for(const id of ["goRoot","goParent","folderNavigation","scopeName"])assert.ok(!nodes.has(id));
  assert.ok(nodes.has("previewMode")&&nodes.has("similarityMode")&&nodes.has("groupedMode"));
  ctx.previewPlan={id:"group-plan",items:[{source:"img10.jpg",destination:"img10_00001.jpg",group:"img10",sort_time:"2024-01-02T03:04:05",metadata_action:"拍摄时间 / 标题 / 标签"}],backup_directory:"_IMAGE_TOOL/backups/test"};
  const directCalls=[];
  ctx.fetch=async(url,options)=>{directCalls.push(url);return {ok:true,json:async()=>url.endsWith("/execute")?{id:"direct-job",state:"running",kind:"organize"}:ctx.previewPlan};};
  nodes.get("planDialog").open=false;
  await vm.runInContext('reviewGroup("pair")',ctx);
  assert.equal(directCalls.length,0,"No confirmation is allowed from similarity mode");
  vm.runInContext('state.similarity.groups[0].method="manual";setViewMode("grouped")',ctx);
  await vm.runInContext('reviewGroup("pair")',ctx);
  assert.deepEqual(directCalls,["/api/images/groups/scan/pair/plan","/api/images/plans/group-plan/execute"]);
  assert.equal(nodes.get("planDialog").open,false,"Group confirmation executes directly without a second dialog");
  assert.equal(vm.runInContext("state.busy",ctx),true);
  vm.runInContext('state.busy=false;state.loading=false;state.selected=new Set(["img10.jpg","img2.jpg"])',ctx);
  let mergeBody;
  ctx.fetch=async(url,options)=>{
    if(url==="/api/images/groups/merge")mergeBody=JSON.parse(options.body);
    assert.equal(url,"/api/images/groups/merge",'A merge must not request the entire library again');
    return {ok:true,json:async()=>({id:"merged",skipped_count:null,pending_count:null,remaining_count:null,scan_limit:200,scanned_count:2,available_count:2,time_window:60,time_basis:"created",groups:[{id:"manual",name:"img10",paths:["img10.jpg","img2.jpg"],state:"proposed",method:"manual"}]})};
  };
  await vm.runInContext("mergeSelected()",ctx);
  assert.deepEqual(mergeBody.paths,["img10.jpg","img2.jpg"]);
  assert.equal(mergeBody.scan_id,"scan");
  assert.equal(vm.runInContext("state.selected.size",ctx),0);
  assert.equal(vm.runInContext("state.similarity.id",ctx),"merged");
  assert.equal(vm.runInContext("visibleItems().length",ctx),2,"Manual groups remain visible");
  vm.runInContext('setViewMode("grouped")',ctx);
  assert.equal(vm.runInContext("visibleItems().length",ctx),2);
  assert.ok(!vm.runInContext('state.groupRenderKey.includes("unscanned")',ctx));
  assert.match(sections.get("manual").markup,/手动合组/);
  assert.match(sections.get("manual").markup,/data-review-group/);
  vm.runInContext('state.selected=new Set(["img10.jpg"]);controls()',ctx);
  assert.equal(nodes.get("batchConfirmButton").disabled,true,"Partial group selection cannot rename unselected files");
  let batchRequest;
  ctx.fetch=async(url,options)=>{batchRequest={url,body:JSON.parse(options.body)};return {ok:true,json:async()=>({id:"batch",kind:"organize",state:"running"})};};
  vm.runInContext('state.selected.add("img2.jpg");controls()',ctx);
  assert.equal(nodes.get("batchConfirmButton").disabled,false);
  await vm.runInContext('confirmSelectedGroups()',ctx);
  assert.equal(batchRequest.url,"/api/images/groups/confirm");
  assert.deepEqual(batchRequest.body.group_ids,["manual"]);
  assert.equal(batchRequest.body.scan_id,"merged");
  vm.runInContext('state.busy=false;state.selected.clear();controls()',ctx);
  assert.equal(nodes.get('batchConfirmButton').disabled,true);
  assert.equal(nodes.get('confirmAllGroupsButton').disabled,false,'Confirm all does not require selection');
  await vm.runInContext('confirmAllGroups()',ctx);
  assert.deepEqual(batchRequest.body.group_ids,['manual']);
  assert.equal(batchRequest.body.scan_id,'merged');
  assert.equal(vm.runInContext('state.busy',ctx),true);
  vm.runInContext('state.busy=false;state.similarity.groups[0].state="confirmed";controls()',ctx);
  assert.equal(nodes.get('confirmAllGroupsButton').disabled,true,'Confirmed groups never enter confirm-all');
  vm.runInContext('state.similarity.groups[0].state="proposed";setViewMode("similarity")',ctx);
  assert.equal(nodes.get('confirmAllGroupsButton').hidden,true);
  vm.runInContext('setViewMode("grouped")',ctx);
  assert.match(nodes.get("scanScope").textContent,/上限 200/);
  assert.doesNotMatch(nodes.get("scanScope").textContent,/null|undefined/);
  assert.doesNotMatch(nodes.get("scanScope").textContent,/60 秒内/);
  const settingsCalls=[];
  ctx.fetch=async(url,options)=>{settingsCalls.push({url,options});return {ok:true,json:async()=>({parameters:JSON.parse(options.body)})};};
  vm.runInContext('$("moreMenu").open=true;showRules()',ctx);
  assert.equal(nodes.get('moreMenu').open,false,'Opening settings collapses the underlying menu');
  assert.equal(nodes.get("globalWeightInput").value,"55");
  assert.ok(!nodes.has("blockThresholdInput"),"No shared threshold control remains");
  assert.equal(nodes.get("blockThreshold1").value,.25);
  assert.equal(nodes.get("blockThresholdCell9").hidden,false);
  assert.equal(nodes.get("blockThresholdCell16").hidden,false,'All sixteen blocks are always available');
  assert.match(html,/<input id="gridSizeInput" type="hidden" value="4"/);
  assert.doesNotMatch(html,/<option value="[23]">[23]×[23]/);
  assert.ok(html.indexOf('分组规则')<html.indexOf('参数调整'));
  assert.ok(!nodes.has('loadGrid4Trial'),'Production settings contain no experiment preset');
  assert.doesNotMatch(source,/function loadGrid4Trial/);
  vm.runInContext('fillParameterForm(state.parameters)',ctx);
  nodes.get("thresholdInput").value="0.9";
  nodes.get("gridSizeInput").value="4";
  nodes.get("scanLimitInput").value="50";
  nodes.get("inferenceBatchInput").value="4";
  nodes.get("groupCheckInput").value="center";
  vm.runInContext('renderBlockThresholds(4)',ctx);
  nodes.get("blockThreshold8").value="0.45";
  nodes.get("centerPriorityInput").checked=true;
  nodes.get("centerMinMatchesInput").value="3";
  nodes.get("edgePriorityInput").checked=true;
  nodes.get("edgeThresholdInput").value="0.95";
  nodes.get("scalePriorityInput").checked=true;
  nodes.get("scaleThresholdInput").value="0.80";
  nodes.get("scaleGlobalMinInput").value="0.50";
  nodes.get("scaleMinGainInput").value="0.10";
  await vm.runInContext("saveRules({preventDefault(){}})",ctx);
  assert.equal(vm.runInContext("state.parameters.center_priority",ctx),true);
  assert.equal(vm.runInContext("state.parameters.center_min_matches",ctx),3);
  assert.equal(vm.runInContext("state.parameters.edge_priority",ctx),true);
  assert.equal(vm.runInContext("state.parameters.edge_threshold",ctx),.95);
  assert.equal(vm.runInContext("state.parameters.scale_priority",ctx),true);
  assert.equal(vm.runInContext("state.parameters.scale_threshold",ctx),.80);
  assert.equal(vm.runInContext("state.parameters.scale_global_min",ctx),.50);
  assert.equal(vm.runInContext("state.parameters.scale_min_gain",ctx),.10);
  assert.equal(vm.runInContext("state.parameters.threshold",ctx),.9);
  assert.equal(vm.runInContext("state.parameters.grid_size",ctx),4);
  assert.equal(vm.runInContext("state.scanLimit",ctx),50);
  assert.equal(settingsCalls.length,1,"Saving parameters must not scan");
  assert.equal(settingsCalls[0].url,"/api/images/similarity-settings");
  assert.equal(settingsCalls[0].options.method,"PUT");
  assert.equal(JSON.parse(settingsCalls[0].options.body).global_weight,.55);
  assert.equal(JSON.parse(settingsCalls[0].options.body).block_thresholds.length,16);
  assert.equal(JSON.parse(settingsCalls[0].options.body).block_thresholds[7],.45);
  assert.equal(JSON.parse(settingsCalls[0].options.body).block_thresholds[0],.25);
  assert.equal(JSON.parse(settingsCalls[0].options.body).block_match_ratio,.55);
  assert.equal(JSON.parse(settingsCalls[0].options.body).candidate_lookback,20);
  assert.equal(nodes.get("rulesDialog").open,false);
  assert.equal(nodes.get('moreMenu').open,false,'Saving settings leaves no underlying menu open');
  vm.runInContext("showRules();fillParameterForm(state.parameterDefaults)",ctx);
  assert.equal(nodes.get("gridSizeInput").value,"4");
  assert.equal(vm.runInContext("state.parameters.grid_size",ctx),4,"Reset edits form until explicitly saved");
  assert.equal(nodes.get("blockThreshold8").value,.25);
  nodes.get("blockThreshold8").value="1.1";
  await vm.runInContext("saveRules({preventDefault(){}})",ctx);
  assert.equal(settingsCalls.length,1);
  assert.match(nodes.get("similaritySettingsError").textContent,/独立阈值/);
  nodes.get("blockThreshold8").value="";
  await vm.runInContext("saveRules({preventDefault(){}})",ctx);
  assert.equal(settingsCalls.length,1,"Every active region needs an explicit threshold");
  nodes.get("blockThreshold8").value="0.25";
  nodes.get("globalWeightInput").value="80";
  await vm.runInContext("saveRules({preventDefault(){}})",ctx);
  assert.equal(settingsCalls.length,1);
  assert.match(nodes.get("similaritySettingsError").textContent,/100%/);
  assert.equal(nodes.get("rulesDialog").open,true);
  vm.runInContext("fillParameterForm(state.parameterDefaults)",ctx);
  ctx.fetch=async()=>({ok:false,json:async()=>({detail:"服务忙"})});
  await vm.runInContext("saveRules({preventDefault(){}})",ctx);
  assert.equal(vm.runInContext("state.parameters.grid_size",ctx),4,"Failed save keeps previous parameters");
  assert.equal(nodes.get("rulesDialog").open,true);
  assert.equal(nodes.get("similaritySettingsError").textContent,"服务忙");
  assert.equal(nodes.get("saveSimilaritySettings").disabled,false);
  const makeCard=(path,left)=>{
    const listeners={},input={checked:false,addEventListener(){}},button={setAttribute(){}},image={addEventListener(){},complete:true,naturalWidth:50};
    return {dataset:{path},classList:{toggle(){},add(){}},querySelector(s){return s==="input"?input:s==="img"?image:button;},addEventListener(name,fn){listeners[name]=fn;},getBoundingClientRect(){return {left,right:left+100,top:0,bottom:100};},listeners,input};
  };
  const cards=[makeCard("img10.jpg",0),makeCard("img2.jpg",120)];
  gallery.querySelectorAll=selector=>selector===".photo-card"?cards:[];
  gallery.setPointerCapture=()=>{};gallery.hasPointerCapture=()=>true;gallery.releasePointerCapture=()=>{};
  ctx.window={scrollX:0,scrollY:0};
  ctx.document.createElement=()=>({style:{},remove(){}});ctx.document.body={appendChild(){}};
  vm.runInContext('state.selected.clear();state.busy=false;state.loading=false;bindPhotoCards()',ctx);
  nodes.get("inspectDialog").open=false;
  cards[0].listeners.click({target:{closest(){return null;}}});
  assert.equal(vm.runInContext('state.selected.has("img10.jpg")',ctx),true);
  assert.equal(nodes.get("inspectDialog").open,false,"Click selects without opening a preview");
  vm.runInContext('state.similarity.groups[0].state="confirmed";selectGroup("manual")',ctx);
  assert.equal(nodes.get("batchConfirmButton").disabled,true,"Already confirmed groups never enter batch confirmation");
  assert.equal(vm.runInContext("state.selected.size",ctx),2,"Confirmed groups remain selectable");
  assert.equal(cards[1].input.checked,true);
  vm.runInContext('selectGroup("manual")',ctx);
  assert.equal(vm.runInContext("state.selected.size",ctx),0);
  ctx.startEvent={button:0,pointerType:"mouse",pointerId:1,pageX:1,pageY:1,target:{closest(){return null;}}};
  ctx.moveEvent={pointerId:1,pageX:221,pageY:101,preventDefault(){}};
  vm.runInContext("selectionStart(startEvent);selectionMove(moveEvent);selectionEnd(moveEvent)",ctx);
  assert.equal(vm.runInContext("state.selected.size",ctx),2,"Rectangle selects all intersecting photos");
  cards[0].listeners.click({target:{closest(){return null;}}});
  assert.equal(vm.runInContext("state.selected.size",ctx),2,"The synthetic click after a drag must not toggle a photo");
  vm.runInContext('state.selected.clear()',ctx);
  ctx.firstRect={pointerId:1,pageX:100,pageY:101,preventDefault(){}};
  vm.runInContext('selectionStart(startEvent);selectionMove(firstRect);selectionEnd(firstRect)',ctx);
  assert.equal(vm.runInContext('state.selected.has("img10.jpg")',ctx),true);
  assert.equal(vm.runInContext('state.selected.size',ctx),1);
  ctx.secondStart={...ctx.startEvent,pageX:121};
  vm.runInContext('selectionStart(secondStart);selectionMove(moveEvent);selectionEnd(moveEvent)',ctx);
  assert.equal(vm.runInContext('state.selected.size',ctx),2,"A second rectangle adds to the first without modifier keys");
  vm.runInContext('selectionStart(secondStart);selectionMove(moveEvent);selectionEnd(moveEvent)',ctx);
  assert.equal(vm.runInContext('state.selected.size',ctx),2,"Repeated rectangles do not deselect or duplicate photos");

  vm.runInContext('state.selected=new Set(["img2.jpg"]);selectionStart(startEvent);selectionMove(moveEvent);selectionEnd(moveEvent,true)',ctx);
  assert.equal(vm.runInContext('state.selected.size',ctx),1,"Cancel restores the original selection");
  vm.runInContext('state.selected=new Set(["img10.jpg","img2.jpg"])',ctx);
  assert.ok(!nodes.has("trashDialog"),"Deletion must not open an extra confirmation dialog");
  let deletion;
  ctx.fetch=async(url,options)=>{
    if(url==="/api/images/trash")deletion=JSON.parse(options.body);
    assert.equal(url,'/api/images/trash','Deletion must not reload the full library');
    return {ok:true,json:async()=>({deleted:1,deleted_paths:["img10.jpg"],errors:[{path:"img2.jpg",error:"in use"}],similarity:{id:'after-delete',groups:[{id:'manual',name:'img2',first:'img2.jpg',paths:['img2.jpg'],state:'proposed',method:'manual'}]}})};
  };
  vm.runInContext('state.galleryLimit=360',ctx);
  await vm.runInContext("deleteSelected()",ctx);
  assert.equal(deletion.items.length,2);
  assert.equal(deletion.items[0].fingerprint,"x");
  assert.equal(vm.runInContext('state.selected.has("img2.jpg")',ctx),true,"Failed deletion remains selected");
  assert.equal(vm.runInContext('state.selected.has("img10.jpg")',ctx),false);
  assert.equal(vm.runInContext('state.galleryLimit',ctx),360,'Deletion retains loaded pages');
  assert.equal(vm.runInContext('state.items.some(item=>item.path==="img10.jpg")',ctx),false);
  assert.equal(nodes.get('trashButton').textContent,'删除所选');
  let fullRefreshes=0;
  ctx.fetch=async(url)=>{
    if(url.startsWith('/api/images/library'))fullRefreshes++;
    return {ok:true,json:async()=>url.endsWith('/changes')?{removed:['img10.jpg'],mapping:{'img10.jpg':'renamed.jpg'},items:[{...items[0],path:'renamed.jpg',name:'renamed.jpg',fingerprint:'new'}],similarity:{id:'delta',groups:[{id:'done',name:'done',state:'confirmed',paths:['renamed.jpg']}]}}:{plans:[]}};
  };
  ctx.itemsForDelta=items;
  vm.runInContext('state.items=itemsForDelta;state.selected=new Set(["img10.jpg"]);state.manual=["img10.jpg","img2.jpg"]',ctx);
  await vm.runInContext('refreshAfterConfirmation({id:"delta-job",kind:"organize",state:"done",plan_id:"plan"})',ctx);
  assert.equal(fullRefreshes,0,'Successful confirmation updates changed files without a full directory request');
  assert.equal(vm.runInContext('state.items.some(p=>p.path==="img2.jpg")',ctx),true,'Unchanged photos remain in the list');
  assert.equal(vm.runInContext('state.items.some(p=>p.path==="img10.jpg")',ctx),false);
  assert.equal(vm.runInContext('state.selected.has("renamed.jpg")',ctx),true,'Selection follows renamed paths');
  assert.equal(vm.runInContext('state.manual[0]',ctx),'renamed.jpg');
  assert.equal(vm.runInContext('state.loading',ctx),false);
  ctx.fetch=async(url)=>{
    if(url.startsWith('/api/images/library'))fullRefreshes++;
    return {ok:true,json:async()=>url.endsWith('/changes')?{}:{items,folders:[],rules,errors:[],truncated:false}};
  };
  await vm.runInContext('refreshAfterConfirmation({id:"old-job",kind:"organize",state:"done",plan_id:"old-plan"})',ctx);
  assert.equal(fullRefreshes,1,'Incompatible incremental results fall back to full refresh');
  vm.runInContext('notice("")',ctx);
  ctx.fetch=async()=>({ok:true,json:async()=>({jobs:[{id:"old",state:"failed",kind:"organize",completed:0,total:7,error:"old JPG/MOV error"}]})});
  await vm.runInContext("restoreJob()",ctx);
  assert.equal(nodes.get("notice").hidden,true,"Restoring an old failure must not display it as a fresh error");
  assert.match(nodes.get("taskTitle").textContent,/历史记录/);
  assert.match(nodes.get("taskPanel").title,/old JPG/);
  ctx.fetch=async(url)=>({ok:true,json:async()=>url.includes("/jobs/")?{id:"latest",state:"failed",kind:"organize",completed:0,total:1,error:"current failure"}:url.startsWith("/api/images/library")?{items:[items[1]],folders:[],rules,errors:[],truncated:false}:{plans:[]}});
  vm.runInContext('state.job={id:"latest"};state.busy=true',ctx);
  await vm.runInContext("pollJob()",ctx);
  assert.equal(nodes.get("notice").hidden,false,"A fresh task failure remains visible after refreshing the library");
  assert.equal(nodes.get("noticeText").textContent,"current failure");
  assert.ok(nodes.has("noticeDismiss"));
  ctx.autoModeItems=items;
  let proposed=true;
  ctx.fetch=async()=>({ok:true,json:async()=>({items,folders:[],rules,errors:[],truncated:false,
    similarity:{id:'auto-mode',groups:[{id:'group',state:proposed?'proposed':'confirmed',method:'similarity',paths:items.map(p=>p.path)}]}})});
  await vm.runInContext('refresh({selectMode:true})',ctx);
  assert.equal(vm.runInContext('state.mode',ctx),'similarity','Reload prefers available pending similarity results');
  proposed=false;
  await vm.runInContext('refresh({selectMode:true})',ctx);
  assert.equal(vm.runInContext('state.mode',ctx),'preview','Confirmed-only results default to preview');
  ctx.fetch=async()=>({ok:true,json:async()=>({items,folders:[],rules,errors:[],truncated:false,
    similarity:{id:'partly-scanned',groups:[{id:'done',state:'confirmed',paths:[items[0].path]}]}})});
  await vm.runInContext('refresh({selectMode:true})',ctx);
  assert.equal(vm.runInContext('state.mode',ctx),'similarity','Unscanned photos shown in similarity mode also count as content');
  let currentRoot='photos-a';let historyRows=[{id:'a',root:'photos-a',name:'A',available:true,scanned:200},{id:'b',root:'photos-b',name:'B',available:true,scanned:300}];
  const historyCalls=[],removedStorage=[];
  ctx.localStorage.removeItem=key=>removedStorage.push(key);
  ctx.fetch=async(url,options)=>{
    historyCalls.push({url,options});let data;
    if(url==='/api/images/settings'){
      if(options.method==='POST')currentRoot=JSON.parse(options.body).root;
      data={root:currentRoot,configured:Boolean(currentRoot),rules};
    }else if(url==='/api/images/history')data={directories:historyRows.map(r=>({...r,active:r.root===currentRoot}))};
    else if(url.startsWith('/api/images/history/')){
      const entry=historyRows.find(r=>url.endsWith('/'+r.id));const cleared=entry.root===currentRoot;
      historyRows=historyRows.filter(r=>r.id!==entry.id);if(cleared)currentRoot='';
      data={deleted:true,root:entry.root,cleared_current:cleared};
    }else if(url.startsWith('/api/images/library'))data={items,folders:[],rules,errors:[],truncated:false,similarity:{id:'history-result',groups:[{id:'pending',state:'proposed',method:'manual',paths:items.map(p=>p.path)}]}};
    else if(url==='/api/images/jobs')data={jobs:[]};
    else data={plans:[]};
    return {ok:true,json:async()=>data};
  };
  vm.runInContext('state.busy=false;state.loading=false;state.historyBusy=false',ctx);
  await vm.runInContext('loadHistory()',ctx);
  assert.match(nodes.get('directoryHistory').innerHTML,/photos-b/);
  await vm.runInContext('switchHistory("b")',ctx);
  assert.equal(vm.runInContext('state.root',ctx),'photos-b');
  assert.equal(vm.runInContext('state.mode',ctx),'similarity');
  await vm.runInContext('deleteHistory("a")',ctx);
  assert.equal(vm.runInContext('state.root',ctx),'photos-b','Deleting another history keeps the active directory');
  await vm.runInContext('deleteHistory("b")',ctx);
  assert.equal(vm.runInContext('state.root',ctx),'');
  assert.equal(vm.runInContext('state.items.length',ctx),0);
  assert.equal(vm.runInContext('state.history.length',ctx),0);
  assert.ok(removedStorage.includes('imageOrder:photos-b'));
  assert.ok(historyCalls.every(call=>!call.url.includes('/scan')&&!call.url.includes('/execute')&&!call.url.includes('/trash')),'History actions never scan, confirm, or delete photos');
  ctx.mergeManyItems=Array.from({length:400},(_,i)=>({...items[0],path:`photo${i}.jpg`,name:`photo${i}.jpg`}));
  ctx.mergeManyGroups=ctx.mergeManyItems.map((p,i)=>({id:`g${i}`,name:p.name,paths:[p.path],state:'proposed',method:'similarity'}));
  let anchorTop=100;const restoredPositions=[];
  const anchorCard={dataset:{path:'photo10.jpg',bound:'true'},classList:{toggle(){}},querySelector(selector){return selector==='input'?{}:{setAttribute(){}};},getBoundingClientRect(){return {top:anchorTop,bottom:anchorTop+100};}};
  gallery.querySelectorAll=selector=>selector==='.similarity-group'?[...sections.values()]:selector==='.photo-card'?[anchorCard]:[];
  ctx.window={scrollX:0,scrollY:900,innerHeight:800,scrollTo(position){restoredPositions.push(position);}};
  vm.runInContext('state.root="photos";state.items=mergeManyItems;state.similarity={id:"before-merge",groups:mergeManyGroups};state.mode="similarity";state.galleryLimit=360;state.groupRenderKey="";state.selected=new Set(["photo350.jpg","photo351.jpg"]);render()',ctx);
  const unaffectedSection=sections.get('g10'),clearCount=galleryClears,moveCount=movedSections.length;
  const mergeRequests=[];
  ctx.fetch=async(url,options)=>{
    mergeRequests.push(url);assert.equal(url,'/api/images/groups/merge');anchorTop=140;
    const groups=[...ctx.mergeManyGroups.slice(0,350),{id:'joined',name:'joined',paths:['photo350.jpg','photo351.jpg'],state:'proposed',method:'manual'},...ctx.mergeManyGroups.slice(352)];
    return {ok:true,json:async()=>({id:'after-merge',groups})};
  };
  await vm.runInContext('mergeSelected()',ctx);
  assert.equal(vm.runInContext('state.galleryLimit',ctx),360,'Merge keeps all loaded pages');
  assert.equal(vm.runInContext('state.items.length',ctx),400,'Merge reuses existing photo metadata');
  assert.equal(galleryClears,clearCount,'Merge never clears the whole gallery');
  assert.equal(sections.get('g10'),unaffectedSection,'Unaffected group nodes and thumbnails are reused');
  assert.deepEqual(movedSections.slice(moveCount),['joined'],'Only the new merged section is inserted; unrelated groups are not moved');
  assert.ok(!sections.has('g350')&&!sections.has('g351')&&sections.has('joined'));
  assert.deepEqual([...sections.keys()].slice(348,353),['g348','g349','joined','g352','g353'],'Merged group retains chronological position');
  assert.deepEqual(mergeRequests,['/api/images/groups/merge']);
  assert.equal(restoredPositions.at(-1).top,940,'Viewport compensates for the changed group height');
  vm.runInContext('state.selected=new Set(["photo352.jpg","photo353.jpg"])',ctx);
  ctx.fetch=async()=>{throw new Error('merge failed');};
  await vm.runInContext('mergeSelected()',ctx);
  assert.equal(vm.runInContext('state.selected.size',ctx),2,'A failed merge retains the selection');
  assert.equal(vm.runInContext('state.galleryLimit',ctx),360);
  assert.equal(sections.get('g10'),unaffectedSection);
  const migrationCalls=[];
  vm.runInContext('state.busy=false;state.loading=false;state.nativePicker=true',ctx);
  ctx.fetch=async(url,options)=>{
    migrationCalls.push(url);
    if(url==='/api/images/migration/plan')return {ok:true,json:async()=>({id:'move-plan',root:'source',destination:'nas/photos',photos:2,files:4,bytes:1024})};
    return {ok:true,json:async()=>({id:'move-job',kind:'migration',state:'running',destination:'nas/photos'})};
  };
  nodes.get('migrationButton').listeners.click();
  assert.equal(nodes.get('migrationDialog').open,true);
  assert.equal(migrationCalls.length,0,'Opening migration settings never moves files');
  nodes.get('migrationTarget').value='nas';
  await nodes.get('migrationForm').listeners.submit({preventDefault(){}});
  assert.deepEqual(migrationCalls,['/api/images/migration/plan']);
  assert.equal(nodes.get('migrationStart').disabled,false);
  assert.match(nodes.get('migrationSummary').textContent,/nas\/photos/);
  nodes.get('migrationTarget').listeners.input();
  assert.equal(nodes.get('migrationStart').disabled,true,'Changing destination invalidates preview');
  await nodes.get('migrationForm').listeners.submit({preventDefault(){}});
  await nodes.get('migrationStart').listeners.click();
  assert.equal(migrationCalls.at(-1),'/api/images/migration/move-plan/execute');
  assert.equal(nodes.get('migrationDialog').open,false);
  assert.equal(vm.runInContext('state.busy',ctx),true);
  vm.runInContext('state.busy=false;state.job={id:"move-job",kind:"migration",state:"interrupted"}',ctx);
  nodes.get('migrationButton').listeners.click();
  assert.equal(nodes.get('migrationRetry').hidden,false);
  await nodes.get('migrationRetry').listeners.click();
  assert.equal(migrationCalls.at(-1),'/api/images/migration/jobs/move-job/retry');
  ctx.nasServer=String.raw`\\192.168.101.31`;
  const nasCalls=[];
  ctx.fetch=async(url,options)=>{
    nasCalls.push(url);
    if(url.endsWith('/config'))return {ok:true,json:async()=>({nas_entry:ctx.nasServer})};
    return {ok:true,json:async()=>({path:ctx.nasServer,parent:null,selectable:false,folders:[{name:'photos',path:ctx.nasServer+'\\photos'}]})};
  };
  vm.runInContext('state.busy=false',ctx);nodes.get('nasEntry').value=ctx.nasServer;
  await nodes.get('saveNasEntry').listeners.click();
  assert.equal(nodes.get('migrationTarget').value,ctx.nasServer);
  await nodes.get('migrationBrowse').listeners.click();
  assert.equal(nasCalls.at(-1),'/api/images/migration/folders?path='+encodeURIComponent(ctx.nasServer));
  assert.equal(nodes.get('nasSelect').disabled,true,'A server is an entry, not a selectable destination folder');
  assert.match(nodes.get('nasFolders').innerHTML,/photos/);
  assert.ok(nasCalls.every(url=>!url.includes('pick-folder')),'NAS browsing never falls back to local folder picker');
  vm.runInContext('state.nasFolder={path:nasServer+"\\\\photos",selectable:true}',ctx);
  nodes.get('nasSelect').listeners.click();
  assert.equal(nodes.get('migrationTarget').value,ctx.nasServer+'\\photos');
  console.log(
    "IMAGE_TOOL startup, natural ordering, filtering, selection and explicit-scan checks passed",
  );
})().catch((e) => {
  console.error(e);
  process.exitCode = 1;
});
