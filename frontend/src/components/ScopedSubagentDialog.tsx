import { useLayoutEffect, useRef, useState, type ReactNode } from "react";
import { Dialog as NativeDialog } from "@base-ui/react/dialog";
import { X } from "lucide-react";
import { Button } from "./ui/button";
import { Dialog, DialogHeader, DialogOverlay, DialogPortal, DialogTitle } from "./ui/dialog";
import { UserQuestion } from "./UserQuestion";
import { PlanModeStatus } from "./PlanModeStatus";
import { ToolCallCard } from "./ToolCallCard";
import { SubagentRunHistory } from "./SubagentRunHistory";
import { MessageMarkdown } from "./messages/MessageMarkdown";
import { CopyFeedback } from "./messages/CopyFeedback";
import { FileToolGroupCard } from "./FileToolGroupCard";
import { useCopyFeedback } from "../hooks/use-copy-feedback";
import { useScopedSubagent, type ChildOperationTarget, type ScopedSubagentTarget } from "../hooks/use-scoped-subagent";
import { groupFileTools } from "../lib/file-tool-groups";
import { projectTurn, type ToolPresentation } from "../lib/session-presentation";
import { traceDuration, traceSpanRows } from "../lib/trace-contracts";
import type { WakeMode } from "../lib/subagent-contracts";
import "./subagent-panel.css";
import "./scoped-subagent.css";

