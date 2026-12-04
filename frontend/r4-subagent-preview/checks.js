// Run from preview_eval: (await import('/r4-subagent-preview/checks.js')).runChecks()
// Browser interactions only; this driver does not edit application DOM or bypass permissions.
const sleep = ms => new Promise(resolve => setTimeout(resolve, ms));
async function until(check, description) {
  const end = performance.now() + 4000;
  while (!check()) { if (performance.now() > end) throw Error(description); await sleep(25); }
}
const button = (label, host = document) => [...host.querySelectorAll('button')].find(b => b.textContent.trim() === label || b.getAttribute('aria-label') === label);
function setInput(element, value) {
  const prototype = element instanceof HTMLTextAreaElement ? HTMLTextAreaElement.prototype : HTMLSelectElement.prototype;
  Object.getOwnPropertyDescriptor(prototype, 'value').set.call(element, value);
  element.dispatchEvent(new Event(element instanceof HTMLTextAreaElement ? 'input' : 'change', { bubbles: true }));
}
function assert(value, message) { if (!value) throw Error(message); }
async function closeAll() {
  for (let i = 0; i < 4 && document.querySelector('[role="dialog"]'); i++) {
    const dialogs = [...document.querySelectorAll('[role="dialog"]')];
    const close = dialogs.at(-1).querySelector('[data-slot="dialog-close"]');
    if (!close) throw Error('No modal close action');
    close.click(); await sleep(200);
  }
}
async function scene(id) { await closeAll(); setInput(document.querySelector('#scenario'), id); await sleep(150); }
async function open(id = 'child-1') {
  document.querySelector(`[data-open-agent="${id}"]`).click();
  await until(() => document.querySelector('.r4-child-dialog'), 'child dialog not opened');
  await sleep(150);
}
async function approval() {
  document.querySelector('.sa-return-approval').click();
  await until(() => document.querySelector('.r4-show-approvals'), 'approval view not opened');
  await sleep(200); // Allow the existing Portal close transition to remove prior confirmation nodes.
}
function geometry() {
  const dialogs = [...document.querySelectorAll('[role="dialog"]')];
  return dialogs.map(d => {
    const r = d.getBoundingClientRect();
    return { title: d.querySelector('h2')?.textContent, x:r.x, y:r.y, width:r.width, height:r.height,
      horizontalOverflow:d.scrollWidth > d.clientWidth + 1,
      inViewport:r.left >= -1 && r.right <= innerWidth+1 && r.top >= -1 && r.bottom <= innerHeight+1 };
  });
}
export async function runChecks() {
  const started = new Date().toISOString(), results = [];
  const check = async (name, run) => {
    try { const details = await run(); results.push({name, passed:true, details}); }
    catch (error) { results.push({name,passed:false,error:String(error)}); }
  };
  await check('current-output-tool-details-and-guidance', async () => {
    await scene('normal'); await open();
    assert(document.querySelector('.sa-agent-transcript').innerText.includes('正在核对'), 'assistant output missing');
    document.querySelector('.sa-agent-transcript details summary').click(); await sleep(40);
    assert(document.querySelector('.sa-agent-transcript details').open, 'tool group did not expand');
    const input = document.querySelector('#subagent-message'); setInput(input,'只补查当前子代理的恢复路径'); await sleep(40);
    document.querySelector('.sa-agent-compose button[type="submit"]').click();
    await until(()=>input.value === '', 'accepted draft not cleared');
    assert(document.querySelector('.sa-agent-transcript').innerText.includes('只补查当前子代理的恢复路径'), 'sent guidance not retained');
    return {geometry:geometry(),inputHeight:getComputedStyle(input).height};
  });
  await check('drafts-do-not-cross-agents', async()=>{
    setInput(document.querySelector('#subagent-message'),'仅属于一号子代理的草稿'); await sleep(30);
    document.querySelector('.sa-agent-list [role="listitem"]:nth-child(3) button').click(); await sleep(40);
    assert(document.querySelector('#subagent-message').value === '', 'draft crossed selected agent');
  });
  await check('interrupt-requires-confirmation-and-keeps-output',async()=>{
    await scene('normal');await open();button('中断',document.querySelector('.sa-detail-heading')).click();
    await until(()=>document.querySelector('.sa-confirm'),'confirmation missing');
    assert(document.querySelector('.sa-confirm').innerText.includes('中断当前子任务？'),'wrong confirmation');
    button('中断任务',document.querySelector('.sa-confirm')).click(); await sleep(100);
    assert(document.querySelector('.sa-agent-transcript').innerText.includes('已停止'),'stopped state missing');
    assert(document.querySelector('.sa-agent-transcript').innerText.includes('已读取说明'),'output removed after interrupt');
  });
  await check('close-disables-guidance',async()=>{
    await scene('normal');await open();button('关闭此子代理及后代').click();
    await until(()=>document.querySelector('.sa-confirm'),'close confirmation missing');
    button('关闭子代理',document.querySelector('.sa-confirm')).click();await sleep(100);
    assert(document.querySelector('#subagent-message').disabled,'closed member accepts guidance');
  });
  await check('approval-attributed-and-settles',async()=>{
    await scene('normal');await open('child-2');await approval();
    assert(document.querySelector('.sa-pending-approval').dataset.subagentId === 'child-2','approval attribution mismatch');
    assert(document.querySelectorAll('[role="dialog"]').length === 1,'approval stacks another dialog');
    const before=geometry(); assert(before.every(d=>!d.horizontalOverflow && d.inViewport),'approval does not fit viewport');
    button('允许 shell 本次调用').click();await sleep(100);
    assert(document.querySelector('.r4-approval-body').innerText.includes('已批准该工具调用'),'approval receipt missing');
    return before;
  });
  await check('readonly-controls-disabled',async()=>{
    await scene('readonly');await open();
    assert(document.querySelector('#subagent-message').disabled,'readonly guidance enabled');
    assert(button('中断',document.querySelector('.sa-detail-heading')).disabled,'readonly interrupt enabled');
    assert(button('关闭此子代理及后代').disabled,'readonly close enabled');
    return geometry();
  });
  await check('write-does-not-grant-approval',async()=>{
    await scene('noapprove');await open('child-2');await approval();
    assert(button('允许 shell 本次调用').disabled,'write-only principal may approve');
    assert(button('拒绝 shell 本次调用').disabled,'write-only principal may deny');
  });
  await check('revocation-clears-execution',async()=>{
    await scene('revoked');assert(!document.querySelector('[data-open-agent]'),'revoked list retained');
    assert(document.querySelector('[role="alert"]').innerText.includes('无权'),'revocation missing');
  });
  await check('empty-state',async()=>{
    await scene('empty');assert(!document.querySelector('[data-open-agent]'),'empty member list not empty');
    assert(document.body.innerText.includes('没有后台子代理'),'empty state missing');
  });
  await check('offline-read-retry',async()=>{
    await scene('offline');button('重试读取',document.querySelector('.r4-member-detail')).click();await sleep(80);
    assert(!document.body.innerText.includes('操作已暂停'),'retry did not restore view');
  });
  await check('stale-confirmation-stays-open',async()=>{
    await scene('conflict');await open();button('中断',document.querySelector('.sa-detail-heading')).click();
    await until(()=>document.querySelector('.sa-confirm'),'conflict confirmation missing');
    button('中断任务',document.querySelector('.sa-confirm')).click();await sleep(70);
    assert(document.querySelector('.sa-confirm'),'stale confirmation silently succeeded');
    assert(document.querySelector('.sa-confirm').innerText.includes('任务已更新'),'conflict feedback missing');
    return geometry();
  });
  await check('long-title-output-scroll-and-fit',async()=>{
    await scene('long');await open();
    const transcript=document.querySelector('.sa-agent-transcript');
    assert(transcript.innerText.includes('长输出结尾'),'long output truncated');
    assert(transcript.scrollHeight > transcript.clientHeight,'long output cannot scroll');
    const fit=geometry();assert(fit.every(d=>d.inViewport && !d.horizontalOverflow),'long modal overflow');
    return fit;
  });
  await closeAll();
  return {started,finished:new Date().toISOString(),viewport:{width:innerWidth,height:innerHeight},passed:results.filter(r=>r.passed).length,total:results.length,results};
}
