import { act, StrictMode } from "react";
import { createRoot, type Root } from "react-dom/client";
import { afterEach, beforeEach, expect, test, vi } from "vitest";
import { useScopedSubagent, type ScopedSubagentTarget } from "../src/hooks/use-scoped-subagent";
import type { ScopedRunRow, SubagentScope } from "../src/lib/subagent-scoped-contracts";
import type { SubagentRunStatus } from "../src/lib/subagent-contracts";
import type { UserInputRequest } from "../src/lib/interaction-contracts";

let root: Root, host: HTMLDivElement, latest: ReturnType<typeof useScopedSubagent>;
type Body = Record<string, unknown>;
let route: (url: URL, method: string, body?: Body) => Response | Promise<Response>;
let calls: { url: URL; method: string; body?: Body }[];
const json = (value: unknown, status = 200) => new Response(JSON.stringify(value), { status, headers: { "Content-Type": "application/json" } });

interface RunSpec { runId: string; task: string; activation: string; created: number; status: SubagentRunStatus; write: boolean; approve: boolean }
let server: { fence: string; task: string; activation: string; caps: { write: boolean; approve: boolean }; scopePrincipal: string; rootTurn: boolean; runs: RunSpec[]; events: { kind: string; data: Record<string, unknown> }[]; pending: UserInputRequest[] };
const me = () => ({ principal_id: "owner-a", generation: 1, legacy: false, workspaces: [{ workspace_id: "ws-a", role: "admin", approve: true }], target_keys: [] });

const scopeFor = (agentId: string, run: RunSpec | null): SubagentScope => ({
  principal_id: server.scopePrincipal, generation: 1, workspace_id: "ws-a", session_id: "session-a", peer_session_id: null, peer: null,
  range: server.rootTurn ? "root_turn" : "session", root_turn_id: server.rootTurn ? "turn-root" : null,
  tree_id: `tree-${agentId}`, agent_id: agentId, task_id: run ? run.task : server.task, activation_id: run ? run.activation : server.activation,
  run_id: run ? run.runId : null, binding_revision: 1, project_id: null, project_access_revision: 1,
  member_status: "active",
  capabilities: { read: true, write: server.caps.write && (run ? run.write : true), approve: server.caps.approve && (run ? run.approve : true) },
  fence: server.fence,
  ...(run ? { selected: { task_id: run.task, activation_id: run.activation, owner_turn_id: server.rootTurn ? "turn-root" : null, source_version: 1 } } : {}),
});
const runRowOf = (agentId: string, run: RunSpec): ScopedRunRow =>
  ({ run_id: run.runId, task_id: run.task, agent_id: agentId, activation_id: run.activation, tree_id: `tree-${agentId}`, owner_session_id: "session-a",
    owner_turn_id: server.rootTurn ? "turn-root" : null, source_version: 1, created_at: run.created, status: run.status, code: null,
    trace_id: `trace-${run.runId}`, root_span_id: `span-${run.runId}` });
const runEnvelope = (agentId: string, run: RunSpec) => ({
  scope: scopeFor(agentId, run),
  run: { id: run.runId, request_key: `key-${run.runId}`, status: run.status, trace_id: `trace-${run.runId}`, root_span_id: `span-${run.runId}`, created_at: 1, finished_at: null, code: null, stop_requested: false },
});
const eventsEnvelope = (agentId: string, run: RunSpec) => ({
  events: server.events.map((event, index) => ({ run_id: run.runId, seq: index + 1, event_id: `${run.runId}-${index + 1}`, kind: event.kind, data: event.data, at: index + 1 })),
  event_count: server.events.length, status: run.status, next_cursor: null, next_from_seq: null, scope: scopeFor(agentId, run),
});
const interactionRow = (runId: string, id: string): UserInputRequest =>
  ({ id, kind: "user_input", status: "pending", revision: 3, workspace_id: "ws-a", owner_id: "owner-a", session_id: "session-a", run_id: runId,
    turn_id: "turn-child", request_key: `key-${id}`, mode_revision: 1,
    payload: { questions: [{ id: "focus", prompt: "优先核对哪条路径？", mode: "single", allow_text: true, options: [{ id: "keep", label: "保留继续", description: "" }] }] },
    response: null, created_at: 5, updated_at: 5 });

