const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');
const source = fs.readFileSync('static/app.js', 'utf8');
function fn(name) {
  const start = source.search(new RegExp(`(?:async )?function ${name}\\(`));
  assert.ok(start >= 0);
  return source.slice(start, source.indexOf('\n}', start) + 2);
}
function page(server) {
  const elements = new Map();
  const calls = [];
  const timers = [];
  const context = vm.createContext({
    console, Set, fmtTime: seconds => `${Math.floor(seconds)}秒`, state: {root:'root', currentDir:''},
    $: id => {
      if (!elements.has(id)) elements.set(id, {disabled:false, textContent:'', checked:true, removeAttribute(name) {delete this[name];}});
      return elements.get(id);
    },
    api: async (url, req) => {calls.push({url, req}); return server();},
    setTimeout: callback => {timers.push(callback); return timers.length;}, clearTimeout() {},
    updateDedupSelection() {}, renderDedupResults: () => 1,
  });
  vm.runInContext(`let dedupPollTimer=null, dedupStatusRequest=0, dedupFolder={root:'root',path:''}, dedupReview=null; const dedupChecked=new Set(); function resetDedupResults(){dedupReview=null;dedupChecked.clear();}`,context);
  for (const name of ['renderDedupProgress','applyDedupStatus','scheduleDedupRestore','restoreDedup','startDedup']) vm.runInContext(fn(name),context);
  return {context, calls, timers, el:id=>context.$(id), run:code=>vm.runInContext(code,context)};
}
(async () => {
  let job = {status:'running',root:'root',path:'sub',started_at:Date.now()/1000-12,progress:{phase:'frames',completed:2,total:5,current:'sub/a.mp4'}};
  const first = page(() => job);
  await first.run('startDedup({preventDefault(){}})');
  assert.equal(JSON.parse(first.calls[0].req.body).background,true);
  assert.equal(first.el('dedupScanBtn').disabled,true);
  // A new JS context simulates refresh while the server continues independently.
  const refreshed = page(() => job);
  await refreshed.run('restoreDedup()');
  assert.equal(refreshed.el('dedupScanBtn').disabled,true);
  assert.equal(refreshed.run('dedupFolder.path'),'sub');
  assert.equal(refreshed.el('dedupProgress').hidden,false);
  assert.equal(refreshed.el('dedupProgressBar').value,2);
  assert.equal(refreshed.el('dedupProgressBar').max,5);
  assert.match(refreshed.el('dedupProgressText').textContent,/40%/);
  assert.match(refreshed.el('dedupProgressFile').textContent,/sub\/a.mp4/);
  refreshed.run('renderDedupProgress({status:"running",progress:{phase:"compare",completed:27,total:null}})');
  assert.equal(refreshed.el('dedupProgressBar').value,undefined);
  assert.match(refreshed.el('dedupProgressText').textContent,/已比较 27 对/);
  job = {status:'done',root:'root',path:'sub',result:{review_id:'one',selected:['b'],summary:{files:2,exact_groups:1,visual_pairs:0,errors:0},matches:[{}]}};
  await refreshed.timers.at(-1)();
  assert.equal(refreshed.el('dedupScanBtn').disabled,false);
  assert.equal(refreshed.el('dedupProgress').hidden,true);
  assert.match(refreshed.el('dedupStatus').textContent,/已扫描 2/);
  assert.equal(refreshed.run('dedupReview.review_id'),'one');
  assert.equal(refreshed.run('dedupChecked.has("b")'),true);
  const completedRefresh = page(() => job);
  await completedRefresh.run('restoreDedup()');
  assert.equal(completedRefresh.run('dedupReview.review_id'),'one');
  assert.ok([...refreshed.calls,...completedRefresh.calls].every(c=>c.url==='/api/dedup/status'&&!c.req));
  const retry = page(() => {throw new Error('network');});
  await retry.run('restoreDedup()');
  assert.equal(retry.el('dedupScanBtn').disabled,true);
  assert.equal(retry.timers.length,1);
  console.log('Dedup refresh recovery UI checks passed');
})().catch(e=>{console.error(e);process.exitCode=1;});
