import { useCallback, useLayoutEffect, useRef, useState, type ReactNode, type RefObject } from "react";
import { Dialog as NativeDialog } from "@base-ui/react/dialog";
import { X } from "lucide-react";
import type { PeerWorkspaceState } from "../../hooks/use-peer-workspace";
import type { PeerWorkspaceArtifact } from "../../lib/peer-workspace-contracts";
import { Button } from "../../components/ui/button";
import { Dialog, DialogHeader, DialogOverlay, DialogPortal, DialogTitle } from "../../components/ui/dialog";
import { ToolCallCard } from "../../components/ToolCallCard";
import "./peer-workspace-review.css";

const modes: Record<string, string> = { auto: "自动", shared: "共享", isolated: "独立副本", shared_read_only: "共享", isolated_write: "独立副本" };
const phases: Record<string, string> = { planning: "只读规划", writer: "写入执行", consumer: "只读审阅" };
const baselines: Record<string, string> = { git_head: "干净 HEAD", working_tree: "当前消息要求的未提交改动" };
const sources: Record<string, string> = { user: "用户要求", stored: "已存选择", agent: "Agent 建议", default: "默认" };
function text(bytes: Uint8Array | null): string {
  if (bytes === null) return "文件不存在";
  if (bytes.includes(0)) return "二进制文件，无法显示文本。";
  try { return new TextDecoder("utf-8", { fatal: true }).decode(bytes); } catch { return "此文件不是 UTF-8 文本。"; }
}
/** 成员工作区在父弹层内打开的局部原生弹层：自带 forceRender 背景与更高层级。 */
function ChildPopup({ children, diff, heading, trigger }: { children: ReactNode; diff?: boolean; heading: RefObject<HTMLHeadingElement | null>; trigger: RefObject<HTMLButtonElement | null> }) {
  const attachPopup = useCallback((popup: HTMLDivElement | null) => {
    if (popup) queueMicrotask(() => { if (popup.isConnected && !popup.hasAttribute("data-closed")) heading.current?.focus(); });
  }, [heading]);
  return <DialogPortal>
    <DialogOverlay forceRender className="peer-ws-child-backdrop"/>
    <NativeDialog.Popup ref={attachPopup} initialFocus={() => heading.current ?? true} finalFocus={trigger} data-slot="dialog-content" className={`dev-dialog peer-ws-dialog${diff ? " peer-ws-diff" : ""} peer-ws-child-popup fixed top-1/2 left-1/2 grid w-full max-w-[calc(100%-2rem)] -translate-x-1/2 -translate-y-1/2 gap-4 rounded-xl bg-popover p-4 text-sm text-popover-foreground ring-1 ring-foreground/10 duration-100 outline-none sm:max-w-sm data-open:animate-in data-open:fade-in-0 data-open:zoom-in-95 data-closed:animate-out data-closed:fade-out-0 data-closed:zoom-out-95`}>
      {children}
      <NativeDialog.Close render={<Button variant="ghost" className="absolute top-2 right-2" size="icon-sm"/>}><X aria-hidden="true"/><span className="sr-only">关闭</span></NativeDialog.Close>
    </NativeDialog.Popup>
  </DialogPortal>;
}
export function PeerWorkspaceReview({ state, canWrite, canApprove, onInspectPhase }: {
  state: PeerWorkspaceState; canWrite: boolean; canApprove: boolean;
  onInspectPhase?: (phase: NonNullable<PeerWorkspaceState["phase"]>["history"][number]) => void;
}) {
  const [modeOpen, setModeOpen] = useState(false), [diffOpen, setDiffOpen] = useState(false);
  const [mode, setMode] = useState<"auto" | "shared" | "isolated">("auto");
  const [baseline, setBaseline] = useState<"git_head" | "working_tree">("git_head");
  const [reason, setReason] = useState("");
  const [confirmation, setConfirmation] = useState<{ kind: "integrate" | "discard"; artifact: PeerWorkspaceArtifact } | null>(null);
  const modeTrigger = useRef<HTMLButtonElement | null>(null), diffTrigger = useRef<HTMLButtonElement | null>(null);
  const integrateTrigger = useRef<HTMLButtonElement | null>(null), discardTrigger = useRef<HTMLButtonElement | null>(null);
  const modeHeading = useRef<HTMLHeadingElement | null>(null), diffHeading = useRef<HTMLHeadingElement | null>(null), confirmHeading = useRef<HTMLHeadingElement | null>(null);
  const confirmTrigger = useRef<HTMLButtonElement | null>(null);
  const focusReturn = useRef<HTMLButtonElement | null>(null);
  useLayoutEffect(() => {
    const activeHeading = modeOpen ? modeHeading.current : diffOpen ? diffHeading.current : confirmation ? confirmHeading.current : null;
    if (activeHeading) activeHeading.focus();
    else if (!modeOpen && !diffOpen && !confirmation && focusReturn.current) {
      const trigger = focusReturn.current; focusReturn.current = null;
      if (trigger.isConnected && !trigger.disabled) trigger.focus();
    }
  }, [modeOpen, diffOpen, confirmation]);
  const review = state.review, artifact = state.artifact;
  const current = state.phase?.current, writer = state.phase?.writer;
  const enabled = canWrite && !state.busy && !state.loading && !state.error && !review?.read_only_reason;
  const consumer = current?.phase === "consumer";
  const sameVersion = !!artifact && artifact.write_revision === review?.preparation?.write_revision;
  const isolated = !!review?.preparation;
  const action = state.action;
  function openMode() { focusReturn.current = modeTrigger.current; setConfirmation(null); setDiffOpen(false); setMode(review?.selection?.request.selection_source === "agent" ? "auto" : review?.selection?.request.mode ?? "auto"); setBaseline(review?.selection?.request.baseline_source ?? "git_head"); setReason(""); setModeOpen(true); }
  function openDiff() { focusReturn.current = diffTrigger.current; setConfirmation(null); setModeOpen(false); setDiffOpen(true); }
  function openConfirm(kind: "integrate" | "discard", target: PeerWorkspaceArtifact) { confirmTrigger.current = kind === "integrate" ? integrateTrigger.current : discardTrigger.current; focusReturn.current = confirmTrigger.current; setModeOpen(false); setDiffOpen(false); setConfirmation({ kind, artifact: target }); }
  return <section className="peer-ws" aria-label="成员工作区">
    <div className="peer-ws-heading"><h3>工作区</h3><Button variant="outline" size="sm" disabled={!enabled || !review?.capabilities.can_select || !state.quiet} ref={modeTrigger} onClick={openMode}>工作模式</Button></div>
    {state.loading && <p role="status">正在读取工作区…</p>}
    {state.error && <div role="alert"><p>{state.error}</p><Button variant="outline" size="sm" onClick={state.reload}>重试读取</Button></div>}
    {review && <>
      {review.read_only_reason && <p role="status" className="peer-ws-note">{review.read_only_reason === "environment_binding_changed" ? "项目环境已切换，此处展示原执行的冻结工作区记录，仅供查看。后续任务使用当前项目环境。" : `此执行记录只读：${review.read_only_reason}`}</p>}
      <dl className="peer-ws-facts"><dt>最终模式</dt><dd>{current?.mode ? modes[current.mode] ?? current.mode : review.preparation ? "独立副本" : "尚未冻结"}</dd><dt>用户要求</dt><dd>{review.user_preference.mode ? modes[review.user_preference.mode] : "未指定"}</dd><dt>Agent 建议</dt><dd>{review.selection ? modes[review.selection.request.suggested_mode] : "未提供"}</dd><dt>选择来源</dt><dd>{review.selection?.request.selection_source ? sources[review.selection.request.selection_source] : "未提供"}</dd><dt>项目权限</dt><dd>{review.project_access === "write" ? "可写" : review.project_access === "read" ? "只读" : "未关联项目"}</dd><dt>当前阶段</dt><dd>{current ? `${phases[current.phase]} · ${current.status}` : "尚未开始"}</dd><dt>基线</dt><dd>{["shared", "shared_read_only"].includes(current?.mode ?? "") ? "不适用（共享模式）" : baselines[review.preparation?.baseline_source ?? current?.baseline_source ?? ""] ?? "尚未冻结"}</dd><dt>工作目录</dt><dd>{review.preparation?.directory ?? (current?.mode === "shared" ? "项目共享目录" : "尚未准备")}</dd></dl>
      {current && <p className="peer-ws-note">当前 {phases[current.phase]} Run：<code data-current-workspace-run>{current.run_id ?? "尚未开始"}</code>{writer && writer.run_id !== current.run_id && <>；来源写入 Run：<code data-source-writer-run>{writer.run_id}</code>（{writer.status}）</>}</p>}
      {!!state.phase && (state.phase.history.length > 0 || !!current) && <details><summary>阶段记录</summary><ul>{[...(current ? [current] : []), ...state.phase.history].map(value => <li key={`${value.segment_id}:${value.phase_index}`}><span>{phases[value.phase]} · {value.status}{value.is_current ? " · 当前" : " · 历史只读"}</span>{value.run_id && onInspectPhase && <Button variant="outline" size="sm" onClick={() => onInspectPhase(value)}>查看{value.is_current ? "当前" : "历史"}运行</Button>}</li>)}</ul></details>}
      <div className="peer-ws-actions"><Button variant="outline" size="sm" disabled={!enabled || !review.capabilities.can_collect || !consumer || !state.quiet || !isolated} onClick={() => void state.collect()}>收集产物</Button><Button variant="outline" size="sm" disabled={!artifact || state.loading || !!state.error} ref={diffTrigger} onClick={openDiff}>查看差异</Button><Button variant="outline" size="sm" disabled={!enabled || !review.capabilities.can_integrate || !consumer || !state.quiet || !sameVersion || review.project_access !== "write"} ref={integrateTrigger} onClick={() => { if (artifact) openConfirm("integrate", artifact); }}>请求整合</Button><Button variant="outline" size="sm" disabled={!enabled || !review.capabilities.can_discard || !consumer || !state.quiet || !sameVersion || review.project_access !== "write"} ref={discardTrigger} onClick={() => { if (artifact) openConfirm("discard", artifact); }}>请求丢弃</Button></div>
      {!isolated && current?.mode === "shared" && <p className="peer-ws-note">共享模式按项目权限直接访问项目目录。</p>}
      {!!review.artifacts.length && <label className="peer-ws-field">产物<select aria-label="选择工作区产物" value={artifact?.id ?? ""} onChange={event => state.chooseArtifact(event.target.value)}>{review.artifacts.map(value => <option key={value.id} value={value.id}>{value.id}{value.recovery_kind ? ` · ${value.recovery_kind === "remaining" ? "剩余补丁" : "重新审阅当前内容"}` : ""}</option>)}</select></label>}
      {artifact?.recovery_kind && <p className="peer-ws-note">{artifact.recovery_kind === "remaining" ? "部分整合后生成的剩余产物。" : "部分整合后来源内容已变化，请重新审阅当前内容。"} 原动作：<code>{artifact.recovery_from_action_id}</code></p>}
      {Object.entries(review.capabilities.blocked_reasons).length > 0 && <details><summary>当前操作条件</summary><dl className="peer-ws-facts">{Object.entries(review.capabilities.blocked_reasons).map(([key, value]) => <div className="peer-ws-fact-row" key={key}><dt>{{ can_select: "模式选择", can_collect: "收集产物", can_integrate: "整合", can_discard: "丢弃", can_approve: "审批" }[key] ?? key}</dt><dd>{value}</dd></div>)}</dl></details>}
      {action && <section className="peer-ws-result" aria-label="工作区动作结果" data-action-state={action.state}><h4>{action.request.kind === "integrate" ? "整合" : "丢弃"}动作 · {{ accepted: "等待处理", completed: "已完成", failed: "未完成", unknown: "结果未知" }[action.state]}</h4><code>{action.id}</code>{action.state === "unknown" && <p>保留原动作，读取状态确认结果。</p>}{action.outcome && <><p>{action.outcome.code ?? action.outcome.state}</p>{action.outcome.applied.length > 0 && <p>已应用：{action.outcome.applied.join("、")}</p>}{action.outcome.pending.length > 0 && <p>待处理：{action.outcome.pending.join("、")}</p>}{!!action.outcome.conflicts?.length && <p>冲突（保留双方）：{action.outcome.conflicts.join("、")}</p>}</>}<div className="peer-ws-actions"><Button variant="outline" size="sm" onClick={() => void state.observe(action)}>{action.state === "unknown" ? "读取原动作结果" : "刷新动作状态"}</Button>{action.state === "accepted" && action.operation_session_id && action.operation_turn_id && action.operation_run_id && <Button variant="outline" size="sm" onClick={() => void state.loadApprovals(action)}>查看动作审批</Button>}</div>{state.approvalAction?.id === action.id && action.state === "accepted" && <div className="workbench-shell peer-ws-approvals">{state.approvals.map(approval => <ToolCallCard key={`${action.id}:${approval.request_id}`} tool={{ type: "tool", key: approval.request_id, callId: approval.call_id, stepIndex: 0, name: approval.name, state: "approval", arguments: approval.arguments, approval, resultAvailable: false }} canApprove={canApprove && review.capabilities.can_approve} canAllowSession={false} busy={state.busy} pending={false} onInspect={state.reload} onDecision={allow => { void state.approve(approval, allow); }}/>)}</div>}</section>}
    </>}
    {state.receipt && <p role="status" className="peer-ws-note">{state.receipt}</p>}
    <Dialog open={modeOpen} onOpenChange={setModeOpen}>
      <ChildPopup heading={modeHeading} trigger={modeTrigger}>
        <DialogHeader><DialogTitle ref={modeHeading} tabIndex={-1}>工作模式与基线</DialogTitle></DialogHeader>
        <form className="peer-ws-dialog-body" onSubmit={async event => {
          event.preventDefault();
          if (await state.selectMode({ mode, ...(mode !== "shared" ? { baseline_source: baseline } : {}), reason: reason.trim(), access: review?.selection?.request.access ?? review?.project_access ?? "read", suggested_mode: review?.selection?.request.suggested_mode ?? "shared", stable_input: review?.selection?.request.stable_input ?? false })) setModeOpen(false);
        }}>
          <label className="peer-ws-field">工作模式<select value={mode} onChange={event => setMode(event.target.value as typeof mode)}><option value="auto">自动选择工作区</option><option value="shared">共享项目目录</option><option value="isolated">独立副本</option></select></label>
          <p className="peer-ws-note">自动模式由模型选择工作方式。共享模式直接访问项目；独立副本中的修改须经过整合才进入项目。操作是否需要确认，由执行策略决定。</p>
          <label className="peer-ws-field">基线<select value={baseline} disabled={mode === "shared"} onChange={event => setBaseline(event.target.value as typeof baseline)}><option value="git_head">干净 HEAD（缺少仓库时自动初始化）</option><option value="working_tree" disabled={!review?.user_preference.working_tree_allowed}>当前真人消息要求的未提交改动</option></select></label>
          <label className="peer-ws-field">备注（可选）<textarea rows={2} maxLength={2048} value={reason} onChange={event => setReason(event.target.value)}/></label>
          {state.receipt && <p role="status">{state.receipt}</p>}
          <div className="peer-ws-actions"><Button variant="outline" type="button" onClick={() => setModeOpen(false)}>取消</Button><Button variant="outline" type="submit" disabled={!enabled || !review?.capabilities.can_select}>保存工作模式</Button></div>
        </form>
      </ChildPopup>
    </Dialog>
    <Dialog open={diffOpen && !!artifact} onOpenChange={setDiffOpen}><ChildPopup diff heading={diffHeading} trigger={diffTrigger}><DialogHeader><DialogTitle ref={diffHeading} tabIndex={-1}>工作区产物差异</DialogTitle></DialogHeader><div className="peer-ws-dialog-body">{artifact?.patch.truncated && <p role="status">产物差异未完整收集，请先处理收集限制。</p>}{artifact?.patch.changes.map(change => <section key={change.path}><h4>{change.path} · {change.kind}</h4><p className="peer-ws-note">原 SHA：<code>{change.base_sha256 ?? "原文件不存在"}</code>；新 SHA：<code>{change.result_sha256 ?? "副本文件不存在"}</code></p>{change.binary ? <p>二进制文件</p> : <pre>{change.diff ?? change.content ?? "无文本差异"}</pre>}{change.diff_truncated && <p>差异已截断，可读取双方当前内容。</p>}<Button variant="outline" size="sm" disabled={!!review?.read_only_reason} onClick={() => void state.readFile(change.path)}>读取项目与副本内容</Button>{state.files.path === change.path && <div className="peer-ws-file-sides">{state.files.loading ? <p role="status">正在读取双方内容…</p> : state.files.error ? <p role="alert">{state.files.error}</p> : <><div><h4>项目当前内容</h4><pre data-source-current>{text(state.files.source)}</pre></div><div><h4>副本当前内容</h4><pre data-copy-content>{text(state.files.copy)}</pre></div></>}</div>}</section>)}</div><Button variant="outline" onClick={() => setDiffOpen(false)}>返回产物</Button></ChildPopup></Dialog>
    <Dialog open={!!confirmation} onOpenChange={open => { if (!open) setConfirmation(null); }}><ChildPopup heading={confirmHeading} trigger={confirmTrigger}><DialogHeader><DialogTitle ref={confirmHeading} tabIndex={-1}>{confirmation?.kind === "integrate" ? "请求整合此产物？" : "请求丢弃此产物？"}</DialogTitle></DialogHeader><p>{confirmation?.kind === "integrate" ? "将此版本产物提交给宿主建立整合动作；项目变更仍需处理该动作审批。" : "将此版本副本产物提交给宿主建立丢弃动作；仍需处理该动作审批。"}</p><code>{confirmation?.artifact.id}</code>{state.receipt && <p role="status">{state.receipt}</p>}<div className="peer-ws-actions"><Button variant="outline" onClick={() => setConfirmation(null)}>取消</Button><Button variant="outline" disabled={!enabled || !state.quiet} onClick={async () => { if (confirmation && await state.requestAction(confirmation.kind, confirmation.artifact)) setConfirmation(null); }}>建立{confirmation?.kind === "integrate" ? "整合" : "丢弃"}请求</Button></div></ChildPopup></Dialog>
  </section>;
}
