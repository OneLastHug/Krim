'use strict';
const assert=require('node:assert/strict');
const fs=require('node:fs');
const path=require('node:path');
const vm=require('node:vm');
const {test}=require('node:test');
const folder=path.resolve(__dirname,'../../frontend/agent-preview');
function setup(){
 const nodes=new Map();let modal='';
 const $=selector=>{if(!nodes.has(selector))nodes.set(selector,{addEventListener(){}});return nodes.get(selector);};
 const context={window:{}};
 vm.runInNewContext(fs.readFileSync(path.join(folder,'environment-data.js'),'utf8'),context);
 const alpha=context.window.KRIM_ENV_RECORDS.records.development;
 const state={member:'beta',surface:'agent'};
 const P={state,$,$$:()=>[],escape:value=>String(value).replaceAll('&','&amp;').replaceAll('<','&lt;').replaceAll('>','&gt;').replaceAll('"','&quot;'),current:()=>({id:'room',kind:'group',project:'project'}),dialogs:{modal(_name,_title,_description,html){modal=html;}},renderPanel(){}};
 context.window.P=P;
 vm.runInNewContext(fs.readFileSync(path.join(folder,'capabilities.js'),'utf8'),context);
 return{P,alpha,modal:()=>modal,alphaScope:{memberId:'alpha',sessionId:alpha.session_id,runId:alpha.run_id},betaScope:{memberId:'beta',sessionId:'different-session',runId:'different-run'}};
}
test('a member view never receives another member record',()=>{
 const {P,betaScope}=setup();
 assert.equal(P.configurationRecord(betaScope),null);
 assert.ok(!P.renderCapabilities(betaScope).includes('Role alpha'));
});
test('an exact member/session/run match retains the real frozen record',()=>{
 const {P,alpha,alphaScope}=setup();
 assert.equal(P.configurationRecord(alphaScope),alpha);
 assert.ok(P.renderCapabilities(alphaScope).includes(alpha.role.role_prompt));
});
test('panel and modal controls have unique IDs and matching labels',()=>{
 const {P,alphaScope,modal}=setup();
 const panel=P.renderCapabilities(alphaScope);P.configurationModal();
 const html=panel+modal(),ids=[...html.matchAll(/\bid="([^"]+)"/g)].map(match=>match[1]);
 assert.equal(new Set(ids).size,ids.length);
 for(const match of modal().matchAll(/\bfor="([^"]+)"/g))assert.ok(ids.includes(match[1]));
});
