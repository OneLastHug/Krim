import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import { request } from "../../api";
import type { PendingToolApproval } from "../../components/ComposerApprovalMenu";
import { readExecutionPolicy, type ApprovalScope } from "../../lib/execution-policy";
import {
  parseInteractionState,
  type InteractionAnswerBody,
  type InteractionCancelBody,
  type PlanConfirmationRequest,
  type UserInputRequest,
} from "../../lib/interaction-contracts";
import { parseCapability, parseTurn } from "./ExecutionDetails";
import type { Delivery } from "./contracts";

export interface RoomApprovalQueueItem {
  key: string;
  kind: "tool" | "question" | "plan";
  agentId: string;
  agentName: string;
  deliveryId: string;
  sessionId: string;
  turnId: string;
  runId: string;
  toolApproval: PendingToolApproval | null;
  userQuestion: UserInputRequest | null;
  planConfirmation: PlanConfirmationRequest | null;
}

export interface PeerLiveSummary {
  agentId: string;
  deliveryId: string;
  status: string;
  pendingCount: number;
  summary: string;
}

const ACTIVE_STATUSES = new Set(["queued", "running", "waiting_input", "waiting_child", "waiting_resource"]);
const isHidden = () => typeof document !== "undefined" && document.visibilityState === "hidden";

