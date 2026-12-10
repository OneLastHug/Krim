import { act, StrictMode } from "react";
import { webcrypto } from "node:crypto";
import { createRoot, type Root } from "react-dom/client";
import { afterEach, beforeEach, expect, test, vi } from "vitest";
import { usePeerWorkspace, type PeerWorkspaceState, type PeerWorkspaceTarget } from "../src/hooks/use-peer-workspace";
import type { PeerWorkspaceAction, PeerWorkspaceArtifact, PeerWorkspaceReview } from "../src/lib/peer-workspace-contracts";

let host: HTMLDivElement, root: Root, latest: PeerWorkspaceState;
let review: PeerWorkspaceReview, artifact: PeerWorkspaceArtifact, action: PeerWorkspaceAction;
let calls: { url: string; method: string; body?: Record<string, unknown> }[];
let route: (url: URL, method: string, body?: Record<string, unknown>) => Response | Promise<Response>;
const hex = "a".repeat(64);
const response = (value: unknown, status = 200) => new Response(JSON.stringify(value), { status, headers: { "Content-Type": "application/json" } });
const target: PeerWorkspaceTarget = { workspace: "ws", conversationId: "room", agentId: "agent", deliveryId: "delivery", identityKey: "owner-1" };
const actor = { principal_id: "owner", generation: 1, legacy: false, target_keys: [], workspaces: [{ workspace_id: "ws", role: "admin", approve: true }] };
const approval = { request_id: "request-1", call_id: "wsaction-action", name: "workspace_action", arguments: { action_id: "action", kind: "integrate", patch_fingerprint: hex, expected_write_revision: 4 }, arguments_hash: hex, tool_hash: "b".repeat(64), expires_at: null };
function fixture() {
  artifact = { id: "artifact", preparation_id: "preparation", segment_id: "writer-segment", source_run_id: "writer-run", write_revision: 4,
    patch: { mode: "isolated_write", source_project_id: "project", workspace_project_id: "project", directory: ".agent-workspaces/peer", input_version: 1, baseline_fingerprint: hex, changes: [{ path: "src/main.ts", kind: "modified", base_sha256: hex, result_sha256: hex, size: 1, binary: false, diff: "-a\n+b", diff_truncated: false, content: "b" }], truncated: false, created_at: 1, fingerprint: hex } };
  action = { id: "action", preparation_id: "preparation", request: { request_key: "action-key", artifact_id: "artifact", kind: "integrate", expected_patch_fingerprint: hex, expected_write_revision: 4 }, state: "accepted", operation_session_id: "operation-session", operation_turn_id: "operation-turn", operation_run_id: "operation-run", outcome: null, removed_files: null };
  review = { selection: null, delivery_id: "delivery", source_message_id: "message", project_access: "write", user_preference: { source_message_id: "message", mode: "isolated", baseline_source: "git_head", working_tree_allowed: false },
    preparation: { id: "preparation", segment_id: "writer-segment", phase: "ready", revision: 3, run_id: "writer-run", binding: null, directory: ".agent-workspaces/peer", write_revision: 4, dirty: true, baseline_source: "git_head", access: "write", active_action_id: null, artifacts: [{ id: "artifact", source_run_id: "writer-run", write_revision: 4, patch_fingerprint: hex, recovery_kind: null, recovery_from_action_id: null }] },
    execution: { current_phase: "consumer", source_run_id: "writer-run", phases: [{ phase: "writer", phase_index: 1, session_id: "writer-session", segment_id: "writer-segment", turn_id: "writer-turn", run_id: "writer-run", status: "completed", is_current: false, mode: "isolated_write", access: "write", baseline_source: "git_head" }, { phase: "consumer", phase_index: 2, session_id: "consumer-session", segment_id: "consumer-segment", turn_id: "consumer-turn", run_id: "consumer-run", status: "running", is_current: true, mode: "isolated_write", access: "read", baseline_source: "git_head" }] },
    capabilities: { can_select: true, can_collect: true, can_integrate: true, can_discard: true, can_approve: true, blocked_reasons: {} }, artifacts: [{ id: "artifact", source_run_id: "writer-run", write_revision: 4, patch_fingerprint: hex, recovery_kind: null, recovery_from_action_id: null }], actions: [] };
}
function serve(url: URL, method: string, body?: Record<string, unknown>) {
  if (url.pathname === "/v2/me") return response(actor);
  if (url.pathname.endsWith("/workspace-review")) return response(review);
  if (url.pathname.endsWith("/workspace/artifacts/artifact")) return response(artifact);
  if (url.pathname.endsWith("/workspace-actions/action")) return response(action);
  if (url.pathname.endsWith("/operation-session/turns/operation-turn")) return response({ id: "operation-turn", session_id: "operation-session", run_id: "operation-run", status: "running" });
  if (url.pathname.endsWith("/approvals")) return response([approval]);
  if (method === "POST" && url.pathname.endsWith("/approvals/request-1")) return response({ status: "completed" });
  if (method === "POST" && url.pathname.endsWith("/workspace/integrate")) return response(action);
  if (method === "PUT" && url.pathname.endsWith("/workspace")) return response({ id: "selection", authority_key: hex, conversation_id: "room", agent_id: "agent", revision: 1, request: { ...body, suggested_mode: "shared", stable_input: false, access: "write" } });
  return response({ error: { code: "not_found" } }, 404);
}
function Harness({ value = target, canWrite = true, enabled = true, refresh = 0 }: { value?: PeerWorkspaceTarget; canWrite?: boolean; enabled?: boolean; refresh?: number }) { latest = usePeerWorkspace({ apiKey: "key", target: value, canWrite, canApprove: true, enabled, refresh }); return null; }
async function render(value = target, canWrite = true) { await act(async () => root.render(<StrictMode><Harness value={value} canWrite={canWrite}/></StrictMode>)); }
async function until(check: () => void) { let error: unknown; for (let index = 0; index < 100; index++) { try { check(); return; } catch (value) { error = value; } await act(async () => { await new Promise(resolve => setTimeout(resolve, 2)); }); } throw error; }
beforeEach(() => { fixture(); calls = []; route = serve; host = document.createElement("div"); document.body.append(host); root = createRoot(host); (globalThis as typeof globalThis & { IS_REACT_ACT_ENVIRONMENT: boolean }).IS_REACT_ACT_ENVIRONMENT = true; vi.stubGlobal("fetch", vi.fn(async (input: RequestInfo | URL, options: RequestInit = {}) => { const url = new URL(String(input), "http://localhost"), method = options.method ?? "GET", body = options.body ? JSON.parse(String(options.body)) as Record<string, unknown> : undefined; calls.push({ url: url.pathname + url.search, method, body }); return route(url, method, body); })); });
afterEach(async () => { await act(async () => root.unmount()); host.remove(); vi.unstubAllGlobals(); vi.restoreAllMocks(); });

