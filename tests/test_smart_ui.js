// Run: node tests/test_smart_ui.js
const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');
const source = fs.readFileSync('static/app.js', 'utf8');
function fn(name) {
  const start = source.search(new RegExp(`(?:async )?function ${name}\\(`));
  assert.ok(start >= 0, name);
  return source.slice(start, source.indexOf('\n}', start) + 2);
}
const elements = new Map();
function element(id) {
  if (!elements.has(id)) elements.set(id, {value: '', hidden: false, innerHTML: '', textContent: '',
    querySelectorAll: () => [], querySelector: () => ({textContent: ''}), closest: () => ({}), showModal() {}});
  return elements.get(id);
}
const saved = new Map();
const requests = [];
let failB = true;
const context = vm.createContext({console, $, JSON, Map, Set, Number, Math, crypto: {randomUUID: () => 'test'},
  localStorage: {getItem: k => saved.get(k), setItem: (k, v) => saved.set(k, v)},
  api: async (url, req) => {
    const body = req?.body ? JSON.parse(req.body) : {};
    requests.push({url, method: req?.method, body});
    if (url === '/api/tags' && req.method === 'POST') {
      if (body.path === 'b.mp4' && failB) throw new Error('test failure');
      return {tags: [{name: body.name, source: body.source, meta: {label_id: body.label_id}}]};
    }
    return {tags: []};
  },
  toast() {}, loadVocabulary: async () => {}, currentOp: () => 'cut',
});
function $(id) { return element(id); }
vm.runInContext(`
let state = {root: 'root-a', directoryFiles: Array(60), files: [], selectedFile: null};
let scanItems = [], scanMeta = {page:1, pages:1, total:0, page_size:20};
let dismissedSuggestions = new Set(), scanResultsRoot = null;
let recognitionRunning = false, tagMutationBusy = false;
let pendingRecognitionPage = null, smartTagActive = false, tagPreview = null;
let vocabEditingId = null, vocabReferences = [], vocabLabels = [];
const AI_TASKS = [], SRC_MARKS = {vision:['视','视觉']};
`, context);
for (const name of ['persistScanResults', 'ensureScanResultsRoot', 'mergeScanResults', 'pendingScanSuggestions',
  'getPageSize', 'selectRecognitionPage', 'renderPageSelect', 'syncScanControls', 'setScanTask',
  'renderScanResults', 'clearScanResults', 'writeSuggestion', 'acceptAllScanSuggestions', 'removeScanLabel',
  'syncVocabFields', 'openVocabDialog', 'finishRecognition']) vm.runInContext(fn(name), context);
context.esc = s => String(s);
element('scanPageSize').value = '20';
function run(code) { return vm.runInContext(code, context); }
const item = path => ({path, name:path, tags:[], suggestions:[{name:'AAA', label_id:'aaa', source:'auto', confidence:.9, meta:{rule:'vision'}}]});

(async () => {
  context.pageA = item('a.mp4'); context.pageB = item('b.mp4');
  run('ensureScanResultsRoot(); mergeScanResults([pageA]); selectRecognitionPage(2);');
  assert.equal(run('scanItems.length'), 1, 'page changes retain results');
  run('mergeScanResults([pageB]);');
  assert.equal(run('scanItems.length'), 2, 'pages accumulate by file path');
  run('recognitionRunning=true; renderScanResults();');
  assert.match(element('scanResults').innerHTML, /smart-tag-pill" disabled/);
  run('finishRecognition();');
  assert.doesNotMatch(element('scanResults').innerHTML, /smart-tag-pill" disabled/, 'individual controls re-enable when recognition finishes');
  await run('acceptAllScanSuggestions()');
  assert.equal(run('pendingScanSuggestions().length'), 1, 'partial batch failure remains retryable');
  assert.equal(run('scanItems[0].tags[0].name'), 'AAA');
  failB = false;
  await run('acceptAllScanSuggestions()');
  assert.equal(requests.filter(r => r.method === 'POST' && r.body.path === 'a.mp4').length, 1, 'no duplicate adoption');
  assert.equal(run('pendingScanSuggestions().length'), 0);
  await run('removeScanLabel("a.mp4", "AAA")');
  assert.equal(run('scanItems[0].tags.length'), 0);
  assert.equal(run('scanItems[0].suggestions.length'), 0);
  assert.ok(requests.some(r => r.method === 'DELETE' && r.body.path === 'a.mp4'));
  context.freshA = item('a.mp4');
  run('mergeScanResults([freshA]);');
  assert.equal(run('scanItems[0].suggestions.length'), 0, 'dismissed suggestions stay excluded on rescan');
  context.pageC = item('c.mp4');
  run('mergeScanResults([pageC]);');
  await run('removeScanLabel("c.mp4", "AAA")');
  assert.ok(requests.some(r => r.url.includes('/feedback?accepted=false') && r.body.path === 'c.mp4'));
  run('state.root="root-b"; ensureScanResultsRoot();');
  assert.equal(run('scanItems.length'), 0, 'root isolation');
  run('state.root="root-a"; ensureScanResultsRoot();');
  assert.equal(run('scanItems.length'), 3, 'persisted results restored');
  assert.equal(run('dismissedSuggestions.size'), 2);
  run('clearScanResults();');
  assert.equal(run('scanItems.length'), 0);
  assert.equal(run('dismissedSuggestions.size'), 0);
  assert.equal(requests.filter(r => r.method === 'DELETE').length, 1, 'clear results does not delete saved tags');
  run('state.selectedFile={path:"ref.mp4"};');
  element('player').duration = 10; element('player').currentTime = 2;
  run('openVocabDialog();');
  assert.equal(element('vocabRule').value, 'semantic');
  assert.equal(element('vocabThreshold').value, .25);
  assert.equal(requests.some(r => r.url.includes('references')), false, 'unified labels require no reference picture');
  console.log('Smart UI behavior checks passed');
})().catch(error => { console.error(error); process.exitCode = 1; });