const serve = (url: URL, method: string, body?: Body): Response | Promise<Response> => {
  if (url.pathname === "/v2/me") return json(me());
  const parts = url.pathname.split("/").filter(Boolean);
  if (parts[1] !== "workspaces") return json({ error: { code: "not_found" } }, 404);
  const agent = parts[6]!, rest = parts.slice(7);
  const run = server.runs.find(item => item.runId === rest[1]);
  if (rest[0] === "scope") return json(scopeFor(agent, null));
  if (rest[0] === "history" && rest[1] === "runs") return json({ runs: server.runs.map(item => runRowOf(agent, item)), next_cursor: null, scope: scopeFor(agent, null) });
  if (rest[0] === "scoped" && rest[1] === "messages") return json({ agent_id: agent, message_id: "m-scoped", seq: 2, accepted: true, started: false, delivery: "queued" });
  if (rest[0] === "scoped") return json({ agent_id: agent, interrupted: true, closed: true, activation_id: body?.activation_id, task_id: body?.task_id, stopped_run_ids: [], cleanup: [] });
  if (rest[0] === "runs" && run) {
    if (method === "GET") {
      if (rest.length === 2) return json(runEnvelope(agent, run));
      if (rest[2] === "events") return json(eventsEnvelope(agent, run));
      if (rest[2] === "approvals") return json({ scope: scopeFor(agent, run), approvals: [] });
      if (rest[2] === "interactions") return json({ scope: scopeFor(agent, run), pending: server.pending, mode: "execute", revision: 1 });
    }
    if (method === "POST" && rest[2] === "interactions" && (rest[4] === "answer" || rest[4] === "cancel")) {
      const row = server.pending.find(item => item.id === rest[3]);
      return row ? json({ ...row, status: rest[4] === "answer" ? "answered" : "cancelled", response: body?.reply, updated_at: 6 }) : json({ error: { code: "not_found" } }, 404);
    }
  }
  return json({ error: { code: "not_found" } }, 404);
};

function Harness({ target, canWrite = true, canApprove = true }: { target: ScopedSubagentTarget; canWrite?: boolean; canApprove?: boolean }) {
  latest = useScopedSubagent({ apiKey: "fixture", target, canWrite, canApprove });
  return null;
}
const target = (overrides: Partial<ScopedSubagentTarget> = {}): ScopedSubagentTarget => ({ workspace: "ws-a", sessionId: "session-a", agentId: "child-a", identityKey: "identity-1", ...overrides });
async function renderTarget(value: ScopedSubagentTarget, canWrite = true) { await act(async () => root.render(<Harness target={value} canWrite={canWrite}/>)); }
async function until(check: () => void) { let last: unknown; for (let i = 0; i < 200; i++) { try { check(); return; } catch (error) { last = error; } await act(async () => { await new Promise(resolve => setTimeout(resolve, 2)); }); } throw last; }

beforeEach(() => {
  calls = [];
  server = { fence: "a".repeat(64), task: "task-a", activation: "act-1", caps: { write: true, approve: true }, scopePrincipal: "owner-a", rootTurn: false,
    runs: [{ runId: "run-a", task: "task-a", activation: "act-1", created: 1, status: "running", write: true, approve: true }], events: [], pending: [] };
  host = document.createElement("div"); document.body.append(host); root = createRoot(host);
  (globalThis as typeof globalThis & { IS_REACT_ACT_ENVIRONMENT: boolean }).IS_REACT_ACT_ENVIRONMENT = true;
  route = serve;
  vi.stubGlobal("fetch", vi.fn(async (input: RequestInfo | URL, options: RequestInit = {}) => {
    const url = new URL(String(input), "http://localhost"), method = options.method ?? "GET", body = options.body ? JSON.parse(String(options.body)) as Body : undefined;
    calls.push({ url, method, body });
    return route(url, method, body);
  }));
});
afterEach(async () => { await act(async () => root.unmount()); host.remove(); vi.unstubAllGlobals(); vi.restoreAllMocks(); });

