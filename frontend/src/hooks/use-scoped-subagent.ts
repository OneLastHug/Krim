import { useCallback, useEffect, useRef, useState } from "react";
import { RequestError, request } from "../api";
import { chatReason } from "../lib/copy";
import { parseActor, parseSession } from "../lib/session-contracts";
import { readSubagentDetail } from "../lib/subagent-client";
import { sendHostSubagentFollowup } from "../lib/subagent-host-client";
import {
  answerScopedInteraction, cancelScopedInteraction, controlScopedChild,
  readScopedChildHistory, readScopedChildScope, readScopedRunApprovals,
  readScopedRunEvents, readScopedRunInteractions, readScopedRunTrace, readScopedRunValue,
  replyScopedChildApproval, sendScopedChildMessage,
} from "../lib/subagent-scoped-client";
import type { ScopedChildHandle, ScopedHistoryPage, ScopedRunRow, SubagentScope } from "../lib/subagent-scoped-contracts";
import type { SubagentEvent, SubagentRun, WakeMode } from "../lib/subagent-contracts";
import type { ApprovalRecord } from "../lib/session-presentation";
import type { InteractionAnswerBody, InteractionCancelBody, InteractionRequest, InteractionState } from "../lib/interaction-contracts";
import type { TraceDetail } from "../lib/trace-contracts";

export interface ScopedSubagentTarget {
  workspace: string;
  sessionId: string;
  agentId: string;
  rootTurnId?: string;
  /** Local parent identity/visibility epoch; never submitted as authority. */
  identityKey: string;
  principal?: { id: string; generation: number };
}
export interface ChildOperationTarget extends ScopedChildHandle { runId: string | null }
interface View {
  identity: string;
  scope: SubagentScope | null;
  runs: ScopedRunRow[];
  nextCursor: string | null;
  run: SubagentRun | null;
  events: SubagentEvent[];
  eventCursor: string | null;
  approvals: ApprovalRecord[];
  interactions: InteractionState | null;
  trace: TraceDetail | null;
  loading: boolean;
  error: string;
}
const empty = (identity: string): View => ({ identity, scope: null, runs: [], nextCursor: null, run: null, events: [], eventCursor: null, approvals: [], interactions: null, trace: null, loading: true, error: "" });
const rejected = (error: unknown) => error instanceof RequestError && error.status > 0 && error.status < 500;