export function useRoomApprovals({
  apiKey,
  workspace,
  deliveries,
  roleName,
  onMutated,
}: {
  apiKey: string;
  workspace: string;
  deliveries: Delivery[];
  roleName: (agentId: string) => string;
  onMutated: () => void;
}) {
  const [items, setItems] = useState<RoomApprovalQueueItem[]>([]);
  const [busyKey, setBusyKey] = useState("");
  const roleNameRef = useRef(roleName);
  roleNameRef.current = roleName;

  // Watch only active deliveries that already have a session/turn launch.
  const activeSignature = useMemo(() => {
    const active = deliveries
      .filter(d => ACTIVE_STATUSES.has(d.status) && d.launch?.session_id && d.launch?.turn_id)
      .map(d => `${d.id}:${d.target.agent_id}:${d.status}:${d.launch!.session_id}:${d.launch!.turn_id}:${d.launch!.run_id ?? ""}`);
    return active.join("|");
  }, [deliveries]);

  const activeDeliveries = useMemo(
    () => deliveries.filter(d => ACTIVE_STATUSES.has(d.status) && d.launch?.session_id && d.launch?.turn_id),
    [activeSignature],
  );

  const [tick, setTick] = useState(0);
  const reload = useCallback(() => setTick(v => v + 1), []);

  useEffect(() => {
    if (!workspace || activeDeliveries.length === 0) {
      setItems(prev => (prev.length ? [] : prev));
      return;
    }
    const ctrl = new AbortController();
    let timer: ReturnType<typeof setTimeout> | undefined;

    async function scan() {
      if (ctrl.signal.aborted) return;
      if (isHidden()) {
        timer = setTimeout(() => { void scan(); }, 3000);
        return;
      }
      const next: RoomApprovalQueueItem[] = [];
      await Promise.all(activeDeliveries.map(async delivery => {
        const launch = delivery.launch;
        if (!launch?.session_id || !launch.turn_id) return;
        const base = `/v2/workspaces/${encodeURIComponent(workspace)}/sessions/${encodeURIComponent(launch.session_id)}`;
        try {
          let runId = launch.run_id;
          if (!runId) {
            const turn = parseTurn(await request(`${base}/turns/${encodeURIComponent(launch.turn_id)}`, apiKey, undefined, ctrl.signal));
            runId = turn.runId;
          }
          if (!runId || ctrl.signal.aborted) return;
          const [capRaw, intRaw, policy] = await Promise.all([
            request(`${base}/execution-environment?run_id=${encodeURIComponent(runId)}`, apiKey, undefined, ctrl.signal).catch(() => null),
            request(`${base}/interactions`, apiKey, undefined, ctrl.signal).catch(() => null),
            readExecutionPolicy(apiKey, workspace, launch.session_id, ctrl.signal).catch(() => null),
          ]);
          if (ctrl.signal.aborted) return;
          const agentName = roleNameRef.current(delivery.target.agent_id);
          if (capRaw) {
            const cap = parseCapability(capRaw);
            for (const p of cap.pending) {
              if (!p.argumentsHash || !p.toolHash) continue;
              next.push({
                key: `tool:${launch.session_id}:${launch.turn_id}:${p.requestId}`,
                kind: "tool",
                agentId: delivery.target.agent_id,
                agentName,
                deliveryId: delivery.id,
                sessionId: launch.session_id,
                turnId: launch.turn_id,
                runId,
                toolApproval: {
                  turnId: launch.turn_id,
                  record: {
                    request_id: p.requestId,
                    call_id: p.callId,
                    arguments_hash: p.argumentsHash,
                    tool_hash: p.toolHash,
                  },
                  name: p.name,
                  arguments: p.arguments,
                  canAllowSession: policy?.project_id !== null && policy?.project_access === "write",
                  busy: false,
                  pending: false,
                },
                userQuestion: null,
                planConfirmation: null,
              });
            }
          }
          if (intRaw) {
            const state = parseInteractionState(intRaw);
            for (const q of state.pending) {
              if (q.session_id !== launch.session_id || q.turn_id !== launch.turn_id) continue;
              next.push({
                key: `${q.kind === "plan_confirmation" ? "plan" : "question"}:${q.id}:${q.revision}`,
                kind: q.kind === "plan_confirmation" ? "plan" : "question",
                agentId: delivery.target.agent_id,
                agentName,
                deliveryId: delivery.id,
                sessionId: launch.session_id,
                turnId: launch.turn_id,
                runId,
                toolApproval: null,
                userQuestion: q.kind === "user_input" ? q : null,
                planConfirmation: q.kind === "plan_confirmation" ? q : null,
              });
            }
          }
        } catch {
          /* Non-owner / transient failures skip silently; ExecutionDetails shows full error if opened. */
        }
      }));
      if (!ctrl.signal.aborted) {
        next.sort((a, b) => a.key.localeCompare(b.key));
        setItems(next);
        timer = setTimeout(() => { void scan(); }, 2500);
      }
    }

    const onVisible = () => {
      if (!isHidden() && !ctrl.signal.aborted) {
        if (timer) clearTimeout(timer);
        void scan();
      }
    };
    if (typeof document !== "undefined") document.addEventListener("visibilitychange", onVisible);
    void scan();
    return () => {
      ctrl.abort();
      if (timer) clearTimeout(timer);
      if (typeof document !== "undefined") document.removeEventListener("visibilitychange", onVisible);
    };
  }, [apiKey, workspace, activeSignature, tick]);

  const decideTool = useCallback(async (
    entry: RoomApprovalQueueItem,
    allow: boolean,
    scope: ApprovalScope,
  ) => {
    const appr = entry.toolApproval;
    if (!appr) return;
    setBusyKey(entry.key);
    try {
      const base = `/v2/workspaces/${encodeURIComponent(workspace)}/sessions/${encodeURIComponent(entry.sessionId)}`;
      await request(
        `${base}/turns/${encodeURIComponent(entry.turnId)}/approvals/${encodeURIComponent(String(appr.record.request_id))}`,
        apiKey,
        {
          request_key: crypto.randomUUID(),
          call_id: String(appr.record.call_id),
          arguments_hash: String(appr.record.arguments_hash ?? ""),
          tool_hash: String(appr.record.tool_hash ?? ""),
          allow,
          ...(allow && scope === "session" ? { scope: "session" } : {}),
        },
      );
      onMutated();
      reload();
    } finally {
      setBusyKey("");
    }
  }, [apiKey, workspace, onMutated, reload]);

  const answerQuestion = useCallback(async (
    entry: RoomApprovalQueueItem,
    body: InteractionAnswerBody,
  ) => {
    const q = entry.userQuestion ?? entry.planConfirmation;
    if (!q) return;
    setBusyKey(entry.key);
    try {
      const base = `/v2/workspaces/${encodeURIComponent(workspace)}/sessions/${encodeURIComponent(entry.sessionId)}`;
      await request(`${base}/interactions/${encodeURIComponent(q.id)}/answer`, apiKey, body);
      onMutated();
      reload();
    } finally {
      setBusyKey("");
    }
  }, [apiKey, workspace, onMutated, reload]);

  const cancelInteraction = useCallback(async (
    entry: RoomApprovalQueueItem,
    body: InteractionCancelBody,
  ) => {
    const q = entry.userQuestion ?? entry.planConfirmation;
    if (!q) return;
    setBusyKey(entry.key);
    try {
      const base = `/v2/workspaces/${encodeURIComponent(workspace)}/sessions/${encodeURIComponent(entry.sessionId)}`;
      await request(`${base}/interactions/${encodeURIComponent(q.id)}/cancel`, apiKey, body);
      onMutated();
      reload();
    } finally {
      setBusyKey("");
    }
  }, [apiKey, workspace, onMutated, reload]);

  const liveSummaries = useMemo(() => {
    const map = new Map<string, PeerLiveSummary>();
    for (const d of activeDeliveries) {
      const pendingForAgent = items.filter(i => i.agentId === d.target.agent_id);
      const first = pendingForAgent[0];
      const summary = first
        ? first.kind === "tool"
          ? `等待确认：${first.toolApproval?.name ?? "工具调用"}`
          : first.kind === "plan"
            ? "等待计划确认"
            : `等待回复：${first.userQuestion?.payload.questions[0]?.prompt ?? "提问"}`
        : d.status === "waiting_input"
          ? "等待审批或输入"
          : d.status === "waiting_child"
            ? "等待子代理执行"
            : d.status === "waiting_resource"
              ? "等待工作区资源"
              : d.status === "queued"
                ? "排队等待派发"
                : "正在执行任务…";
      map.set(d.target.agent_id, {
        agentId: d.target.agent_id,
        deliveryId: d.id,
        status: pendingForAgent.length > 0 ? "waiting_input" : d.status,
        pendingCount: pendingForAgent.length,
        summary,
      });
    }
    return map;
  }, [activeDeliveries, items]);

  return {
    items,
    busyKey,
    liveSummaries,
    decideTool,
    answerQuestion,
    cancelInteraction,
    reload,
  };
}