test("uses consumer as current and writer only as source; failed current read clears mutation data", async () => {
  await render(); await until(() => expect(latest.artifact?.id).toBe("artifact"));
  expect(latest.phase?.current?.run_id).toBe("consumer-run"); expect(latest.phase?.writer?.run_id).toBe("writer-run");
  route = (url, method, body) => url.pathname.endsWith("/workspace-review") ? response({ error: { code: "permission_denied" } }, 403) : serve(url, method, body);
  await act(async () => latest.reload()); await until(() => expect(latest.error).not.toBe(""));
  expect(latest.review).toBeNull(); expect(latest.artifact).toBeNull();
  let ok = true; await act(async () => { ok = await latest.requestAction("integrate", artifact); }); expect(ok).toBe(false); expect(calls.filter(value => value.method === "POST")).toHaveLength(0);
});

test("historical metadata stays visible while mutations and live file reads stay blocked", async () => {
  review.read_only_reason = "environment_binding_changed";
  await render(); await until(() => expect(latest.artifact?.id).toBe("artifact"));
  expect(latest.error).toBe("");
  expect(latest.review?.read_only_reason).toBe("environment_binding_changed");
  await act(async () => {
    expect(await latest.selectMode({ mode: "shared", reason: "old record" })).toBe(false);
    expect(await latest.collect()).toBe(false);
    expect(await latest.requestAction("integrate", artifact)).toBe(false);
    await latest.readFile("a.txt");
  });
  expect(calls.filter(value => value.method !== "GET")).toHaveLength(0);
  expect(calls.filter(value => value.url.includes("/file?"))).toHaveLength(0);
});

