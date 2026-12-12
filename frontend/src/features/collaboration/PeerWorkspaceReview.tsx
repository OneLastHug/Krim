import { useCallback, useLayoutEffect, useMemo, useRef, useState, type ReactNode, type RefObject } from "react";
import { Dialog as NativeDialog } from "@base-ui/react/dialog";
import { ChevronDown, ChevronRight, X } from "lucide-react";
import type { PeerWorkspaceState } from "../../hooks/use-peer-workspace";
import type { PeerFileChange, PeerWorkspaceArtifact } from "../../lib/peer-workspace-contracts";
import { Button } from "../../components/ui/button";
import { Dialog, DialogHeader, DialogOverlay, DialogPortal, DialogTitle } from "../../components/ui/dialog";
import { ToolCallCard } from "../../components/ToolCallCard";
import "./peer-workspace-review.css";

const modes: Record<string, string> = {
  adaptive: "智能",
  auto: "自动",
  shared: "共享",
  isolated: "独立副本",
  shared_read_only: "共享",
  isolated_write: "独立副本",
};
const phases: Record<string, string> = { planning: "只读规划", writer: "写入执行", consumer: "只读审阅" };
const baselines: Record<string, string> = { git_head: "干净 HEAD", working_tree: "本地未提交改动 (working_tree)" };
const sources: Record<string, string> = { user: "用户要求", stored: "已存选择", agent: "Agent 建议", default: "默认" };

function text(bytes: Uint8Array | null): string {
  if (bytes === null) return "文件不存在";
  if (bytes.includes(0)) return "二进制文件，无法显示文本。";
  try { return new TextDecoder("utf-8", { fatal: true }).decode(bytes); } catch { return "此文件不是 UTF-8 文本。"; }
}

export function computeChangeStats(change: PeerFileChange): { added: number; removed: number } {
  const raw = change.diff ?? change.content ?? "";
  if (!raw) return { added: 0, removed: 0 };
  if (!change.diff && change.content) {
    const count = raw.split("\n").length;
    return change.kind === "removed" ? { added: 0, removed: count } : { added: count, removed: 0 };
  }
  let added = 0;
  let removed = 0;
  for (const line of raw.split("\n")) {
    if (line.startsWith("+++") || line.startsWith("---")) continue;
    if (line.startsWith("+")) added += 1;
    else if (line.startsWith("-")) removed += 1;
  }
  return { added, removed };
}

export function DiffCodeBlock({ change }: { change: PeerFileChange }) {
  const lines = useMemo(() => {
    const raw = change.diff ?? change.content ?? "";
    if (!raw) return [];
    const out: { kind: "hunk" | "add" | "del" | "ctx"; ln: string; text: string }[] = [];
    if (!change.diff && change.content) {
      const kind = change.kind === "removed" ? "del" : "add";
      const prefix = kind === "del" ? "-" : "+";
      raw.split("\n").forEach((line, idx) => {
        out.push({ kind, ln: String(idx + 1), text: `${prefix}${line}` });
      });
      return out;
    }
    let oldLn = 0;
    let newLn = 0;
    for (const line of raw.split("\n")) {
      if (line.startsWith("+++") || line.startsWith("---")) continue;
      if (line.startsWith("@@")) {
        const m = /@@ -(\d+)(?:,\d+)? \+(\d+)(?:,\d+)? @@/.exec(line);
        if (m) {
          oldLn = Number(m[1]);
          newLn = Number(m[2]);
        }
        out.push({ kind: "hunk", ln: "", text: line });
      } else if (line.startsWith("+")) {
        out.push({ kind: "add", ln: newLn > 0 ? String(newLn++) : "", text: line });
      } else if (line.startsWith("-")) {
        out.push({ kind: "del", ln: oldLn > 0 ? String(oldLn++) : "", text: line });
      } else {
        const ln = newLn > 0 ? String(newLn++) : oldLn > 0 ? String(oldLn++) : "";
        if (oldLn > 0 && newLn > 0) oldLn += 1;
        out.push({ kind: "ctx", ln, text: line });
      }
    }
    return out;
  }, [change]);

  if (change.binary) {
    return <p className="peer-ws-note" style={{ padding: "8px 10px" }}>二进制文件</p>;
  }
  if (!lines.length) {
    return <p className="peer-ws-note" style={{ padding: "8px 10px" }}>无文本差异</p>;
  }
  return (
    <div className="peer-diff-code">
      {lines.map((row, idx) => (
        <div key={idx} className={`peer-diff-line${row.kind !== "ctx" ? ` is-${row.kind}` : ""}`}>
          <span className="peer-diff-ln">{row.ln}</span>
          <span className="peer-diff-text">{row.text}</span>
        </div>
      ))}
    </div>
  );
}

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