test("late response for another target never leaks into the current view", async () => {
  let release!: (response: Response) => void;
  const gate = new Promise<Response>(resolve => { release = resolve; });
  route = (url, method, body) => method === "GET" && url.pathname.endsWith("/subagents/child-a/history/runs") ? gate : serve(url, method, body);
  await renderTarget(target({ agentId: "child-a" }));
  await until(() => expect(calls.some(call => call.url.pathname.endsWith("/subagents/child-a/history/runs"))).toBe(true));
  server.runs = [{ runId: "run-b", task: "task-b", activation: "act-2", created: 9, status: "running", write: true, approve: true }];
  server.task = "task-b"; server.activation = "act-2";
  await renderTarget(target({ agentId: "child-b", identityKey: "identity-2" }));
  await until(() => expect(latest.run?.id).toBe("run-b"));
  // 到期的 child-a 响应本身完全有效，但归属已不属于当前目标。
  const stale = json({ runs: [{ ...runRowOf("child-a", { runId: "run-a", task: "task-a", activation: "act-1", created: 1, status: "running", write: true, approve: true }) }], next_cursor: null, scope: scopeFor("child-a", null) });
  await act(async () => { release(stale); await gate; });
  await act(async () => { await new Promise(resolve => setTimeout(resolve, 5)); });
  expect(latest.run?.id).toBe("run-b");
  expect(latest.runs.map(run => run.run_id)).toEqual(["run-b"]);
  expect(latest.scope?.agent_id).toBe("child-b");
  expect(latest.error).toBe("");
});

test("historical run without write capability cannot send or control", async () => {
  server.runs = [
    { runId: "run-old", task: "task-0", activation: "act-0", created: 1, status: "completed", write: false, approve: false },
    { runId: "run-cur", task: "task-a", activation: "act-1", created: 2, status: "running", write: true, approve: true },
  ];
  await renderTarget(target());
  await until(() => expect(latest.run?.id).toBe("run-cur"));
  expect(latest.canWrite).toBe(true);
  await act(async () => latest.selectRun("run-old"));
  await until(() => expect(latest.run?.id).toBe("run-old"));
  expect(latest.canWrite).toBe(false);
  expect(latest.canApprove).toBe(false);
  expect(latest.operationTarget()).toBe(null);
  let sent = true;
  await act(async () => { sent = await latest.control("interrupt", { fence: server.fence, activation_id: "act-0", task_id: "task-0", runId: "run-old" }); });
  expect(sent).toBe(false);
  expect(calls.filter(call => call.method === "POST")).toEqual([]);
  await act(async () => latest.selectRun("run-cur"));
  await until(() => expect(latest.canWrite).toBe(true));
});

test("root turn target carries root_turn_id on every read and write", async () => {
  server.rootTurn = true;
  await renderTarget(target({ rootTurnId: "turn-root" }));
  await until(() => expect(latest.run?.id).toBe("run-a"));
  const reads = calls.filter(call => call.method === "GET" && call.url.pathname.startsWith("/v2/workspaces/"));
  expect(reads.length).toBeGreaterThanOrEqual(6);
  for (const call of reads) expect(call.url.searchParams.get("root_turn_id")).toBe("turn-root");
  const handle = latest.operationTarget();
  expect(handle?.runId).toBe("run-a");
  let sent = false;
  await act(async () => { sent = await latest.send("继续核对", "auto", handle!); });
  expect(sent).toBe(true);
  const post = calls.find(call => call.method === "POST")!;
  expect(post.url.pathname).toContain("/scoped/messages");
  expect(post.url.searchParams.get("root_turn_id")).toBe("turn-root");
  expect(post.url.searchParams.get("run_id")).toBe("run-a");
  expect(post.body).toMatchObject({ fence: server.fence, activation_id: "act-1", task_id: "task-a", text: "继续核对", wake: "auto" });
});

test("scope from another principal fails closed with cleared state and no writes", async () => {
  server.scopePrincipal = "intruder";
  await renderTarget(target());
  await until(() => expect(latest.error).not.toBe(""));
  expect(latest.scope).toBe(null);
  expect(latest.runs).toEqual([]);
  expect(latest.run).toBe(null);
  expect(latest.events).toEqual([]);
  expect(latest.canWrite).toBe(false);
  expect(latest.operationTarget()).toBe(null);
  let sent = true;
  await act(async () => { sent = await latest.control("interrupt", { fence: server.fence, activation_id: "act-1", task_id: "task-a", runId: "run-a" }); });
  expect(sent).toBe(false);
  expect(calls.filter(call => call.method === "POST")).toEqual([]);
});

