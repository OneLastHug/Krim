'use strict';
/* Actual execution-capabilities/1 captures; no inference from the product entry. */
(() => {
const P=window.P,{$,$$,escape:esc,state}=P;
const recordLabels={development:'开发工作区 · 已运行',sandbox:'脚本沙箱',none:'未关联项目',gateway:'开发工作区 · 网关模型',unavailable:'开发工作区 · 环境不可用',approval:'开发工作区 · 等待审批'};
const reasons={model_images_unavailable:'所选模型未开启图像能力',feature_not_enabled:'功能未启用',not_provided_by_environment:'当前环境不提供',project_not_associated:'未关联项目',role_excluded:'角色未允许',source_not_authorized:'来源未授权',delegation_not_authorized:'未获子代理委派',peer_management_not_delegated:'未向群内成员开放管理',requires_mcp_resource_source:'需要 MCP 资源来源',web_service_not_configured:'Web 服务未配置',project_readonly:'项目只允许读取',environment_binding_changed:'环境绑定已变更，请使用新会话',environment_not_configured:'环境未配置',environment_not_prepared:'项目环境尚未准备',environment_not_ready:'环境当前不可执行',environment_project_not_ready:'项目尚未就绪',permission_denied:'当前来源无权执行'};
const inventory={
 general:['tool_search','plan_read','plan_update','ask_user','enter_plan_mode','exit_plan_mode','memory_search','memory_read','memory_write','memory_delete','goal_update','goal_status','compact_context','view_image'],
 collaboration:['collab_create_agent','collab_create_conversation','collab_invite','collab_read','collab_send','collab_status','collab_stop'],
 subagent:['spawn_agent','send_message','wait_agent','list_agents','interrupt_agent','close_agent','team_create_task','team_list_tasks','team_claim_task','team_update_task','team_reassign_task','workspace_diff','workspace_integrate'],
 sandbox:['sandbox_project','sandbox_command_run','sandbox_task_start','sandbox_task_status','sandbox_task_log','sandbox_task_wait','sandbox_task_cancel','sandbox_read','sandbox_list','sandbox_find','sandbox_search','sandbox_preview_replace','sandbox_write','sandbox_mkdir','sandbox_remove','sandbox_patch','sandbox_rename'],
 development:['shell','process_status','read_output','write_stdin','stop_process','read','list','find','search','write','edit','preview_register','preview_status','preview_stop','browser_open','browser_action','browser_upload','browser_screenshot','browser_close','git_clone','git_diff','git_tree','git_commit','git_push'],
 web:['web_search','web_fetch']
};
function allRecords(){return window.KRIM_ENV_RECORDS?.records||{};}
function sampleKey(){
 const records=allRecords();
 return Object.hasOwn(records,state.environmentRecord)
  ? state.environmentRecord : Object.keys(records)[0];
}
function memberScope(memberId){
 // The room's two completed runs are the only member runs captured in r10.
 // Local messages, direct chats, and the other scenarios have no run binding.
 if(P.current().id!=='room'||state.scenario!=='complete')return null;
 const delivery=P.fixture?.deliveries.find(item=>item.target.agent_id===memberId);
 const turn=P.fixture?.roots.find(item=>item.delivery_id===delivery?.id)?.turn;
 return turn?{memberId,sessionId:turn.session_id,runId:turn.run_id}:null;
}
function record(scope){
 if(!scope?.memberId||!scope.sessionId||!scope.runId)return null;
 return Object.values(allRecords()).find(data=>
  data.role?.agent?.agent_id===scope.memberId
  && data.session_id===scope.sessionId
  && data.run_id===scope.runId,
 )||null;
}
function modelText(value){if(value===null||value===undefined)return '尚未运行';const level=value.reasoning_effort||value.selection?.reasoning_level;return (value.model||value.selection?.model_id||'宿主模型未声明标识')+(level?' · '+level:'');}
function selectionText(value){return value?esc(value.gateway_id+' / '+value.model_id+(value.reasoning_level?' / '+value.reasoning_level:'')):'跟随账号默认；无默认时使用宿主模型';}
function names(value){return value===null?'不额外收窄来源授权':value?.length?value.map(name=>'<code>'+esc(name)+'</code>').join('、'):'不允许模型工具';}
function number(value){return typeof value==='number'?value.toLocaleString('en-US'):'—';}
function facts(rows){return '<dl class="fact-list">'+rows.map(([name,value])=>'<div><dt>'+esc(name)+'</dt><dd>'+value+'</dd></div>').join('')+'</dl>';}
function selector(){
 const options=Object.keys(allRecords()).map(id=>
  '<option value="'+esc(id)+'" '+(sampleKey()===id?'selected':'')+'>'+esc(recordLabels[id]||id)+'</option>',
 );
 return '<div class="field"><label for="capability-sample-record">配置记录</label>'+
  '<select id="capability-sample-record">'+options.join('')+'</select></div>';
}
function contextHtml(data){const policy=data?.context?.policy;if(!policy)return '<p class="field-help">尚无会话上下文配置记录。</p>';return facts([['配置来源',esc(data.context.source)],['上下文上限',number(policy.max_tokens)+' tokens'],['压缩触发',number(policy.compaction_trigger_tokens)+' tokens'],['保留输出',number(policy.reserved_output_tokens)+' tokens'],['字节 / 消息上限',number(policy.max_bytes)+' / '+number(policy.max_messages)],['计数器',esc(policy.counter_version)]]);}
function models(){const catalog=allRecords().gateway?.model_catalog;return (catalog?.gateways||[]).flatMap(g=>g.models.map(m=>({id:g.gateway_id+':'+m.id,name:m.display_name||m.id,gateway:g.name,gateway_id:g.gateway_id,model_id:m.id,levels:Object.entries(m.reasoning_levels||{}).map(([id,v])=>({id,label:id,effort:v.effort,thinking:v.thinking}))})));}
function summary(data){
 if(!data)return '<p class="field-help">当前执行暂无对应的配置记录。</p>';
 const env=data.environment,role=data.configured_role||data.role;
 const actual=data.last_model_request_tools?.tools||null;
 const issue=data.binding_error||data.environment_unavailable_reason;
 return facts([['会话 ID',esc(data.session_id)],['运行 ID',esc(data.run_id??'尚未运行')]])+
 (issue?'<div class="form-error" role="alert">'+esc(reasons[issue]||issue)+'</div>':'')+
 facts([['关联项目',data.project_id?esc(data.project_id):'未关联项目'],['实际运行环境',esc(data.environment_label)],['环境选择来源',esc(({project:'项目默认',session:'会话明确选择',host:'宿主默认'})[env?.selection_source]||'历史冻结')],['环境绑定修订',esc(env?.identity?.binding_revision??env?.revision??'—')],['配置模型',selectionText(data.configured_model)],['模型继承来源',esc(({role:'角色指定',session:'会话指定',account_default:'账号默认',frozen:'按冻结选择',host:'宿主模型'})[data.model_source]||'—')],['会话冻结模型',esc(modelText(data.session_frozen_model))],['运行实际冻结模型',esc(modelText(data.run_frozen_model))],['当前角色版本',role?'v'+esc(role.agent.version):'Code 会话'],['冻结角色版本',data.role?'v'+esc(data.role.agent.version):'Code 会话'],['角色提示词',role?esc(role.role_prompt):'沿用会话系统提示'],['环境支持工具',data.environment_tools.length+' 项'],['运行角色上限',names(data.role_tool_ceiling)],['来源工具上限',names(data.source_tool_ceiling)],['策略允许范围',data.policy_eligible_tools.length+' 项'],['最近模型请求',actual?actual.length+' 个工具定义':'尚无模型请求'],['审批策略',esc(({manual:'逐次确认',auto:'按现有会话规则',bypass:'按来源授权执行'})[data.execution_policy]||data.execution_policy)]])+
 (data.pending_approvals?.length?'<section class="approval-box"><h3>等待审批</h3>'+data.pending_approvals.map(p=>'<p>'+esc(p.name)+'</p><pre class="review-code">'+esc(JSON.stringify(p.arguments,null,2))+'</pre>').join('')+'<p>此请求等待原会话中的人工批复。</p></section>':'')+
 '<section class="section-line"><h3 class="field-label">会话上下文</h3>'+contextHtml(data)+'</section>'+
 '<section class="section-line"><h3 class="field-label">环境工具集合</h3><p class="field-help">'+(data.environment_tools.length?names(data.environment_tools):'无项目工具')+'</p></section>'+
 '<details class="raw-record"><summary>授权范围与执行前提</summary><table class="capability-table">'+data.tools.map(t=>'<tr><td><code>'+esc(t.name)+'</code></td><td>'+esc(t.unavailable_reason?(reasons[t.unavailable_reason]||t.unavailable_reason):t.approval==='policy_evaluated_at_call'?'按会话策略与具体参数审批':'授权范围内，执行前复核')+'</td></tr>').join('')+'</table></details>'+
 '<details class="raw-record"><summary>最近一次实际模型工具</summary><p>'+ (actual?names(actual.map(t=>t.name)):'尚未向模型发送请求')+'</p></details>'+
 '<details class="raw-record"><summary>查看执行环境接口记录</summary><pre>'+esc(JSON.stringify(data,null,2))+'</pre></details>';
}
function modal(scope){
 const sample=scope===undefined;
 const content=sample?selector()+summary(allRecords()[sampleKey()]):summary(record(scope));
 P.dialogs.modal('capabilities',sample?'执行环境样例':'执行环境与能力',
  sample?'选择一条独立采集的配置记录。':'显示当前会话与运行的配置记录。',content,
  '<button class="button" data-modal-action="close">关闭</button>',true);
}
P.capabilityInventory=inventory;
P.configurationRecord=record;
P.contextConfiguration=scope=>contextHtml(record(scope));
P.configuredModels=models;
P.configurationModal=modal;
P.memberCapabilityScope=memberScope;
P.renderCapabilities=(scope=memberScope(state.member))=>
 '<section class="panel-section"><h3>运行配置记录</h3>'+summary(record(scope))+'</section>';
$('#portal-root').addEventListener('change',event=>{
 if(event.target.id==='capability-sample-record'){
  state.environmentRecord=event.target.value;
  modal();
 }
});
})();