export interface ScopedSubagentDialogProps {
  apiKey: string;
  target: ScopedSubagentTarget;
  title?: string;
  canWrite: boolean;
  canApprove: boolean;
  onClose: () => void;
}
/** A local native popup forces its backdrop when mounted inside member details. */
function ChildPopup({ children, compact }: { children: ReactNode; compact: boolean }) {
  return <DialogPortal>
    <DialogOverlay forceRender className="scoped-child-backdrop"/>
    <NativeDialog.Popup data-slot="dialog-content" className={`dev-dialog scoped-child-dialog fixed top-1/2 left-1/2 grid w-full -translate-x-1/2 -translate-y-1/2 rounded-xl bg-popover text-popover-foreground outline-none${compact ? " scoped-child-compact" : ""}`}>
      {children}
      <NativeDialog.Close render={<Button variant="ghost" className="absolute top-2 right-2" size="icon-sm"/>}><X aria-hidden="true"/><span className="sr-only">关闭</span></NativeDialog.Close>
    </NativeDialog.Popup>
  </DialogPortal>;
}
export function ScopedSubagentDialog(props: ScopedSubagentDialogProps) {
  const identity = JSON.stringify([props.apiKey, props.target.identityKey, props.target.workspace, props.target.sessionId, props.target.agentId, props.target.rootTurnId ?? null, props.target.principal]);
  return <ScopedSubagentContent key={identity} {...props}/>;
}
function ScopedSubagentContent({ apiKey, target, title, canWrite, canApprove, onClose }: ScopedSubagentDialogProps) {
  const state = useScopedSubagent({ apiKey, target, canWrite, canApprove });
  const feedback = useCopyFeedback();
  const [draft, setDraft] = useState({ key: "", text: "" });
  const [wake, setWake] = useState<WakeMode>("auto");
  const [confirm, setConfirm] = useState<{ action: "interrupt" | "close"; target: ChildOperationTarget } | null>(null);
  const [traceRun, setTraceRun] = useState<string | null>(null);
  const heading = useRef<HTMLHeadingElement | null>(null);
  const traceButton = useRef<HTMLButtonElement | null>(null), interruptButton = useRef<HTMLButtonElement | null>(null), closeButton = useRef<HTMLButtonElement | null>(null);
  const returnTarget = useRef<"trace" | "interrupt" | "close">("trace");
  const currentRun = state.run;
  const draftKey = JSON.stringify([currentRun?.id ?? null, state.scope?.activation_id, state.scope?.task_id]);
  const text = draft.key === draftKey ? draft.text : "";
  const selectedRow = state.runs.find(row => row.run_id === currentRun?.id);
  const latestCurrent = [...state.runs].reverse().find(row => row.task_id === state.scope?.task_id && row.activation_id === state.scope?.activation_id);
  const isHistorical = !!selectedRow && (selectedRow.task_id !== state.scope?.task_id || selectedRow.activation_id !== state.scope?.activation_id || selectedRow.run_id !== latestCurrent?.run_id);
  const followupMode = !isHistorical && state.canFollowup === true;
  const canSend = !isHistorical && (followupMode || state.canWrite);
  const canInterrupt = !isHistorical && !!currentRun && ["running", "queued", "awaiting"].includes(currentRun.status) && !currentRun.stop_requested;
  const view = traceRun !== null && traceRun === currentRun?.id ? "trace" : confirm && confirm.target.runId === (currentRun?.id ?? null) ? "confirm" : "detail";
  const previousView = useRef(view);
  useLayoutEffect(() => {
    if (previousView.current !== view) {
      if (view !== "detail") heading.current?.focus();
      else (returnTarget.current === "trace" ? traceButton.current : returnTarget.current === "interrupt" ? interruptButton.current : closeButton.current)?.focus();
    }
    previousView.current = view;
  }, [view]);
  function back() { setConfirm(null); setTraceRun(null); }
  const source = currentRun ? { run_id: currentRun.id, status: currentRun.status === "completed" ? "completed" as const : currentRun.status === "running" ? "running" as const : currentRun.status === "queued" ? "queued" as const : currentRun.status === "interrupted" ? "interrupted" as const : "failed" as const, transcript: null } : null;
  const items = source ? projectTurn(source, state.events, state.approvals) : [];
  const renderTool = (tool: ToolPresentation) => <ToolCallCard key={tool.key} tool={tool} canApprove={state.canApprove} canAllowSession={false} busy={state.busy} pending={false} onInspect={state.reload} onDecision={(allow, scope) => { if (tool.approval) void state.approve(tool.approval, allow, scope); }}/>;
  async function send() {
    if (!text.trim() || !canSend || state.busy) return;
    const sent = text, key = draftKey;
    const handle = followupMode ? null : state.operationTarget();
    const accepted = followupMode ? await state.followup(sent.trim()) : handle ? await state.send(sent.trim(), wake, handle) : false;
    if (accepted) setDraft(previous => previous.key === key && previous.text === sent ? { key, text: "" } : previous);
  }
  return <Dialog open onOpenChange={(open, details) => {
    if (open) return;
    if (view !== "detail") { details.cancel(); back(); }
    else onClose();
  }}>
    <ChildPopup compact={view !== "detail"}>
      <DialogHeader><DialogTitle ref={heading} tabIndex={-1}>{view === "trace" ? "子代理 Trace" : view === "confirm" ? confirm?.action === "close" ? "关闭子代理及其后代？" : "中断当前子任务？" : title || "子代理详情"}</DialogTitle></DialogHeader>
      {view === "trace" ? <>
        <div className="scoped-child-body scoped-trace-dialog">
          <dl className="sa-metadata"><dt>Run</dt><dd data-trace-run>{currentRun?.id}</dd><dt>Trace</dt><dd>{currentRun?.trace_id}</dd><dt>激活</dt><dd>{state.scope?.selected?.activation_id}</dd><dt>任务</dt><dd>{state.scope?.selected?.task_id}</dd></dl>
          {state.trace ? <div className="scoped-trace-spans">{!state.trace.complete && <p role="status">记录尚未完整：{state.trace.reasons.join("、")}</p>}{traceSpanRows(state.trace.spans).map(({ span, depth }) => <details key={span.span_id} style={{ marginInlineStart: depth * 12 }}><summary>{span.kind} · {span.status} · {traceDuration(span.start, span.end)}</summary><dl className="sa-metadata"><dt>Span</dt><dd>{span.span_id}</dd><dt>父节点</dt><dd>{span.parent_span_id ?? "根节点"}</dd></dl><pre>{JSON.stringify(span.attributes, null, 2)}</pre></details>)}</div> : state.traceError ? <p className="sa-load-error" role="alert">{state.traceError}</p> : <p className="sa-empty">正在读取所选 Run 的 Trace…</p>}
        </div>
        <div className="scoped-child-footer"><Button variant="outline" onClick={back}>返回子代理</Button></div>
      </> : view === "confirm" ? <>
        <div className="scoped-child-body sa-confirm"><p>{confirm?.action === "close" ? "停止此子代理及其后代，保留历史与已有产出。" : "停止当前执行，保留历史与已有产出。"}</p>{state.receipt && <p role="status">{state.receipt}</p>}</div>
        <div className="scoped-child-footer"><Button variant="outline" onClick={back}>取消</Button><Button variant="outline" disabled={state.busy || !state.canWrite || isHistorical || confirm?.action === "interrupt" && !canInterrupt} onClick={async () => { if (confirm && await state.control(confirm.action, confirm.target)) back(); }}>确认{confirm?.action === "close" ? "关闭" : "中断"}</Button></div>
      </> : <>
        <div className="scoped-child-body workbench-shell">
          <p className="text-sm text-muted-foreground">{target.rootTurnId ? "本轮执行的子代理" : "当前会话的子代理"}</p>
          {state.error && <div className="sa-load-error" role="alert"><span>{state.error}</span><Button variant="outline" size="sm" onClick={state.reload}>重试读取</Button></div>}
          {state.loading && <p className="sa-empty" role="status">正在读取子代理运行…</p>}
          {state.runs.length > 0 && <label className="scoped-run-select">运行记录<select aria-label="子代理运行记录" value={currentRun?.id ?? ""} onChange={event => { state.selectRun(event.target.value); back(); }}>{!currentRun && <option value="">选择运行</option>}{state.runs.map((run, index) => <option key={run.run_id} value={run.run_id}>第 {index + 1} 次运行 · {run.status} · {run.run_id}</option>)}</select><span>{isHistorical ? "历史只读" : "当前任务"}</span></label>}
          {state.nextCursor && <Button variant="ghost" size="sm" onClick={state.moreRuns}>加载更多运行记录</Button>}
          {state.scope && <dl className="sa-metadata"><dt>会话</dt><dd>{state.scope.session_id}</dd><dt>子代理</dt><dd>{state.scope.agent_id}</dd><dt>任务</dt><dd>{state.scope.selected?.task_id ?? state.scope.task_id ?? "尚未开始"}</dd><dt>激活</dt><dd>{state.scope.selected?.activation_id ?? state.scope.activation_id ?? "尚未开始"}</dd></dl>}
          {isHistorical && currentRun ? <SubagentRunHistory run={currentRun} events={state.events} approvals={state.approvals} taskId={selectedRow?.task_id} activationId={selectedRow?.activation_id}/> : <div className="sa-agent-transcript">
            {groupFileTools(items).map(item => item.type === "assistant" ? <div className="sa-agent-output" key={item.key}><MessageMarkdown text={item.text} onCopy={feedback.copy}/></div> : item.type === "file-group" ? <FileToolGroupCard key={item.key} group={item} renderTool={renderTool}/> : renderTool(item))}
            {!state.loading && !state.error && !items.length && <p className="sa-empty">还没有已保存的执行输出。</p>}
            {state.eventCursor && <Button variant="outline" size="sm" onClick={() => void state.moreEvents()}>加载更多执行记录</Button>}
            {state.interactions?.pending.map(item => item.kind === "user_input" ? <UserQuestion key={`${currentRun?.id}:${item.id}:${item.revision}`} request={item} disabled={!state.canApprove || state.busy} onAnswer={(value, body) => state.interaction(value, body, false)} onCancel={(value, body) => state.interaction(value, body, true)}/> : <PlanModeStatus key={`${currentRun?.id}:${item.id}:${item.revision}`} state={state.interactions!} request={item} disabled={!state.canApprove || state.busy} onConfirm={(value, body) => state.interaction(value, body, false)} onReject={(value, body) => state.interaction(value, body, false)} onCancel={(value, body) => state.interaction(value, body, true)}/>)}
          </div>}
          {isHistorical && state.eventCursor && <Button variant="outline" size="sm" onClick={() => void state.moreEvents()}>加载更多执行记录</Button>}
          {followupMode && <p className="sa-action-receipt">发送将创建明确的后续任务，由宿主重新核验当前会话和成员权限。</p>}
          {!isHistorical && <form className="sa-agent-compose" onSubmit={event => { event.preventDefault(); void send(); }}><label className="sr-only" htmlFor="scoped-child-message">{followupMode ? "给子代理发送后续任务" : "给子代理发送指导"}</label><textarea id="scoped-child-message" rows={1} placeholder={followupMode ? "给此子代理发送后续任务…" : "给此子代理补充信息…"} value={text} disabled={!canSend || state.busy} onChange={event => setDraft({ key: draftKey, text: event.target.value })}/><div><select aria-label="子代理消息投递方式" value={followupMode ? "auto" : wake} disabled={followupMode || !canSend || state.busy} onChange={event => setWake(event.target.value === "queue_only" ? "queue_only" : "auto")}><option value="auto">自动唤醒</option><option value="queue_only">仅排队</option></select><Button variant="outline" size="sm" type="submit" disabled={!canSend || state.busy || !text.trim()}>发送</Button></div></form>}
          {state.receipt && <p className="sa-action-receipt" role="status">{state.receipt}</p>}
        </div>
        <div className="scoped-child-footer">
          <Button variant="outline" ref={traceButton} disabled={!currentRun || !!state.error} onClick={() => { returnTarget.current = "trace"; setTraceRun(currentRun?.id ?? null); void state.loadTrace(); }}>查看 Trace</Button>
          {!isHistorical && <><Button variant="outline" ref={interruptButton} disabled={!state.canWrite || state.busy || !canInterrupt} onClick={() => { const handle = state.operationTarget(); if (handle) { returnTarget.current = "interrupt"; setConfirm({ action: "interrupt", target: handle }); } }}>中断</Button><Button variant="outline" ref={closeButton} disabled={!state.canWrite || state.busy} onClick={() => { const handle = state.operationTarget(); if (handle) { returnTarget.current = "close"; setConfirm({ action: "close", target: handle }); } }}>关闭子代理</Button></>}
          <Button variant="outline" onClick={onClose}>返回</Button>
        </div>
      </>}
      <CopyFeedback {...feedback}/>
    </ChildPopup>
  </Dialog>;
}