test("working_tree requires exact host provenance and valid requests use PUT", async () => {
  await render(); await until(() => expect(latest.review).not.toBeNull());
  let ok = true; await act(async () => { ok = await latest.selectMode({ mode: "isolated", baseline_source: "working_tree", reason: "当前代码" }); }); expect(ok).toBe(false); expect(calls.filter(value => value.method === "PUT")).toHaveLength(0);
  review.user_preference.working_tree_allowed = true; review.user_preference.baseline_source = "working_tree";
  await act(async () => latest.reload()); await until(() => expect(latest.review?.user_preference.working_tree_allowed).toBe(true));
  await act(async () => { ok = await latest.selectMode({ mode: "isolated", baseline_source: "working_tree", reason: "当前代码" }); }); expect(ok).toBe(true);
  expect(calls.find(value => value.method === "PUT")?.body).toMatchObject({ source_message_id: "message", expected_revision: 0, baseline_source: "working_tree" });
});

test("空备注可保存模式，已确认版本不会被迟到读取覆盖", async () => {
  await render(); await until(() => expect(latest.review).not.toBeNull());
  let ok = false;
  await act(async () => { ok = await latest.selectMode({ mode: "shared", reason: "" }); });
  expect(ok).toBe(true);
  await until(() => expect(latest.review?.selection?.request.mode).toBe("shared"));
  expect(latest.receipt).toContain("已保存");
  expect(latest.receipt).not.toContain("正在读取宿主确认");
  expect(calls.find(value => value.method === "PUT")?.body?.reason).toBe("用户在界面保存工作模式。");
  await act(async () => latest.reload());
  await until(() => expect(latest.review?.selection?.revision).toBe(1));
});

test("模式保存回执丢失后从服务端确认成功，不再重复提交", async () => {
  route = (url, method, body) => {
    if (method === "PUT" && url.pathname.endsWith("/workspace")) {
      review.selection = { id: "selection", authority_key: hex, conversation_id: "room", agent_id: "agent", revision: 1, request: { ...body!, suggested_mode: "shared", stable_input: false, access: "write" } } as typeof review.selection;
      throw new TypeError("response lost");
    }
    return serve(url, method, body);
  };
  await render(); await until(() => expect(latest.review).not.toBeNull());
  await act(async () => { await latest.selectMode({ mode: "shared", reason: "" }); });
  await until(() => expect(latest.receipt).toContain("确认工作模式保存成功"));
  expect(latest.review?.selection?.request.mode).toBe("shared");
  expect(calls.filter(value => value.method === "PUT")).toHaveLength(1);
});

test("恢复模式回执时身份变化不能提前确认成功，原身份恢复后仍可找回", async () => {
  let recovering = false, identityReads = 0;
  route = (url, method, body) => {
    if (method === "PUT" && url.pathname.endsWith("/workspace")) {
      review.selection = { id: "selection", authority_key: hex, conversation_id: "room", agent_id: "agent", revision: 1, request: { ...body!, suggested_mode: "shared", stable_input: false, access: "write" } } as typeof review.selection;
      recovering = true;
      throw new TypeError("response lost");
    }
    if (url.pathname === "/v2/me" && recovering && ++identityReads % 2 === 0) return response({ ...actor, generation: 2 });
    return serve(url, method, body);
  };
  await render(); await until(() => expect(latest.review).not.toBeNull());
  await act(async () => { await latest.selectMode({ mode: "shared", reason: "" }); });
  await until(() => expect(latest.error).not.toBe(""));
  expect(latest.receipt).not.toContain("保存成功");
  expect(latest.review).toBeNull();
  route = serve;
  await act(async () => latest.reload());
  await until(() => expect(latest.receipt).toContain("确认工作模式保存成功"));
  expect(calls.filter(value => value.method === "PUT")).toHaveLength(1);
});

