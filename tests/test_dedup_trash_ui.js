const assert=require('node:assert/strict'),fs=require('node:fs'),vm=require('node:vm');
const source=fs.readFileSync('static/app.js','utf8');
const start=source.indexOf('async function trashDuplicates() {');
const code=source.slice(start,source.indexOf('\n}',start)+2);
async function check(response,error){
  const elements=new Map(),toasts=[];
  const ctx=vm.createContext({Set,confirm:()=>true,state:{currentDir:''},
    $:id=>{if(!elements.has(id))elements.set(id,{disabled:false,dataset:{},textContent:'',scrollIntoView(){this.scrolled=true;}});return elements.get(id);},
    api:async()=>{if(error)throw new Error(error);return response;},
    updateDedupSelection(){},updateDedupPreview(){},stopPlayer(){},renderDedupResults:()=>0,browse:async()=>{},toast:(message,isError)=>toasts.push({message,isError})});
  vm.runInContext(`let dedupReview={review_id:'old',matches:[{paths:['a','b'],path_count:2}]}; const dedupChecked=new Set(['b']);let dedupPreview=null,dedupActive=false;`,ctx);
  vm.runInContext(code,ctx);await vm.runInContext('trashDuplicates()',ctx);
  assert.equal(elements.get('dedupScanBtn').disabled,false);
  assert.equal(toasts.length,1);
  return {elements,toasts,ctx};
}
(async()=>{
  let result=await check(null,'查重结果已过期，请重新扫描');
  assert.equal(result.toasts[0].isError,true);
  assert.match(result.toasts[0].message,/结果已过期/);
  assert.equal(result.elements.get('dedupFeedback').scrolled,true);
  result=await check({deleted_paths:[],errors:['访问被拒绝']});
  assert.equal(result.toasts[0].isError,true);
  assert.match(result.toasts[0].message,/访问被拒绝/);
  result=await check({deleted_paths:['b'],errors:[]});
  assert.equal(result.toasts[0].isError,false);
  assert.equal(vm.runInContext('dedupReview.matches.length',result.ctx),0);
  console.log('Dedup cleanup feedback checks passed');
})().catch(e=>{console.error(e);process.exitCode=1;});
