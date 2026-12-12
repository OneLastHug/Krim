import { useCallback, useEffect, useLayoutEffect, useRef, useState } from "react";
import { object, request, RequestError } from "../api";
import { chatReason } from "../lib/copy";
import { parseActor } from "../lib/session-contracts";
import type { ApprovalRecord } from "../lib/session-presentation";
import {
  collectPeerWorkspace, readPeerWorkspaceAction, readPeerWorkspaceArtifact, readPeerWorkspaceFile,
  readPeerWorkspaceReview, requestPeerWorkspaceAction, selectPeerWorkspace,
} from "../lib/peer-workspace-client";
import type { PeerWorkspaceAction, PeerWorkspaceArtifact, PeerWorkspaceReview, PeerWorkspaceSelection, PeerWorkspaceSelectionBody } from "../lib/peer-workspace-contracts";
import { projectWorkspacePhases, workspaceActionObservation } from "../lib/peer-workspace-presentation";

export interface PeerWorkspaceTarget { workspace: string; conversationId: string; agentId: string; deliveryId?: string; identityKey: string }
interface Snapshot {
  identity: string; review: PeerWorkspaceReview | null; artifact: PeerWorkspaceArtifact | null;
  loading: boolean; error: string; approvals: ApprovalRecord[]; approvalAction: PeerWorkspaceAction | null;
}
interface FileView { identity: string; path: string; source: Uint8Array | null; copy: Uint8Array | null; loading: boolean; error: string }
const initial = (identity: string): Snapshot => ({ identity, review: null, artifact: null, loading: true, error: "", approvals: [], approvalAction: null });
const definitive = (error: unknown) => error instanceof RequestError && error.status > 0 && error.status < 500;
const equalActor = (a: { principal_id: string; generation: number }, b: { principal_id: string; generation: number }) => a.principal_id === b.principal_id && a.generation === b.generation;
const actorKey = (value: { principal_id: string; generation: number }) => JSON.stringify([value.principal_id, value.generation]);

