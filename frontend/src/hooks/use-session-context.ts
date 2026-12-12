import { useEffect, useState } from "react";
import { RequestError, request } from "../api";
import { chatReason } from "../lib/copy";
import { turnPath } from "../lib/session-contracts";
import { parseTurnObservations, type ObsRequestRecord, type ObsTurnObservations } from "../observability/obs-contracts";
import type { SessionState } from "./use-session";

export interface ReportedContextUsage {
  input: number | null;
  output: number | null;
  total: number | null;
  cached: number | null;
  cacheWrite: number | null;
  reasoning: number | null;
  final: boolean | null;
}

export function contextRequestSnapshot(requests: readonly ObsRequestRecord[]) {
  const request = [...requests].reverse().find(item => item.purpose !== "compaction_summary" && item.purpose !== "summary") ?? null;
  const usage = request?.usage?.usage;
  const reported: ReportedContextUsage | null = usage ? {
    input: usage.input_tokens, output: usage.output_tokens, total: usage.total_tokens,
    cached: usage.cached_input_tokens, cacheWrite: usage.cache_write_input_tokens,
    reasoning: usage.reasoning_output_tokens, final: request!.usage!.usage_final,
  } : null;
  // Keep estimate and reported usage paired to the same request, including missing manifests.
  return { requestId: request?.id ?? "", manifest: request?.manifest ?? null, reported };
}

export function useSessionContext(chat: SessionState, apiKey: string, active: boolean) {
  // 运行中的当前轮优先：长 run 期间侧栏读当前轮观测；结束后按终态选轮，再读最终一次。
  const liveTurn = chat.currentTurn && ["queued", "running"].includes(chat.currentTurn.status) && !!chat.currentTurn.run_id ? chat.currentTurn : null;
  const terminal = [...chat.history].reverse().find(turn => !["queued", "running"].includes(turn.status) && !!turn.run_id);
  const turnId = (liveTurn ?? terminal)?.id ?? "";
  // 事件边界：仅当前轮新增 model_start/usage 事件才重读；事件按批到达，不逐 token 拉取。
  const boundary = liveTurn ? chat.events.filter(event => event.kind === "model_start" || event.kind === "usage").length : 0;
  // 按会话归属保留旧快照：同一会话内进入新回合或静默刷新期间原位保留上次数值，
  // 避免右侧栏清空/重排跳动；切换会话或账号时立刻重置。
  const sessionOwner = JSON.stringify([apiKey, chat.actor?.principal_id, chat.actor?.generation, chat.workspace, chat.id]);
  const scope = JSON.stringify([sessionOwner, turnId, (liveTurn ?? terminal)?.status, boundary]);
  const [revision, setRevision] = useState(0);
  const query = JSON.stringify([scope, revision]);
  const [reading, setReading] = useState<{ query: string; owner: string; value: ObsTurnObservations | null; error: string; loading: boolean }>({ query: "", owner: "", value: null, error: "", loading: false });
  useEffect(() => {
    if (!active || !chat.ready || !chat.session || !turnId) return;
    const controller = new AbortController();
    setReading(previous => ({
      query,
      owner: sessionOwner,
      value: previous.owner === sessionOwner ? previous.value : null,
      error: "",
      loading: true,
    }));
    void request(turnPath(chat.workspace, chat.id, turnId) + "/observations", apiKey, undefined, controller.signal).then(raw => {
      const value = parseTurnObservations(raw, { session_id: chat.id, turn_id: turnId });
      if (!controller.signal.aborted) {
        setReading(previous => ({
          query,
          owner: sessionOwner,
          // 新回合刚启动但尚未产生任何请求时，沿用本会话上一份有效请求快照避免回弹空白。
          value: value.requests.length === 0 && previous.owner === sessionOwner && previous.value && previous.value.requests.length > 0
            ? previous.value
            : value,
          error: "",
          loading: false,
        }));
      }
    }).catch(error => {
      if (controller.signal.aborted) return;
      const isPreparing = error instanceof RequestError && error.code === "not_terminal";
      setReading(previous => {
        const preserved = previous.owner === sessionOwner ? previous.value : null;
        return {
          query,
          owner: sessionOwner,
          value: preserved,
          // 静默更新：已有有效快照或回合仍在准备/运行中时不弹出读取报错打断侧栏布局。
          error: isPreparing || preserved || liveTurn ? "" : chatReason(error),
          loading: false,
        };
      });
    });
    return () => controller.abort();
  }, [active, chat.ready, chat.session?.id, query, apiKey, chat.workspace, chat.id, turnId, sessionOwner, !!liveTurn]);
  const data = chat.ready && reading.owner === sessionOwner ? reading.value : null;
  const { manifest, reported, requestId } = contextRequestSnapshot(data?.requests ?? []);
  // 分母展示真实模型上下文窗口容量（默认 272K）；整理余量独立按 compaction_trigger_tokens 计算。
  const limit = chat.session?.context_policy.max_tokens
    ?? manifest?.model_context_window
    ?? chat.session?.context_policy.compaction_trigger_tokens
    ?? null;
  const compactionLimit = chat.session?.context_policy.compaction_trigger_tokens ?? limit;
  // This is the last request's input snapshot, not a preview of the next unsent request.
  const used = manifest?.estimated_tokens ?? (!turnId && chat.ready && !chat.reading ? 0 : null);
  return {
    data, manifest, reported, requestId, turnId, limit, compactionLimit, used,
    loading: !!turnId && active && (reading.query !== query || reading.loading),
    error: reading.query === query ? reading.error : "",
    refresh: () => setRevision(value => value + 1),
  };
}
export type SessionContextState = Omit<ReturnType<typeof useSessionContext>, "compactionLimit"> & { compactionLimit?: number | null };
