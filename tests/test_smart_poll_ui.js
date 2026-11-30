const assert=require('node:assert/strict'),fs=require('node:fs'),vm=require('node:vm');
const source=fs.readFileSync('static/app.js','utf8');
const start=source.indexOf('function pollVisionTask(');
const fn=source.slice(start,source.indexOf('\n}',start)+2);
(async()=>{
  let state={status:'failed',error:'model error'},done=0,failures=[],progress=0;
  const callbacks=[];
  const ctx=vm.createContext({encodeURIComponent,setTimeout:fn=>callbacks.push(fn),api:async url=>{
    assert.equal(url,'/api/tasks/only-this-task');return state;
  },handlers:{onDone:()=>done++,onFail:err=>failures.push(err),onProgress:()=>progress++}});
  vm.runInContext(fn,ctx);
  vm.runInContext('pollVisionTask("only-this-task",handlers)',ctx);await callbacks.shift()();
  assert.equal(done,0);assert.deepEqual(failures,['model error']);
  state={status:'running'};
  vm.runInContext('pollVisionTask("only-this-task",handlers)',ctx);await callbacks.shift()();
  assert.equal(progress,1);assert.equal(callbacks.length,1);
  state={status:'done'};await callbacks.shift()();assert.equal(done,1);
  console.log('Merged single-task polling checks passed');
})().catch(e=>{console.error(e);process.exitCode=1;});