/** All workspace mutations use server revisions, source provenance and capabilities. */
export function usePeerWorkspace({ apiKey, target, canWrite, canApprove, enabled = true, refresh = 0 }: {
  apiKey: string; target: PeerWorkspaceTarget; canWrite: boolean; canApprove: boolean; enabled?: boolean; refresh?: number;
}) {
  const identity = JSON.stringify([apiKey, target.identityKey, target.workspace, target.conversationId, target.agentId, target.deliveryId ?? null, enabled]);
  const currentIdentity = useRef(identity), epoch = useRef(0), mounted = useRef(false);
  if (currentIdentity.current !== identity) epoch.current += 1;
  currentIdentity.current = identity;
  const renderEpoch = epoch.current;
  const operationOwner = JSON.stringify([identity, renderEpoch]);
  const permissions = useRef({ canWrite, canApprove }); permissions.current = { canWrite, canApprove };
  const principal = useRef<{ identity: string; value: string } | null>(null);
  const [snapshot, setSnapshot] = useState<Snapshot>(() => initial(identity));
  const snapshotRef = useRef(snapshot); snapshotRef.current = snapshot;
  const [tick, setTick] = useState(0), [busyKey, setBusyKey] = useState("");
  const flight = useRef("");
  const [receipt, setReceipt] = useState({ identity: "", text: "" });
  const [files, setFiles] = useState<FileView>({ identity: "", path: "", source: null, copy: null, loading: false, error: "" });
  const keys = useRef(new Map<string, string>());
  const savedSelection = useRef<{ identity: string; value: PeerWorkspaceSelection } | null>(null);
  const pendingSelection = useRef<{ identity: string; marker: string; requested: string; body: PeerWorkspaceSelectionBody } | null>(null);
  const fileRequest = useRef(0);
  const [selectedArtifact, setSelectedArtifact] = useState({ identity: "", id: "" });
  const selectedRef = useRef(selectedArtifact); selectedRef.current = selectedArtifact;
  useEffect(() => { mounted.current = true; return () => { mounted.current = false; }; }, []);
  useLayoutEffect(() => {
    flight.current = "";
    setBusyKey("");
    setSnapshot(initial(identity));
    fileRequest.current += 1;
    setFiles({ identity: "", path: "", source: null, copy: null, loading: false, error: "" });
  }, [operationOwner]);
  const owns = () => mounted.current && enabled && currentIdentity.current === identity && epoch.current === renderEpoch;
  const reload = useCallback(() => setTick(value => value + 1), []);
  const queryArgs = [apiKey, target.workspace, target.conversationId] as const;
  const checkActor = (actor: ReturnType<typeof parseActor>) => {
    const known = principal.current;
    if (known?.identity === identity && known.value !== actorKey(actor)) throw new RequestError(403, "permission_denied");
    principal.current = { identity, value: actorKey(actor) };
  };

  const artifactCache = useRef(new Map<string, PeerWorkspaceArtifact>());
  useEffect(() => {
    if (!enabled) return;
    const controller = new AbortController();
    let timer: ReturnType<typeof setTimeout> | undefined;
    const valid = () => owns() && !controller.signal.aborted;
    const hidden = () => typeof document !== "undefined" && document.visibilityState === "hidden";
    async function load() {
      if (hidden()) {
        if (valid()) timer = setTimeout(() => void load(), 4000);
        return;
      }
      try {
        const actor = parseActor(await request("/v2/me", apiKey, undefined, controller.signal));
        if (!valid()) return;
        checkActor(actor);
        const review = await readPeerWorkspaceReview(...queryArgs, target.agentId, target.deliveryId, controller.signal);
        if (!valid()) return;
        const projected = projectWorkspacePhases(review.execution);
        if (projected.error) throw new Error(projected.error);
        const picked = selectedRef.current.identity === identity ? review.artifacts.find(item => item.id === selectedRef.current.id) : null;
        const summary = picked ?? review.artifacts[0];
        let artifact: PeerWorkspaceArtifact | null = null;
        if (summary && target.deliveryId) {
          const cacheKey = `${identity}:${summary.id}:${summary.patch_fingerprint}:${summary.write_revision}`;
          const cached = artifactCache.current.get(cacheKey);
          if (cached) {
            artifact = cached;
          } else {
            artifact = await readPeerWorkspaceArtifact(...queryArgs, target.deliveryId, summary.id, controller.signal);
            if (artifact.id !== summary.id || artifact.preparation_id !== review.preparation?.id || artifact.write_revision !== summary.write_revision || artifact.patch.fingerprint !== summary.patch_fingerprint) {
              throw new Error("产物版本与当前审阅不一致");
            }
            if (artifactCache.current.size > 32) artifactCache.current.clear();
            artifactCache.current.set(cacheKey, artifact);
          }
        }
        const after = parseActor(await request("/v2/me", apiKey, undefined, controller.signal));
        if (!valid()) return;
        if (!equalActor(actor, after)) throw new RequestError(403, "permission_denied");
        const saved = savedSelection.current;
        if (saved?.identity === identity && (review.selection?.revision ?? 0) < saved.value.revision) review.selection = saved.value;
        const pendingMode = pendingSelection.current;
        if (pendingMode?.identity === identity && review.selection?.request.request_key === pendingMode.body.request_key) {
          savedSelection.current = { identity, value: review.selection };
          pendingSelection.current = null; keys.current.delete(identity + pendingMode.marker);
          setReceipt({ identity, text: "已从服务端确认工作模式保存成功。" });
        }
        setSnapshot(value => {
          const prior = value.identity === identity ? value.approvalAction : null;
          const fresh = prior && review.actions.find(item => item.id === prior.id && item.state === "accepted" && item.operation_run_id === prior.operation_run_id && item.operation_turn_id === prior.operation_turn_id && item.operation_session_id === prior.operation_session_id);
          return { identity, review, artifact, loading: false, error: "", approvals: fresh ? value.approvals : [], approvalAction: fresh ?? null };
        });
      } catch (error) {
        if (valid()) { setSnapshot({ ...initial(identity), loading: false, error: chatReason(error) }); setFiles({ identity, path: "", source: null, copy: null, loading: false, error: "" }); }
      } finally { if (valid()) timer = setTimeout(() => void load(), 4000); }
    }
    const onVisible = () => {
      if (!hidden() && valid()) {
        if (timer) clearTimeout(timer);
        void load();
      }
    };
    if (typeof document !== "undefined") document.addEventListener("visibilitychange", onVisible);
    void load();
    return () => {
      controller.abort();
      if (timer) clearTimeout(timer);
      if (typeof document !== "undefined") document.removeEventListener("visibilitychange", onVisible);
    };
  }, [identity, enabled, refresh, tick]);

  const visible = snapshot.identity === identity && enabled ? snapshot : initial(identity);
  const phase = visible.review ? projectWorkspacePhases(visible.review.execution) : null;
  const action = visible.review?.actions[0] ?? null;
  const actionUnknown = action?.state === "unknown" || !!visible.review?.actions.some(value => value.state === "unknown");
  const actionActive = actionUnknown || !!visible.review?.actions.some(value => value.state === "accepted");
  const quiet = !actionActive && !visible.review?.preparation?.active_action_id;
  const newKey = (marker: string) => {
    const full = identity + marker;
    let key = keys.current.get(full);
    if (!key) { key = crypto.randomUUID(); keys.current.set(full, key); }
    return key;
  };
  async function mutate(marker: string, capability: "can_select" | "can_collect" | "can_integrate" | "can_discard", effect: () => Promise<unknown>) {
    const start = snapshotRef.current;
    if (!owns() || flight.current.startsWith(operationOwner + ":") || !permissions.current.canWrite || start.identity !== identity || start.loading || start.error || start.review?.read_only_reason || !start.review?.capabilities[capability]) return false;
    const freshPhase = projectWorkspacePhases(start.review.execution);
    const freshQuiet = !start.review.preparation?.active_action_id && !start.review.actions.some(item => item.state === "accepted" || item.state === "unknown");
    const freshReady = freshPhase.current?.phase === "consumer" || start.review.preparation?.phase === "ready";
    if (!freshQuiet || (capability !== "can_select" && (!target.deliveryId || !freshReady))) return false;
    const token = operationOwner + ":" + crypto.randomUUID(); flight.current = token; setBusyKey(token); setReceipt({ identity, text: "" });
    try {
      const actor = parseActor(await request("/v2/me", apiKey));
      if (!owns()) return false;
      checkActor(actor);
      const result = await effect();
      if (!owns()) return false;
      keys.current.delete(identity + marker);
      if (capability === "can_select") { savedSelection.current = { identity, value: result as PeerWorkspaceSelection }; pendingSelection.current = null; }
      setSnapshot(value => value.identity === identity ? capability === "can_select" && value.review
        ? { ...value, review: { ...value.review, selection: result as PeerWorkspaceSelection } }
        : { ...initial(identity), loading: false } : value);
      setFiles({ identity, path: "", source: null, copy: null, loading: false, error: "" });
      setReceipt({ identity, text: capability === "can_select" ? "工作模式已保存，后续任务使用此配置。" : "操作已提交，可在执行详情查看处理结果。" }); reload();
      return true;
    } catch (error) {
      if (!owns()) return false;
      if (definitive(error)) keys.current.delete(identity + marker);
      if (definitive(error) && capability === "can_select") pendingSelection.current = null;
      setSnapshot(value => value.identity === identity ? { ...initial(identity), loading: false } : value);
      setReceipt({ identity, text: definitive(error) ? chatReason(error) : "结果未确认，请先读取状态；重试会保留原请求键。" }); reload();
      return false;
    } finally { if (flight.current === token) flight.current = "";
      if (mounted.current) setBusyKey(value => value === token ? "" : value); }
  }
  async function selectMode(body: Omit<PeerWorkspaceSelectionBody, "request_key" | "expected_revision">) {
    const review = visible.review;
    if (!review || !quiet) return false;
    const payload = {
      ...body,
      reason: body.reason.trim() || "用户在界面保存工作模式。",
      expected_revision: review.selection?.revision ?? 0,
      ...(body.baseline_source === "working_tree" && review.user_preference.source_message_id
        ? { source_message_id: review.user_preference.source_message_id }
        : {}),
    };
    const requested = JSON.stringify({ ...body, reason: payload.reason });
    const prior = pendingSelection.current;
    const original = prior?.identity === identity && prior.requested === requested ? prior : null;
    const marker = original?.marker ?? JSON.stringify(["selection", payload]);
    return mutate(marker, "can_select", async () => {
      const pending = original ?? { identity, marker, requested, body: { ...payload, request_key: newKey(marker) } };
      pendingSelection.current = pending;
      const result = await selectPeerWorkspace(...queryArgs, target.agentId, pending.body);
      if (result.conversation_id !== target.conversationId || result.agent_id !== target.agentId || result.request.mode !== pending.body.mode || result.revision <= pending.body.expected_revision) throw new Error("工作模式保存回执不匹配，请重新读取。");
      return result;
    });
  }
  async function collect() {
    const preparation = visible.review?.preparation;
    if (!preparation || preparation.phase !== "ready") return false;
    const marker = JSON.stringify(["collect", preparation.id, preparation.revision]);
    return mutate(marker, "can_collect", () => collectPeerWorkspace(...queryArgs, target.deliveryId!, { request_key: newKey(marker), expected_preparation_revision: preparation.revision }));
  }
  async function requestAction(kind: "integrate" | "discard", expected: PeerWorkspaceArtifact) {
    const artifact = visible.artifact, review = visible.review;
    if (!artifact || !review || artifact.id !== expected.id || artifact.patch.fingerprint !== expected.patch.fingerprint || artifact.write_revision !== expected.write_revision || artifact.preparation_id !== review.preparation?.id || artifact.write_revision !== review.preparation.write_revision || review.project_access !== "write") return false;
    const payload = { artifact_id: artifact.id, expected_patch_fingerprint: artifact.patch.fingerprint, expected_write_revision: artifact.write_revision };
    const marker = JSON.stringify([kind, payload]);
    return mutate(marker, kind === "integrate" ? "can_integrate" : "can_discard", () => requestPeerWorkspaceAction(...queryArgs, target.deliveryId!, kind, { ...payload, request_key: newKey(marker) }));
  }
  async function observe(expected: PeerWorkspaceAction) {
    if (!owns() || !visible.review?.actions.some(item => item.id === expected.id)) return;
    try {
      const result = await readPeerWorkspaceAction(...queryArgs, expected.id);
      if (!owns()) return;
      if (result.id !== expected.id || result.preparation_id !== expected.preparation_id) throw new Error("动作来源不一致");
      reload();
    } catch (error) { if (owns()) setReceipt({ identity, text: chatReason(error) }); }
  }
  async function readFile(path: string) {
    const artifact = visible.artifact;
    const requestId = ++fileRequest.current;
    if (!artifact || !target.deliveryId || visible.review?.read_only_reason || !artifact.patch.changes.some(change => change.path === path)) return;
    const fileIdentity = JSON.stringify([identity, artifact.id, artifact.patch.fingerprint, path]);
    setFiles({ identity: fileIdentity, path, source: null, copy: null, loading: true, error: "" });
    async function side(which: "source" | "copy") {
      let offset = 0, sha: string | null = null, size: number | null = null;
      const chunks: Uint8Array[] = [];
      for (;;) {
        const value = await readPeerWorkspaceFile(...queryArgs, target.deliveryId!, artifact!.id, path, which, offset);
        if (!owns()) return null;
        if (value.artifact_id !== artifact!.id || value.patch_fingerprint !== artifact!.patch.fingerprint || value.write_revision !== artifact!.write_revision || value.path !== path || value.side !== which) throw new Error("文件内容版本已变更");
        if (!value.file) { if (offset > 0) throw new Error("文件在读取中消失"); return null; }
        const file = value.file;
        if (file.offset !== offset || sha !== null && sha !== file.sha256 || size !== null && size !== file.size) throw new Error("文件分页版本已变更");
        sha = file.sha256; size = file.size;
        const bytes = Uint8Array.from(atob(file.data), char => char.charCodeAt(0)); chunks.push(bytes);
        offset += bytes.length;
        if (file.eof) { if (offset !== file.size) throw new Error("文件尚未完整读取"); break; }
        if (!bytes.length) throw new Error("文件分页未前进");
      }
      const bytes = new Uint8Array(offset); let start = 0; for (const chunk of chunks) { bytes.set(chunk, start); start += chunk.length; }
      if (sha && crypto.subtle) {
        const actual = [...new Uint8Array(await crypto.subtle.digest("SHA-256", bytes))].map(value => value.toString(16).padStart(2, "0")).join("");
        if (actual !== sha) throw new Error("文件内容摘要已变更");
      }
      return bytes;
    }
    try {
      const [source, copy] = await Promise.all([side("source"), side("copy")]);
      const actor = parseActor(await request("/v2/me", apiKey)); if (!owns()) return; checkActor(actor);
      if (owns() && fileRequest.current === requestId) setFiles(previous => previous.identity === fileIdentity ? { ...previous, source, copy, loading: false } : previous);
    } catch (error) { if (owns() && fileRequest.current === requestId) setFiles(previous => previous.identity === fileIdentity ? { ...previous, source: null, copy: null, loading: false, error: chatReason(error) } : previous); }
  }
  const operationBase = (sessionId: string, turnId: string) => `/v2/workspaces/${encodeURIComponent(target.workspace)}/sessions/${encodeURIComponent(sessionId)}/turns/${encodeURIComponent(turnId)}`;
  async function exactTurn(item: PeerWorkspaceAction) {
    const located = workspaceActionObservation(item).approvalTarget;
    if (!located) throw new Error("此动作没有可审批的固定运行");
    const value = object(await request(operationBase(located.sessionId, located.turnId), apiKey));
    if (value.id !== located.turnId || value.session_id !== located.sessionId || value.run_id !== located.runId) throw new Error("动作审批运行不匹配");
    return located;
  }
  async function loadApprovals(item: PeerWorkspaceAction) {
    if (!owns() || visible.review?.read_only_reason || !visible.review?.actions.some(value => value.id === item.id && value.state === "accepted")) return;
    try {
      const actor = parseActor(await request("/v2/me", apiKey)); if (!owns()) return; checkActor(actor);
      const fresh = await readPeerWorkspaceAction(...queryArgs, item.id);
      if (fresh.id !== item.id || fresh.preparation_id !== item.preparation_id || fresh.operation_run_id !== item.operation_run_id || fresh.operation_turn_id !== item.operation_turn_id || fresh.operation_session_id !== item.operation_session_id) throw new Error("动作审批定位已变更");
      const located = await exactTurn(fresh);
      const raw = await request(operationBase(located.sessionId, located.turnId) + "/approvals", apiKey);
      if (!Array.isArray(raw)) throw new Error("动作审批响应无效");
      const approvals = raw.map(value => {
        const row = object(value);
        if (!["request_id", "call_id", "name", "arguments_hash", "tool_hash"].every(key => typeof row[key] === "string" && row[key]) || row.expires_at !== null && typeof row.expires_at !== "number") throw new Error("动作审批记录无效");
        const args = object(row.arguments);
        if (row.name !== "workspace_action" || row.call_id !== "wsaction-" + fresh.id || args.action_id !== fresh.id || args.kind !== fresh.request.kind || args.patch_fingerprint !== fresh.request.expected_patch_fingerprint || args.expected_write_revision !== fresh.request.expected_write_revision) throw new Error("审批参数与工作区动作不一致");
        if (![row.arguments_hash, row.tool_hash].every(value => typeof value === "string" && /^[0-9a-f]{64}$/.test(value))) throw new Error("审批指纹无效");
        return { ...row, arguments: args, run_id: located.runId } as ApprovalRecord;
      });
      await exactTurn(fresh);
      const actorAfter = parseActor(await request("/v2/me", apiKey)); if (!owns()) return; checkActor(actorAfter);
      if (owns()) setSnapshot(value => value.identity === identity && value.review?.actions.some(action => action.id === fresh.id && action.state === "accepted") ? { ...value, approvals, approvalAction: fresh } : value);
    } catch (error) { if (owns()) { setSnapshot(value => value.identity === identity ? { ...value, approvals: [], approvalAction: null } : value); setReceipt({ identity, text: chatReason(error) }); } }
  }
  async function approve(item: ApprovalRecord, allow: boolean) {
    const liveSnapshot = snapshotRef.current;
    if (liveSnapshot.review?.read_only_reason) return false;
    const value = liveSnapshot.identity === identity ? liveSnapshot.approvalAction : null;
    if (!liveSnapshot.review?.actions.some(action => action.id === value?.id && action.state === "accepted") || !liveSnapshot.review.capabilities.can_approve) return false;
    if (!owns() || flight.current.startsWith(operationOwner + ":") || !value || !permissions.current.canApprove || !visible.review?.capabilities.can_approve || !visible.approvals.some(row => row.request_id === item.request_id && row.call_id === item.call_id && row.arguments_hash === item.arguments_hash && row.tool_hash === item.tool_hash)) return false;
    const token = operationOwner + ":" + crypto.randomUUID(); flight.current = token; setBusyKey(token);
    const marker = JSON.stringify(["approve", value.id, item.request_id, item.call_id, item.arguments_hash, item.tool_hash, allow]);
    try {
      const actor = parseActor(await request("/v2/me", apiKey)); if (!owns()) return false; checkActor(actor);
      const fresh = await readPeerWorkspaceAction(...queryArgs, value.id);
      if (fresh.operation_session_id !== value.operation_session_id || fresh.operation_turn_id !== value.operation_turn_id || fresh.operation_run_id !== value.operation_run_id) throw new Error("动作审批定位已变更");
      const located = await exactTurn(fresh);
      if (!owns() || item.run_id !== located.runId) return false;
      await request(operationBase(located.sessionId, located.turnId) + "/approvals/" + encodeURIComponent(item.request_id), apiKey, { request_key: newKey(marker), call_id: item.call_id, arguments_hash: item.arguments_hash, tool_hash: item.tool_hash, allow, scope: "once" });
      if (!owns()) return false;
      keys.current.delete(identity + marker); setSnapshot(current => current.identity === identity ? { ...current, approvals: [], approvalAction: null } : current); reload(); return true;
    } catch (error) { if (owns()) { if (definitive(error)) keys.current.delete(identity + marker); setReceipt({ identity, text: chatReason(error) }); reload(); } return false; }
    finally { if (flight.current === token) flight.current = "";
      if (mounted.current) setBusyKey(value => value === token ? "" : value); }
  }
  return { ...visible, phase, action, quiet, busy: busyKey.startsWith(operationOwner + ":"), receipt: receipt.identity === identity ? receipt.text : "", files: (() => { try { const owner = JSON.parse(files.identity) as unknown[]; return Array.isArray(owner) && owner[0] === identity && owner[1] === visible.artifact?.id && owner[2] === visible.artifact?.patch.fingerprint; } catch { return false; } })() ? files : { identity: "", path: "", source: null, copy: null, loading: false, error: "" }, reload, selectMode, collect, requestAction, observe, readFile, loadApprovals, approve,
    chooseArtifact: (id: string) => { fileRequest.current += 1; setSelectedArtifact({ identity, id }); setFiles({ identity: "", path: "", source: null, copy: null, loading: false, error: "" }); reload(); },
  };
}
export type PeerWorkspaceState = ReturnType<typeof usePeerWorkspace>;