test("answering binds call_id from the exact user_input_request event", async () => {
  server.events = [
    { kind: "user_input_request", data: { request_id: "q-old", call_id: "call-old" } },
    { kind: "user_input_request", data: { request_id: "q-new", call_id: "call-new" } },
  ];
  server.pending = [interactionRow("run-a", "q-new")];
  await renderTarget(target());
  await until(() => expect(latest.interactions?.pending).toHaveLength(1));
  const request = latest.interactions!.pending[0]!;
  const answer = { request_key: "answer-scoped-1", expected_revision: 3, answers: [{ question_id: "focus", option_ids: ["keep"], text: null }], confirmed: null };
  await act(async () => { await latest.interaction(request, answer, false); });
  const post = calls.find(call => call.url.pathname.endsWith("/interactions/q-new/answer"))!;
  expect(post.body?.call_id).toBe("call-new");
  expect(post.body?.fence).toBe(server.fence);
  expect(post.body?.activation_id).toBe("act-1");
  expect(post.body?.reply).toMatchObject({ request_key: "answer-scoped-1", expected_revision: 3 });
  // 没有事件背书的请求 fail closed：不发起任何 POST。
  const missing = { ...request, id: "q-missing" } as UserInputRequest;
  await expect(latest.interaction(missing, { request_key: "cancel-1", expected_revision: 3, reason: "改期再答" }, true)).rejects.toMatchObject({ code: "input_revision_conflict" });
  expect(calls.filter(call => call.url.pathname.includes("/interactions/q-missing"))).toEqual([]);
});

test("control handle from the previous activation of the same run does not post", async () => {
  await renderTarget(target());
  await until(() => expect(latest.run?.id).toBe("run-a"));
  const stale = latest.operationTarget();
  expect(stale).toMatchObject({ fence: "a".repeat(64), activation_id: "act-1", task_id: "task-a", runId: "run-a" });
  // 同一Run换绑新activation：fence前进、当前绑定改写、能力收回；run行归属不可变，selected保留旧值。
  server.fence = "b".repeat(64);
  server.task = "task-b";
  server.activation = "act-2";
  server.caps = { write: false, approve: false };
  await act(async () => latest.reload());
  await until(() => expect(latest.scope?.fence).toBe("b".repeat(64)));
  expect(latest.scope?.capabilities.write).toBe(false);
  expect(latest.scope?.task_id).toBe("task-a");
  expect(latest.scope?.activation_id).toBe("act-1");
  expect(latest.canWrite).toBe(false);
  expect(latest.operationTarget()).toBe(null);
  let sent = true;
  await act(async () => { sent = await latest.control("interrupt", stale!); });
  expect(sent).toBe(false);
  expect(calls.filter(call => call.method === "POST")).toEqual([]);
});


test("StrictMode effect replay keeps the live handle usable", async () => {
  await act(async () => root.render(<StrictMode><Harness target={target()}/></StrictMode>));
  await until(() => expect(latest.run?.id).toBe("run-a"));
  const handle = latest.operationTarget();
  expect(handle).not.toBeNull();
  let accepted = false;
  await act(async () => { accepted = await latest.send("核对重放", "auto", handle!); });
  expect(accepted).toBe(true);
  expect(calls.filter(call => call.method === "POST")).toHaveLength(1);
});


test("completed current run uses host capabilities without enabling interruption", async () => {
  server.runs[0]!.status = "completed";
  await renderTarget(target()); await until(() => expect(latest.run?.status).toBe("completed"));
  expect(latest.operationTarget()?.runId).toBe("run-a");
  let ok = true;
  await act(async () => { ok = await latest.control("interrupt", latest.operationTarget()!); });
  expect(ok).toBe(false); expect(calls.filter(call => call.method === "POST")).toHaveLength(0);
  await act(async () => { ok = await latest.send("继续任务", "auto", latest.operationTarget()!); });
  expect(ok).toBe(true);
  expect(calls.find(call => call.method === "POST")?.body).toMatchObject({ text: "继续任务", task_id: "task-a", activation_id: "act-1" });
});


function hostFollowupReads(url: URL, method: string, body?: Body): Response | Promise<Response> {
  if (url.pathname === "/v2/workspaces/ws-a/sessions/session-a") return json({ id: "session-a", workspace_id: "ws-a", owner_id: "owner-a", create_key: "create-key", title: "session", target_key: "target-development", target_fingerprint: "a".repeat(64), context_policy: { max_bytes: 100000, max_messages: 200, reserved_output_tokens: 100, counter_version: "approx-utf8/1" }, revision: 1, status: "open", dispatch_paused: false, created_at: 1, closed_at: null });
  if (url.pathname.endsWith("/subagents/child-a") && method === "GET") {
    const run = server.runs.at(-1)!;
    return json({ agent: { agent_id: "child-a", tree_id: "tree-child-a", path: "0/1", role: "agent", status: "active", depth: 1, profile: "worker", provider: "sdk_session", workdir: null, revision: 1, current_task_id: server.task, parent_path: "0", tree_status: "closed", route_key: null, activation: { activation_id: server.activation, instance: 1, status: "released" }, task: { task_id: server.task, status: "completed", run_id: run.runId, ordinal: 1, input: {} } }, run: runEnvelope("child-a", run).run, run_id: run.runId, messages: [], results: [], events: [], approvals: [] });
  }
  if (url.pathname.endsWith("/subagents/child-a/messages") && method === "POST") return json({ agent_id: "child-a", message_id: "host-message", seq: 3, accepted: true, started: true, delivery: "started" });
  return serve(url, method, body);
}