test("派生任务使用宿主核实的原始用户指令，不把 Agent 消息当成人类授权", async () => {
  review.source_message_id = "peer-task";
  review.user_preference = { source_message_id: "human-instruction", mode: "isolated", baseline_source: "working_tree", working_tree_allowed: true };
  await render(); await until(() => expect(latest.review).not.toBeNull());
  await act(async () => { await latest.selectMode({ mode: "isolated", baseline_source: "working_tree", reason: "" }); });
  expect(calls.find(value => value.method === "PUT")?.body?.source_message_id).toBe("human-instruction");
});

test("unknown action is observe-only and never dispatches a second action or approval", async () => {
  action.state = "unknown"; review.actions = [action]; review.preparation!.active_action_id = action.id;
  await render(); await until(() => expect(latest.review).not.toBeNull());
  await act(async () => { expect(await latest.requestAction("integrate", artifact)).toBe(false); await latest.loadApprovals(action); await latest.observe(action); });
  expect(calls.filter(value => value.method === "POST")).toHaveLength(0);
  expect(calls.some(value => value.url.endsWith("/workspace-actions/action"))).toBe(true);
  expect(calls.some(value => value.url.endsWith("/approvals"))).toBe(false);
});

test("approvals bind only the action operation session turn and run, independently of write", async () => {
  review.actions = [action]; review.preparation!.active_action_id = action.id;
  await render(target, false); await until(() => expect(latest.review).not.toBeNull());
  await act(async () => { await latest.loadApprovals(action); }); expect(latest.approvals).toHaveLength(1);
  await act(async () => { expect(await latest.approve(latest.approvals[0]!, true)).toBe(true); });
  const post = calls.find(value => value.method === "POST")!;
  expect(post.url).toBe("/v2/workspaces/ws/sessions/operation-session/turns/operation-turn/approvals/request-1");
  expect(post.body).toMatchObject({ call_id: "wsaction-action", arguments_hash: hex, allow: true, scope: "once" });
  expect(calls.some(value => value.url.includes("consumer-session/turns/consumer-turn/approvals") || value.url.includes("writer-session/turns/writer-turn/approvals"))).toBe(false);
});

test("a changed operation run rejects the previous approval before any POST", async () => {
  review.actions = [action]; await render(); await until(() => expect(latest.review).not.toBeNull());
  await act(async () => { await latest.loadApprovals(action); }); const item = latest.approvals[0]!;
  action = { ...action, operation_run_id: "another-run" };
  await act(async () => { expect(await latest.approve(item, true)).toBe(false); });
  expect(calls.filter(value => value.method === "POST")).toHaveLength(0);
});


test("late delivery read never replaces the newly selected delivery", async () => {
  let release!: (response: Response) => void;
  const gate = new Promise<Response>(resolve => { release = resolve; });
  const stale = structuredClone(review);
  route = (url, method, body) => url.pathname.endsWith("/workspace-review") && url.searchParams.get("delivery_id") === "delivery" ? gate : serve(url, method, body);
  await render(); await until(() => expect(calls.some(call => call.url.includes("delivery_id=delivery"))).toBe(true));
  review = { ...review, delivery_id: "delivery-new", artifacts: [], preparation: null };
  await render({ ...target, deliveryId: "delivery-new" });
  await until(() => expect(latest.review?.delivery_id).toBe("delivery-new"));
  await act(async () => { release(response(stale)); await gate; });
  expect(latest.review?.delivery_id).toBe("delivery-new"); expect(latest.artifact).toBeNull();
});


test("invalidated collection cannot POST the old scope and reenabled scope is not stuck busy", async () => {
  await render(); await until(() => expect(latest.review).not.toBeNull());
  let release!: (value: Response) => void;
  const gate = new Promise<Response>(resolve => { release = resolve; });
  let hold = true;
  route = (url, method, body) => { if (url.pathname === "/v2/me" && hold) { hold = false; return gate; } return url.pathname.endsWith("/workspace/collect") ? response(artifact) : serve(url, method, body); };
  let pending!: Promise<boolean>;
  await act(async () => { pending = latest.collect(); await Promise.resolve(); });
  expect(latest.busy).toBe(true);
  await act(async () => root.render(<StrictMode><Harness enabled={false}/></StrictMode>));
  expect(latest.busy).toBe(false);
  await act(async () => root.render(<StrictMode><Harness enabled refresh={1}/></StrictMode>));
  await until(() => expect(latest.review).not.toBeNull());
  expect(latest.busy).toBe(false);
  await act(async () => { release(response(actor)); expect(await pending).toBe(false); });
  expect(calls.filter(call => call.method === "POST")).toHaveLength(0);
  await act(async () => { expect(await latest.collect()).toBe(true); });
  expect(latest.busy).toBe(false);
  expect(calls.filter(call => call.url.endsWith("/workspace/collect") && call.method === "POST")).toHaveLength(1);
});