export function PeerWorkspaceReview({
  state,
  canWrite,
  canApprove,
  section = "all",
  onInspectPhase,
}: {
  state: PeerWorkspaceState;
  canWrite: boolean;
  canApprove: boolean;
  section?: "all" | "diff" | "config";
  onInspectPhase?: (phase: NonNullable<PeerWorkspaceState["phase"]>["history"][number]) => void;
}) {
  const [modeOpen, setModeOpen] = useState(false);
  const [mode, setMode] = useState<"adaptive" | "auto" | "shared" | "isolated">("adaptive");
  const [baseline, setBaseline] = useState<"git_head" | "working_tree">("git_head");
  const [reason, setReason] = useState("");
  const [collapsedFiles, setCollapsedFiles] = useState<Record<string, boolean>>({});
  const [confirmation, setConfirmation] = useState<{ kind: "integrate" | "discard"; artifact: PeerWorkspaceArtifact } | null>(null);
  const modeTrigger = useRef<HTMLButtonElement | null>(null);
  const integrateTrigger = useRef<HTMLButtonElement | null>(null);
  const discardTrigger = useRef<HTMLButtonElement | null>(null);
  const modeHeading = useRef<HTMLHeadingElement | null>(null);
  const confirmHeading = useRef<HTMLHeadingElement | null>(null);
  const confirmTrigger = useRef<HTMLButtonElement | null>(null);
  const focusReturn = useRef<HTMLButtonElement | null>(null);

  useLayoutEffect(() => {
    const activeHeading = modeOpen ? modeHeading.current : confirmation ? confirmHeading.current : null;
    if (activeHeading) activeHeading.focus();
    else if (!modeOpen && !confirmation && focusReturn.current) {
      const trigger = focusReturn.current; focusReturn.current = null;
      if (trigger.isConnected && !trigger.disabled) trigger.focus();
    }
  }, [modeOpen, confirmation]);

  const review = state.review;
  const artifact = state.artifact;
  const current = state.phase?.current;
  const writer = state.phase?.writer;
  const enabled = canWrite && !state.busy && !state.loading && !state.error && !review?.read_only_reason;
  const readyForArtifactOps = current?.phase === "consumer" || review?.preparation?.phase === "ready";
  const sameVersion = !!artifact && artifact.write_revision === review?.preparation?.write_revision;
  const isolated = !!review?.preparation;
  const action = state.action;

  const storedMode = review?.selection?.request.selection_source === "agent"
    ? "adaptive"
    : (review?.selection?.request.mode ?? "adaptive");
  const storedBaseline = review?.selection?.request.baseline_source ?? "git_head";

  const totals = useMemo(() => {
    if (!artifact) return { files: 0, added: 0, removed: 0 };
    let added = 0;
    let removed = 0;
    for (const c of artifact.patch.changes) {
      const s = computeChangeStats(c);
      added += s.added;
      removed += s.removed;
    }
    return { files: artifact.patch.changes.length, added, removed };
  }, [artifact]);

  function openMode() {
    focusReturn.current = modeTrigger.current;
    setConfirmation(null);
    setMode(storedMode);
    setBaseline(storedBaseline);
    setReason("");
    setModeOpen(true);
  }

  function openConfirm(kind: "integrate" | "discard", target: PeerWorkspaceArtifact) {
    confirmTrigger.current = kind === "integrate" ? integrateTrigger.current : discardTrigger.current;
    focusReturn.current = confirmTrigger.current;
    setModeOpen(false);
    setConfirmation({ kind, artifact: target });
  }

  async function quickSelectMode(nextMode: "adaptive" | "shared" | "isolated", nextBaseline: "git_head" | "working_tree" = storedBaseline) {
    if (!enabled || !review?.capabilities.can_select || !state.quiet) return;
    await state.selectMode({
      mode: nextMode,
      ...(nextMode !== "shared" ? { baseline_source: nextBaseline } : {}),
      reason: `工作模式切换为 ${modes[nextMode] ?? nextMode}`,
      access: review.selection?.request.access ?? (review.project_access === "write" ? "write" : "read"),
      suggested_mode: nextMode === "isolated" ? "isolated" : "shared",
      stable_input: review.selection?.request.stable_input ?? false,
    });
  }

  const showDiff = section === "all" || section === "diff";
  const showConfig = section === "all" || section === "config";

  return (
    <section className="peer-ws" aria-label={section === "config" ? "工作区配置" : "成员工作区"}>
      {state.loading && <p role="status" className="peer-ws-note">正在读取工作区…</p>}
      {state.error && (
        <div role="alert" className="peer-ws-error">
          <p>{state.error}</p>
          <Button variant="outline" size="sm" onClick={state.reload}>重试读取</Button>
        </div>
      )}

      {review && (
        <>
          {review.read_only_reason && (
            <p role="status" className="peer-ws-note">
              {review.read_only_reason === "environment_binding_changed"
                ? "项目环境已切换，此记录仅供只读查看。"
                : `此执行记录只读：${review.read_only_reason}`}
            </p>
          )}

          {showConfig && (
            <div className="peer-ws-config-block">
              <div className="peer-ws-heading">
                <h3>工作区隔离模式</h3>
                <Button
                  variant="outline"
                  size="sm"
                  disabled={!enabled || !review.capabilities.can_select || !state.quiet}
                  ref={modeTrigger}
                  onClick={openMode}
                >
                  工作模式
                </Button>
              </div>
              <div className="peer-seg-ctrl" role="radiogroup" aria-label="工作区隔离模式">
                {([
                  ["adaptive", "智能"],
                  ["shared", "始终共享"],
                  ["isolated", "始终独立副本"],
                ] as const).map(([value, label]) => {
                  const active = storedMode === value || (value === "adaptive" && storedMode === "auto");
                  return (
                    <button
                      key={value}
                      type="button"
                      role="radio"
                      aria-checked={active}
                      className={`peer-seg-btn${active ? " is-active" : ""}`}
                      disabled={!enabled || !review.capabilities.can_select || !state.quiet}
                      onClick={() => void quickSelectMode(value)}
                    >
                      {label}
                    </button>
                  );
                })}
              </div>
              <label className="peer-check-row">
                <input
                  type="checkbox"
                  checked={storedBaseline === "working_tree"}
                  disabled={!enabled || !review.capabilities.can_select || !state.quiet || storedMode === "shared"}
                  onChange={event => {
                    const nextBase = event.target.checked ? "working_tree" : "git_head";
                    const targetMode = storedMode === "shared" ? "isolated" : (storedMode === "auto" ? "adaptive" : storedMode);
                    void quickSelectMode(targetMode, nextBase);
                  }}
                />
                <span>本次副本基于本地未提交改动（working_tree）</span>
              </label>

              <dl className="peer-ws-facts">
                <dt>最终模式</dt>
                <dd>{current?.mode ? modes[current.mode] ?? current.mode : review.preparation ? "独立副本" : modes[storedMode] ?? "智能"}</dd>
                <dt>选择来源</dt>
                <dd>{review.selection?.request.selection_source ? sources[review.selection.request.selection_source] : "默认"}</dd>
                <dt>项目权限</dt>
                <dd>{review.project_access === "write" ? "可写" : review.project_access === "read" ? "只读" : "未关联项目"}</dd>
                <dt>基线来源</dt>
                <dd>{["shared", "shared_read_only"].includes(current?.mode ?? "") ? "共享目录" : baselines[review.preparation?.baseline_source ?? current?.baseline_source ?? storedBaseline] ?? "git_head"}</dd>
                <dt>工作目录</dt>
                <dd>{review.preparation?.directory ?? (current?.mode === "shared" ? "项目共享目录" : "按并发自适应")}</dd>
              </dl>

              {current && (
                <p className="peer-ws-note">
                  当前 {phases[current.phase]} Run：<code data-current-workspace-run>{current.run_id ?? "尚未开始"}</code>
                  {writer && writer.run_id !== current.run_id && <>；写入 Run：<code data-source-writer-run>{writer.run_id}</code>（{writer.status}）</>}
                </p>
              )}

              {!!state.phase && (state.phase.history.length > 0 || !!current) && (
                <details>
                  <summary>阶段记录</summary>
                  <ul>
                    {[...(current ? [current] : []), ...state.phase.history].map(value => (
                      <li key={`${value.segment_id}:${value.phase_index}`}>
                        <span>{phases[value.phase]} · {value.status}{value.is_current ? " · 当前" : " · 历史只读"}</span>
                        {value.run_id && onInspectPhase && (
                          <Button variant="outline" size="sm" onClick={() => onInspectPhase(value)}>
                            查看{value.is_current ? "当前" : "历史"}运行
                          </Button>
                        )}
                      </li>
                    ))}
                  </ul>
                </details>
              )}
            </div>
          )}

          {showDiff && (
            <div className="peer-ws-diff-block">
              <div className="peer-diff-summary">
                <div className="peer-diff-stats">
                  <span>{artifact ? `${totals.files} 个文件` : isolated ? "待收集变更" : "共享直改（无独立副本）"}</span>
                  {artifact && (
                    <>
                      <span className="peer-stat-add">+{totals.added}</span>
                      <span className="peer-stat-del">-{totals.removed}</span>
                    </>
                  )}
                </div>
                <div className="peer-diff-actions">
                  {isolated && (
                    <Button
                      variant="outline"
                      size="sm"
                      disabled={!enabled || !review.capabilities.can_collect || !readyForArtifactOps || !state.quiet}
                      onClick={() => void state.collect()}
                    >
                      {artifact ? "重新收集" : "收集变更"}
                    </Button>
                  )}
                  {artifact && (
                    <>
                      <Button
                        variant="outline"
                        size="sm"
                        className="peer-btn-danger-outline"
                        disabled={!enabled || !review.capabilities.can_discard || !readyForArtifactOps || !state.quiet || !sameVersion || review.project_access !== "write"}
                        ref={discardTrigger}
                        onClick={() => openConfirm("discard", artifact)}
                      >
                        放弃副本
                      </Button>
                      <Button
                        variant="default"
                        size="sm"
                        disabled={!enabled || !review.capabilities.can_integrate || !readyForArtifactOps || !state.quiet || !sameVersion || review.project_access !== "write"}
                        ref={integrateTrigger}
                        onClick={() => openConfirm("integrate", artifact)}
                      >
                        合并到项目
                      </Button>
                    </>
                  )}
                </div>
              </div>

              {!!review.artifacts.length && (review.artifacts.length > 1 || artifact?.recovery_kind === "remaining") && (
                <label className="peer-ws-field">
                  产物版本
                  <select
                    aria-label="选择工作区产物"
                    value={artifact?.id ?? ""}
                    onChange={event => state.chooseArtifact(event.target.value)}
                  >
                    {review.artifacts.map(value => (
                      <option key={value.id} value={value.id}>
                        {value.id}{value.recovery_kind ? ` · ${value.recovery_kind === "remaining" ? "剩余补丁" : "重新审阅当前内容"}` : ""}
                      </option>
                    ))}
                  </select>
                </label>
              )}

              {artifact?.patch.truncated && (
                <p role="status" className="peer-ws-note">产物差异未完整收集，部分大文件已省略。</p>
              )}

              {artifact && artifact.patch.changes.length === 0 && (
                <p className="peer-ws-note">当前副本暂无文件修改。</p>
              )}

              {artifact?.patch.changes.map(change => {
                const stats = computeChangeStats(change);
                const collapsed = Boolean(collapsedFiles[change.path]);
                return (
                  <div key={change.path} className="peer-diff-file">
                    <button
                      type="button"
                      className="peer-diff-file-head"
                      onClick={() => setCollapsedFiles(prev => ({ ...prev, [change.path]: !prev[change.path] }))}
                    >
                      {collapsed ? <ChevronRight size={13} aria-hidden="true" /> : <ChevronDown size={13} aria-hidden="true" />}
                      <span className="peer-diff-file-path">{change.path}</span>
                      <span className="peer-diff-kind">{change.kind}</span>
                      {stats.added > 0 && <span className="peer-stat-add">+{stats.added}</span>}
                      {stats.removed > 0 && <span className="peer-stat-del">-{stats.removed}</span>}
                    </button>
                    {!collapsed && (
                      <>
                        <DiffCodeBlock change={change} />
                        {(change.diff_truncated || artifact.recovery_kind === "remaining" || action?.outcome?.code === "workspace_conflict") && (
                          <div className="peer-diff-file-foot">
                            <Button
                              variant="outline"
                              size="sm"
                              disabled={!!review.read_only_reason}
                              onClick={() => void state.readFile(change.path)}
                            >
                              读取项目与副本全文
                            </Button>
                          </div>
                        )}
                        {state.files.path === change.path && (
                          <div className="peer-ws-file-sides">
                            {state.files.loading ? (
                              <p role="status">正在读取双方内容…</p>
                            ) : state.files.error ? (
                              <p role="alert">{state.files.error}</p>
                            ) : (
                              <>
                                <div><h4>项目当前内容</h4><pre data-source-current>{text(state.files.source)}</pre></div>
                                <div><h4>副本当前内容</h4><pre data-copy-content>{text(state.files.copy)}</pre></div>
                              </>
                            )}
                          </div>
                        )}
                      </>
                    )}
                  </div>
                );
              })}

              {action && (
                <section className="peer-ws-result" aria-label="工作区动作结果" data-action-state={action.state}>
                  <h4>{action.request.kind === "integrate" ? "合并" : "放弃"}动作 · {{ accepted: "处理中", completed: "已完成", failed: "未完成", unknown: "结果未知" }[action.state]}</h4>
                  <code>{action.id}</code>
                  {action.outcome && (
                    <>
                      <p>{action.outcome.code ?? action.outcome.state}</p>
                      {action.outcome.applied.length > 0 && <p>已应用：{action.outcome.applied.join("、")}</p>}
                      {action.outcome.pending.length > 0 && <p>待处理：{action.outcome.pending.join("、")}</p>}
                      {!!action.outcome.conflicts?.length && <p>冲突（保留双方）：{action.outcome.conflicts.join("、")}</p>}
                    </>
                  )}
                  <div className="peer-ws-actions">
                    <Button variant="outline" size="sm" onClick={() => void state.observe(action)}>
                      {action.state === "unknown" ? "核实原动作结果" : "刷新状态"}
                    </Button>
                    {action.state === "accepted" && action.operation_session_id && action.operation_turn_id && action.operation_run_id && (
                      <Button variant="outline" size="sm" onClick={() => void state.loadApprovals(action)}>查看动作审批</Button>
                    )}
                  </div>
                  {state.approvalAction?.id === action.id && action.state === "accepted" && (
                    <div className="workbench-shell peer-ws-approvals">
                      {state.approvals.map(approval => (
                        <ToolCallCard
                          key={`${action.id}:${approval.request_id}`}
                          tool={{ type: "tool", key: approval.request_id, callId: approval.call_id, stepIndex: 0, name: approval.name, state: "approval", arguments: approval.arguments, approval, resultAvailable: false }}
                          canApprove={canApprove && review.capabilities.can_approve}
                          canAllowSession={false}
                          busy={state.busy}
                          pending={false}
                          onInspect={state.reload}
                          onDecision={allow => { void state.approve(approval, allow); }}
                        />
                      ))}
                    </div>
                  )}
                </section>
              )}

            </div>
          )}
        </>
      )}

      {state.receipt && <p role="status" className="peer-ws-note">{state.receipt}</p>}

      <Dialog open={modeOpen} onOpenChange={setModeOpen}>
        <ChildPopup heading={modeHeading} trigger={modeTrigger}>
          <DialogHeader><DialogTitle ref={modeHeading} tabIndex={-1}>工作模式与基线</DialogTitle></DialogHeader>
          <form
            className="peer-ws-dialog-body"
            onSubmit={async event => {
              event.preventDefault();
              if (await state.selectMode({
                mode,
                ...(mode !== "shared" ? { baseline_source: baseline } : {}),
                reason: reason.trim(),
                access: review?.selection?.request.access ?? (review?.project_access === "write" ? "write" : "read"),
                suggested_mode: mode === "isolated" ? "isolated" : "shared",
                stable_input: review?.selection?.request.stable_input ?? false,
              })) setModeOpen(false);
            }}
          >
            <label className="peer-ws-field">
              工作模式
              <select value={mode} onChange={event => setMode(event.target.value as typeof mode)}>
                <option value="adaptive">智能（默认并发自适应）</option>
                <option value="shared">始终共享项目目录</option>
                <option value="isolated">始终独立副本</option>
              </select>
            </label>
            <label className="peer-ws-field">
              副本基线
              <select value={baseline} disabled={mode === "shared"} onChange={event => setBaseline(event.target.value as typeof baseline)}>
                <option value="git_head">干净 HEAD（git_head）</option>
                <option value="working_tree">本地未提交改动（working_tree）</option>
              </select>
            </label>
            <label className="peer-ws-field">
              备注（可选）
              <textarea rows={2} maxLength={2048} value={reason} onChange={event => setReason(event.target.value)} />
            </label>
            {state.receipt && <p role="status">{state.receipt}</p>}
            <div className="peer-ws-actions">
              <Button variant="outline" type="button" onClick={() => setModeOpen(false)}>取消</Button>
              <Button variant="default" type="submit" disabled={!enabled || !review?.capabilities.can_select}>保存工作模式</Button>
            </div>
          </form>
        </ChildPopup>
      </Dialog>

      <Dialog open={!!confirmation} onOpenChange={open => { if (!open) setConfirmation(null); }}>
        <ChildPopup heading={confirmHeading} trigger={confirmTrigger}>
          <DialogHeader>
            <DialogTitle ref={confirmHeading} tabIndex={-1}>
              {confirmation?.kind === "integrate" ? "确认合并到主项目？" : "确认放弃当前副本？"}
            </DialogTitle>
          </DialogHeader>
          <code>{confirmation?.artifact.id}</code>
          {state.receipt && <p role="status">{state.receipt}</p>}
          <div className="peer-ws-actions">
            <Button variant="outline" onClick={() => setConfirmation(null)}>取消</Button>
            <Button
              variant="default"
              disabled={!enabled || !state.quiet}
              onClick={async () => {
                if (confirmation && await state.requestAction(confirmation.kind, confirmation.artifact)) {
                  setConfirmation(null);
                }
              }}
            >
              {confirmation?.kind === "integrate" ? "确认合并" : "确认放弃"}
            </Button>
          </div>
        </ChildPopup>
      </Dialog>
    </section>
  );
}