test("terminal latest task uses fresh host preflight and sends no old scoped tokens", async () => {
  server.runs[0]!.status = "completed"; server.runs[0]!.write = false; server.runs[0]!.approve = false;
  route = hostFollowupReads;
  await renderTarget(target()); await until(() => expect(latest.canFollowup).toBe(true));
  expect(calls.filter(call => call.method === "POST")).toHaveLength(0);
  await act(async () => { expect(await latest.followup("明确后续任务")).toBe(true); });
  const post = calls.find(call => call.method === "POST")!;
  expect(post.url.pathname).toBe("/v2/workspaces/ws-a/sessions/session-a/subagents/child-a/messages");
  expect([...post.url.searchParams]).toEqual([]);
  expect(Object.keys(post.body!).sort()).toEqual(["new_task", "request_key", "text", "wake"]);
  expect(post.body).toMatchObject({ text: "明确后续任务", new_task: true, wake: "auto" });
  expect(calls.some(call => call.url.pathname === "/v2/me")).toBe(true);
  expect(calls.some(call => call.url.pathname.endsWith("/subagents/child-a/scope") && !call.url.search)).toBe(true);
});

test("host rejection preserves selected state and unknown retries keep one request key", async () => {
  server.runs[0]!.status = "completed"; server.runs[0]!.write = false;
  let status = 409;
  route = (url, method, body) => url.pathname.endsWith("/child-a/messages") && method === "POST" ? json({ error: { code: status === 409 ? "subagent_task_closed" : "storage_unavailable" } }, status) : hostFollowupReads(url, method, body);
  await renderTarget(target()); await until(() => expect(latest.canFollowup).toBe(true));
  await act(async () => { expect(await latest.followup("保留原消息")).toBe(false); });
  expect(latest.run?.id).toBe("run-a"); expect(latest.scope?.task_id).toBe("task-a"); expect(latest.canFollowup).toBe(true);
  status = 503;
  await act(async () => { expect(await latest.followup("同内容重试")).toBe(false); });
  const firstKey = calls.filter(call => call.method === "POST").at(-1)!.body!.request_key;
  route = hostFollowupReads;
  await act(async () => { expect(await latest.followup("同内容重试")).toBe(true); });
  expect(calls.filter(call => call.method === "POST").at(-1)!.body!.request_key).toBe(firstKey);
});

test("historical selected run cannot create a host followup", async () => {
  server.runs = [{ runId: "run-old", task: "task-old", activation: "act-old", created: 0, status: "completed", write: false, approve: false }, { ...server.runs[0]!, status: "completed", write: false, approve: false }];
  route = hostFollowupReads;
  await renderTarget(target()); await until(() => expect(latest.run?.id).toBe("run-a"));
  await act(async () => latest.selectRun("run-old")); await until(() => expect(latest.run?.id).toBe("run-old"));
  expect(latest.canFollowup).toBe(false);
  await act(async () => { expect(await latest.followup("不能从历史派发")).toBe(false); });
  expect(calls.filter(call => call.method === "POST")).toHaveLength(0);
});


test("followup preflight rejects a changed latest task before POST", async () => {
  server.runs[0]!.status = "completed"; server.runs[0]!.write = false;
  route = hostFollowupReads;
  await renderTarget(target()); await until(() => expect(latest.canFollowup).toBe(true));
  route = (url, method, body) => {
    if (url.pathname.endsWith("/child-a/scope") && !url.search) return json({ ...scopeFor("child-a", null), task_id: "new-task", activation_id: "new-activation" });
    return hostFollowupReads(url, method, body);
  };
  await act(async () => { expect(await latest.followup("已过期的后续任务")).toBe(false); });
  expect(calls.filter(call => call.method === "POST")).toHaveLength(0);
  expect(latest.run?.id).toBe("run-a"); expect(latest.receipt).not.toBe("");
});