/** Reads and effects are bound to one actor, parent range, child and selected Run. */
export function useScopedSubagent({ apiKey, target, canWrite, canApprove }: {
  apiKey: string; target: ScopedSubagentTarget; canWrite: boolean; canApprove: boolean;
}) {
  const baseIdentity = JSON.stringify([apiKey, target.identityKey, target.workspace, target.sessionId, target.agentId, target.rootTurnId ?? null, target.principal?.id ?? null, target.principal?.generation ?? null]);
  const [selection, setSelection] = useState<{ identity: string; runId: string | null }>({ identity: baseIdentity, runId: null });
  const selectedId = selection.identity === baseIdentity ? selection.runId : null;
  const identity = JSON.stringify([baseIdentity, selectedId]);
  const live = useRef(identity), epoch = useRef(0), mounted = useRef(false);
  if (live.current !== identity) epoch.current += 1;
  live.current = identity;
  const renderEpoch = epoch.current;
  const permissions = useRef({ canWrite, canApprove }); permissions.current = { canWrite, canApprove };
  const actorRef = useRef<{ identity: string; principal_id: string; generation: number } | null>(null);
  const firstActor = useRef<{ identity: string; principal_id: string; generation: number } | null>(null);
  const [view, setView] = useState<View>(() => empty(identity));
  const latest = useRef(view); latest.current = view;
  const [refresh, setRefresh] = useState(0);
  const [flight, setFlight] = useState("");
  const flightRef = useRef("");
  const [notice, setNotice] = useState({ identity: "", text: "" });
  const [traceError, setTraceError] = useState({ identity: "", text: "" });
  const requestKeys = useRef(new Map<string, string>());
  const historyCursors = useRef<{ identity: string; cursors: string[] }>({ identity: baseIdentity, cursors: [] });
  useEffect(() => { mounted.current = true; return () => { mounted.current = false; }; }, []);
  const reload = useCallback(() => setRefresh(value => value + 1), []);
  const capture = () => {
    const currentEpoch = renderEpoch;
    return () => mounted.current && live.current === identity && epoch.current === currentEpoch;
  };
  const scopeMatches = (scope: SubagentScope, actor?: { principal_id: string; generation: number }) => {
    if (scope.workspace_id !== target.workspace || scope.session_id !== target.sessionId || scope.agent_id !== target.agentId
      || scope.range !== (target.rootTurnId ? "root_turn" : "session")
      || target.rootTurnId && scope.root_turn_id !== target.rootTurnId
      || actor && (scope.principal_id !== actor.principal_id || scope.generation !== actor.generation)) throw new Error("子代理来源与当前身份不一致");
  };

  useEffect(() => {
    const controller = new AbortController(), readEpoch = epoch.current;
    let timer: ReturnType<typeof setTimeout> | undefined;
    const owns = () => !controller.signal.aborted && mounted.current && live.current === identity && epoch.current === readEpoch;
    const query = target.rootTurnId ? { rootTurnId: target.rootTurnId } : {};
    if (historyCursors.current.identity !== baseIdentity) historyCursors.current = { identity: baseIdentity, cursors: [] };
    async function load() {
      try {
        const actor = parseActor(await request("/v2/me", apiKey, undefined, controller.signal));
        if (!owns()) return;
        if (target.principal && (actor.principal_id !== target.principal.id || actor.generation !== target.principal.generation)
          || firstActor.current?.identity === baseIdentity && (firstActor.current.principal_id !== actor.principal_id || firstActor.current.generation !== actor.generation)) throw new RequestError(403, "permission_denied");
        firstActor.current = { identity: baseIdentity, principal_id: actor.principal_id, generation: actor.generation };
        actorRef.current = { identity, principal_id: actor.principal_id, generation: actor.generation };
        const runs: ScopedRunRow[] = [];
        let nextCursor: string | null = null;
        const seenHistoryCursors = new Set<string>();
        do {
          const cursor: string | null = nextCursor;
          if (cursor && seenHistoryCursors.has(cursor)) throw new Error("子运行分页游标重复");
          if (cursor) seenHistoryCursors.add(cursor);
          const page: ScopedHistoryPage<ScopedRunRow> = await readScopedChildHistory(apiKey, target.workspace, target.sessionId, target.agentId, "runs", { ...query, ...(cursor ? { cursor } : {}), limit: 50 }, controller.signal);
          if (!owns()) return;
          scopeMatches(page.scope, actor);
          runs.push(...page.items);
          nextCursor = page.next_cursor;
        } while (nextCursor);
        const ids = new Set<string>();
        for (const row of runs) {
          if (ids.has(row.run_id) || row.agent_id !== target.agentId || row.owner_session_id !== target.sessionId
            || target.rootTurnId && row.owner_turn_id !== target.rootTurnId) throw new Error("子运行归属不一致");
          ids.add(row.run_id);
        }
        // The current scope identifies the active task; history ordering never grants control.
        const currentScope = await readScopedChildScope(apiKey, target.workspace, target.sessionId, target.agentId, query, controller.signal);
        scopeMatches(currentScope, actor);
        const chosen = selectedId ? runs.find(row => row.run_id === selectedId) : [...runs].reverse().find(row => row.task_id === currentScope.task_id && row.activation_id === currentScope.activation_id) ?? runs.at(-1);
        if (selectedId && !chosen) throw new Error("所选子运行已不可见");
        if (!chosen) {
          if (owns()) setView({ ...empty(identity), scope: currentScope, runs, nextCursor, loading: false });
          return;
        }
        const [runValue, events, approvals, interactions] = await Promise.all([
          readScopedRunValue(apiKey, target.workspace, target.sessionId, target.agentId, chosen.run_id, query, controller.signal),
          (async () => {
            let page = await readScopedRunEvents(apiKey, target.workspace, target.sessionId, target.agentId, chosen.run_id, query, controller.signal);
            const events = [...page.events], cursors = new Set<string>();
            while (page.next_cursor) {
              if (!owns()) throw new Error("读取已结束");
              const cursor = page.next_cursor;
              if (cursors.has(cursor)) throw new Error("执行记录分页游标重复");
              cursors.add(cursor);
              page = await readScopedRunEvents(apiKey, target.workspace, target.sessionId, target.agentId, chosen.run_id, { ...query, cursor }, controller.signal);
              scopeMatches(page.scope, actor);
              events.push(...page.events);
            }
            if (new Set(events.map(event => event.seq)).size !== events.length) throw new Error("执行记录重复");
            return { ...page, events };
          })(),
          readScopedRunApprovals(apiKey, target.workspace, target.sessionId, target.agentId, chosen.run_id, query, controller.signal),
          readScopedRunInteractions(apiKey, target.workspace, target.sessionId, target.agentId, chosen.run_id, query, controller.signal),
        ]);
        if (!owns()) return;
        for (const value of [runValue, events, approvals, interactions]) {
          scopeMatches(value.scope, actor);
          if (value.scope.run_id !== chosen.run_id || value.scope.selected?.task_id !== chosen.task_id || value.scope.selected?.activation_id !== chosen.activation_id) throw new Error("子运行来源不一致");
        }
        // No mixed revisions: retry silently on the next poll instead of wiping the live view.
        if (new Set([runValue, events, approvals, interactions].map(value => value.scope.fence)).size !== 1) {
          if (owns()) timer = setTimeout(() => void load(), 600);
          return;
        }
        const terminal = ["completed", "failed", "cancelled", "timed_out"].includes(runValue.run.status)
          && approvals.approvals.length === 0
          && interactions.pending.length === 0;
        setView(previous => ({ identity, scope: runValue.scope, runs, nextCursor, run: runValue.run, events: events.events,
          eventCursor: events.next_cursor, approvals: approvals.approvals.map(approval => ({ ...approval, run_id: runValue.scope.run_id! })), interactions: { mode: interactions.mode, revision: interactions.revision, pending: interactions.pending },
          trace: previous.identity === identity && previous.trace?.run_id === chosen.run_id ? previous.trace : null, loading: false, error: "" }));
        if (owns() && !terminal && document.visibilityState !== "hidden") {
          timer = setTimeout(() => void load(), 2500);
        }
      } catch (error) {
        if (!owns()) return;
        // Clear operational data on every failed read; old permission/handle data cannot remain usable.
        setView({ ...empty(identity), loading: false, error: chatReason(error) });
        if (owns() && document.visibilityState !== "hidden") {
          timer = setTimeout(() => void load(), 2500);
        }
      }
    }
    const onVisible = () => {
      if (document.visibilityState !== "hidden" && owns()) {
        clearTimeout(timer);
        void load();
      }
    };
    document.addEventListener("visibilitychange", onVisible);
    void load();
    return () => {
      document.removeEventListener("visibilitychange", onVisible);
      controller.abort();
      clearTimeout(timer);
    };
  }, [identity, baseIdentity, refresh]);

  const visible = view.identity === identity ? view : empty(identity);
  const operationTarget = (permission: "write" | "approve" = "write"): ChildOperationTarget | null => {
    const scope = visible.scope;
    if (!scope || !scope.activation_id || !scope.task_id) return null;
    const selectedRow = visible.runs.find(row => row.run_id === scope.run_id);
    const latestCurrent = [...visible.runs].reverse().find(row => row.task_id === scope.task_id && row.activation_id === scope.activation_id);
    const currentSelection = !scope.run_id || !!selectedRow && selectedRow.task_id === scope.task_id && selectedRow.activation_id === scope.activation_id && selectedRow.run_id === latestCurrent?.run_id;
    return scope.capabilities[permission] && currentSelection
      ? { fence: scope.fence, activation_id: scope.activation_id, task_id: scope.task_id, runId: scope.run_id } : null;
  };
  const query = target.rootTurnId ? { rootTurnId: target.rootTurnId } : {};
  async function mutate(marker: string, permission: "write" | "approve", expected: ChildOperationTarget, effect: () => Promise<unknown>): Promise<boolean> {
    const owns = capture(), current = latest.current;
    if (!owns() || flightRef.current.startsWith(identity + ":") || current.identity !== identity || current.loading || current.error
      || !permissions.current[permission === "write" ? "canWrite" : "canApprove"]
      || !current.scope?.capabilities[permission] || current.scope.fence !== expected.fence
      || current.scope.activation_id !== expected.activation_id || current.scope.task_id !== expected.task_id
      || current.scope.run_id !== expected.runId) return false;
    const token = `${identity}:${crypto.randomUUID()}`;
    flightRef.current = token; setFlight(token); setNotice({ identity, text: "" });
    try {
      await effect();
      if (!owns()) return false;
      requestKeys.current.delete(identity + marker);
      setView(value => value.identity === identity ? { ...value, scope: null, approvals: [], interactions: null } : value);
      setNotice({ identity, text: "操作已提交，正在读取最新状态。" }); reload();
      window.dispatchEvent(new Event("krim:subagents-changed"));
      return true;
    } catch (error) {
      if (!owns()) return false;
      if (rejected(error)) requestKeys.current.delete(identity + marker);
      setNotice({ identity, text: rejected(error) ? chatReason(error) : "操作结果未确认，请读取状态后用原请求重试。" });
      // Do not retain active controls after an uncertain/failed effect.
      setView(value => value.identity === identity ? { ...value, scope: null, approvals: [], interactions: null } : value);
      reload(); return false;
    } finally {
      if (flightRef.current === token) { flightRef.current = ""; if (owns()) setFlight(""); }
    }
  }
  const keyFor = (marker: string) => {
    const scoped = identity + marker;
    let key = requestKeys.current.get(scoped);
    if (!key) { key = crypto.randomUUID(); requestKeys.current.set(scoped, key); }
    return key;
  };
  async function send(text: string, wake: WakeMode, expected: ChildOperationTarget) {
    const marker = JSON.stringify(["send", expected.activation_id, expected.task_id, expected.runId, text, wake]);
    return mutate(marker, "write", expected, () => sendScopedChildMessage(apiKey, target.workspace, target.sessionId, target.agentId,
      { fence: expected.fence, activation_id: expected.activation_id, task_id: expected.task_id, text, wake, request_key: keyFor(marker) }, { ...query, ...(expected.runId ? { runId: expected.runId } : {}) }));
  }
  const followupRun = visible.runs.find(row => row.run_id === visible.run?.id);
  const latestTaskRun = [...visible.runs].reverse().find(row => row.task_id === visible.scope?.task_id && row.activation_id === visible.scope?.activation_id);
  const canFollowup = canWrite && !visible.loading && !visible.error && !!visible.scope && !!visible.run
    && visible.scope.member_status === "active" && !!followupRun && followupRun.run_id === latestTaskRun?.run_id
    && followupRun.run_id === visible.runs.at(-1)?.run_id
    && followupRun.task_id === visible.scope.task_id && followupRun.activation_id === visible.scope.activation_id
    && ["completed", "failed", "aborted", "interrupted"].includes(visible.run.status);

  async function followup(text: string): Promise<boolean> {
    const owns = capture(), current = latest.current, scope = current.scope, run = current.run;
    if (!owns() || !permissions.current.canWrite || !canFollowup || current.identity !== identity || !scope || !run || !text.trim() || flightRef.current.startsWith(identity + ":")) return false;
    const marker = JSON.stringify(["host-followup", run.id, text]);
    const token = `${identity}:${crypto.randomUUID()}`;
    flightRef.current = token; setFlight(token); setNotice({ identity, text: "" });
    try {
      const actor = parseActor(await request("/v2/me", apiKey));
      if (!owns()) return false;
      if (actor.principal_id !== scope.principal_id || actor.generation !== scope.generation) throw new RequestError(403, "permission_denied");
      const base = `/v2/workspaces/${encodeURIComponent(target.workspace)}/sessions/${encodeURIComponent(target.sessionId)}`;
      const session = parseSession(await request(base, apiKey));
      const fresh = await readScopedChildScope(apiKey, target.workspace, target.sessionId, target.agentId);
      const detail = await readSubagentDetail(apiKey, target.workspace, target.sessionId, target.agentId);
      const after = parseActor(await request("/v2/me", apiKey));
      if (!owns()) return false;
      const membership = after.workspaces.find(value => value.workspace_id === target.workspace);
      if (after.principal_id !== actor.principal_id || after.generation !== actor.generation || !membership || membership.role === "viewer"
        || session.id !== target.sessionId || session.workspace_id !== target.workspace || session.owner_id !== actor.principal_id
        || session.status !== "open" || session.archived_at || session.deleted_at) throw new RequestError(403, "permission_denied");
      if (fresh.principal_id !== actor.principal_id || fresh.generation !== actor.generation || fresh.session_id !== target.sessionId || fresh.workspace_id !== target.workspace
        || fresh.agent_id !== target.agentId || fresh.tree_id !== scope.tree_id || fresh.task_id !== scope.task_id || fresh.activation_id !== scope.activation_id
        || fresh.member_status !== "active" || detail.agent.role !== "agent" || detail.agent.status !== "active" || detail.agent.current_task_id !== scope.task_id
        || detail.agent.tree_id !== scope.tree_id || detail.agent.activation?.activation_id !== scope.activation_id || detail.agent.task?.run_id !== run.id || detail.run?.id !== run.id
        || !["completed", "failed", "aborted", "interrupted"].includes(detail.run.status)
        || !["completed", "aborted", "error", "max_tokens", "refusal", "interrupted"].includes(detail.agent.task.status)) throw new RequestError(409, "input_revision_conflict");
      const present = latest.current;
      if (!permissions.current.canWrite || present.identity !== identity || present.loading || present.error || present.run?.id !== run.id
        || present.scope?.task_id !== scope.task_id || present.scope.activation_id !== scope.activation_id) return false;
      await sendHostSubagentFollowup(apiKey, target.workspace, target.sessionId, target.agentId, { request_key: keyFor(marker), text: text.trim() });
      if (!owns()) return false;
      requestKeys.current.delete(identity + marker);
      setSelection({ identity: baseIdentity, runId: null });
      setView(value => value.identity === identity ? { ...value, scope: null, approvals: [], interactions: null } : value);
      setNotice({ identity, text: "后续任务已提交，正在读取最新任务。" });
      reload(); window.dispatchEvent(new Event("krim:subagents-changed"));
      return true;
    } catch (error) {
      if (!owns()) return false;
      if (rejected(error)) requestKeys.current.delete(identity + marker);
      setNotice({ identity, text: rejected(error) ? chatReason(error) : "后续任务结果未确认，请保留原内容重试。" });
      return false;
    } finally {
      if (flightRef.current === token) flightRef.current = "";
      if (mounted.current) setFlight(value => value === token ? "" : value);
    }
  }

  async function control(action: "interrupt" | "close", expected: ChildOperationTarget) {
    const run = latest.current.identity === identity ? latest.current.run : null;
    if (action === "interrupt" && (!run || !["running", "queued", "awaiting"].includes(run.status) || run.stop_requested)) return false;
    return mutate(action, "write", expected, () => controlScopedChild(apiKey, target.workspace, target.sessionId, target.agentId, action,
      { fence: expected.fence, activation_id: expected.activation_id, task_id: expected.task_id }, { ...query, ...(expected.runId ? { runId: expected.runId } : {}) }));
  }
  async function approve(approval: ApprovalRecord, allow: boolean, scope: "once" | "session" = "once") {
    const expected = operationTarget("approve");
    if (!expected?.runId || approval.run_id !== expected.runId || !visible.approvals.some(item => item.request_id === approval.request_id && item.call_id === approval.call_id && item.arguments_hash === approval.arguments_hash && item.tool_hash === approval.tool_hash)) return false;
    const marker = JSON.stringify(["approval", expected.activation_id, expected.task_id, expected.runId, approval.request_id, allow, allow ? scope : "once"]);
    return mutate(marker, "approve", expected, () => replyScopedChildApproval(apiKey, target.workspace, target.sessionId, target.agentId, expected.runId!, approval.request_id,
      { fence: expected.fence, activation_id: expected.activation_id, task_id: expected.task_id, reply: { request_key: keyFor(marker), call_id: approval.call_id, arguments_hash: approval.arguments_hash, tool_hash: approval.tool_hash, allow, scope: allow ? scope : "once" } }, query));
  }
  async function interaction(item: InteractionRequest, body: InteractionAnswerBody | InteractionCancelBody, cancel: boolean) {
    const expected = operationTarget("approve");
    const pending = visible.interactions?.pending.find(value => value.id === item.id && value.revision === item.revision && value.run_id === expected?.runId);
    const call = visible.events.find(event => event.kind === "user_input_request" && event.data.request_id === item.id && typeof event.data.call_id === "string")?.data.call_id;
    if (!expected?.runId || !pending || typeof call !== "string" || !call) throw new RequestError(409, "input_revision_conflict");
    const handle = { fence: expected.fence, activation_id: expected.activation_id, task_id: expected.task_id, call_id: call };
    const success = await mutate(`interaction:${item.id}:${body.request_key}`, "approve", expected, () => cancel
      ? cancelScopedInteraction(apiKey, target.workspace, target.sessionId, target.agentId, expected.runId!, item.id, { ...handle, reply: body as InteractionCancelBody }, query)
      : answerScopedInteraction(apiKey, target.workspace, target.sessionId, target.agentId, expected.runId!, item.id, { ...handle, reply: body as InteractionAnswerBody }, query));
    if (!success) throw new RequestError(409, "input_revision_conflict");
  }
  async function loadTrace() {
    const runId = visible.run?.id, owns = capture();
    if (!runId) return;
    setTraceError({ identity, text: "" });
    try {
      const result = await readScopedRunTrace(apiKey, target.workspace, target.sessionId, target.agentId, runId, query);
      scopeMatches(result.scope, actorRef.current?.identity === identity ? actorRef.current : undefined);
      if (result.trace.trace_id !== visible.run?.trace_id) throw new Error("Trace 与所选运行不一致");
      if (owns() && result.scope.run_id === runId && result.trace.run_id === runId) setView(value => value.identity === identity ? { ...value, trace: result.trace } : value);
    } catch (error) { if (owns()) setTraceError({ identity, text: chatReason(error) }); }
  }
  async function moreEvents() {
    const cursor = visible.eventCursor, runId = visible.run?.id, owns = capture();
    if (!cursor || !runId) return;
    try {
      const result = await readScopedRunEvents(apiKey, target.workspace, target.sessionId, target.agentId, runId, { ...query, cursor });
      scopeMatches(result.scope);
      if (!owns() || result.scope.run_id !== runId) return;
      setView(value => value.identity === identity && value.run?.id === runId ? { ...value, events: [...new Map([...value.events, ...result.events].map(event => [event.seq, event])).values()].sort((a, b) => a.seq - b.seq), eventCursor: result.next_cursor } : value);
    } catch (error) { if (owns()) setNotice({ identity, text: chatReason(error) }); }
  }
  return { ...visible, busy: !!flight && flight.startsWith(identity), receipt: notice.identity === identity ? notice.text : "", traceError: traceError.identity === identity ? traceError.text : "",
    canWrite: canWrite && visible.scope?.capabilities.write === true,
    canApprove: canApprove && visible.scope?.capabilities.approve === true,
    canFollowup, followup, operationTarget, reload, send, control, approve, interaction, loadTrace, moreEvents,
    selectRun: (runId: string) => setSelection({ identity: baseIdentity, runId }),
    moreRuns: () => { if (visible.nextCursor && !historyCursors.current.cursors.includes(visible.nextCursor)) { historyCursors.current.cursors.push(visible.nextCursor); reload(); } },
  };
}
export type ScopedSubagentState = ReturnType<typeof useScopedSubagent>;