test("same scope refresh keeps an in-flight collection valid and releases its busy token", async () => {
  await render(); await until(() => expect(latest.review).not.toBeNull());
  let release!: (value: Response) => void;
  const gate = new Promise<Response>(resolve => { release = resolve; });
  let hold = true;
  route = (url, method, body) => { if (url.pathname === "/v2/me" && hold) { hold = false; return gate; } return url.pathname.endsWith("/workspace/collect") ? response(artifact) : serve(url, method, body); };
  let pending!: Promise<boolean>;
  await act(async () => { pending = latest.collect(); await Promise.resolve(); });
  await act(async () => root.render(<StrictMode><Harness refresh={1}/></StrictMode>));
  await until(() => expect(latest.review).not.toBeNull()); expect(latest.busy).toBe(true);
  await act(async () => { release(response(actor)); expect(await pending).toBe(true); });
  expect(latest.busy).toBe(false); expect(calls.filter(call => call.method === "POST")).toHaveLength(1);
});

test("unknown collection result retains its original request key after reload", async () => {
  let attempts = 0;
  route = (url, method, body) => url.pathname.endsWith("/workspace/collect") && method === "POST"
    ? ++attempts === 1 ? response({ error: { code: "storage_unavailable" } }, 503) : response(artifact)
    : serve(url, method, body);
  await render(); await until(() => expect(latest.review).not.toBeNull());
  await act(async () => { expect(await latest.collect()).toBe(false); });
  await until(() => expect(latest.review).not.toBeNull()); expect(latest.busy).toBe(false);
  await act(async () => { expect(await latest.collect()).toBe(true); });
  const writes = calls.filter(call => call.method === "POST"); expect(writes).toHaveLength(2);
  expect(writes[0]!.body?.request_key).toBe(writes[1]!.body?.request_key);
  expect(latest.busy).toBe(false);
});

test("public files without stat_token load completely and a content hash mismatch clears both sides", async () => {
  vi.stubGlobal("crypto", webcrypto);
  const bytes = new TextEncoder().encode("原始内容\n");
  const digest = [...new Uint8Array(await webcrypto.subtle.digest("SHA-256", bytes))].map(value => value.toString(16).padStart(2, "0")).join("");
  let badHash = false;
  route = (url, method, body) => {
    if (url.pathname.endsWith("/artifact/file")) {
      const offset = Number(url.searchParams.get("offset")), chunk = bytes.slice(offset, offset + 5);
      return response({ artifact_id: "artifact", path: "src/main.ts", side: url.searchParams.get("side"), write_revision: 4, patch_fingerprint: hex,
        file: { path: "src/main.ts", project_id: "project", generation: 1, offset, size: bytes.length, eof: offset + chunk.length === bytes.length,
          sha256: badHash ? hex : digest, data: Buffer.from(chunk).toString("base64"), may_change: false } });
    }
    return serve(url, method, body);
  };
  await render(); await until(() => expect(latest.artifact).not.toBeNull());
  await act(async () => { await latest.readFile("src/main.ts"); });
  expect(latest.files.error).toBe(""); expect(new TextDecoder().decode(latest.files.source!)).toBe("原始内容\n"); expect(Array.from(latest.files.copy!)).toEqual(Array.from(bytes));
  badHash = true;
  await act(async () => { await latest.readFile("src/main.ts"); });
  expect(latest.files.error).not.toBe(""); expect(latest.files.source).toBeNull(); expect(latest.files.copy).toBeNull();
});
