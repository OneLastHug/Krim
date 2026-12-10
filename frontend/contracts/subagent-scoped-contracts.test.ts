// scoped 子代理合同测试：坏响应、身份不全 fail closed、root turn 区分、
// 历史分页、post handle 保真、approve 不等于 write（客户端不自造权限）。
import { beforeEach, afterEach, expect, test, vi } from "vitest";
import { RequestError } from "../src/api";
import {
  parseScopedApprovalsEnvelope,
  parseScopedEventsPage,
  parseScopedHistoryPage,
  parseScopedInteractionSettle,
  parseScopedInteractionsEnvelope,
  parseScopedMembersPage,
  parseScopedRunEnvelope,
  parseScopedTraceEnvelope,
  parseSubagentScope,
  type ScopedChildAnswerBody,
  type ScopedChildCancelBody,
  type ScopedChildHandle,
  type ScopedChildMessageBody,
} from "../src/lib/subagent-scoped-contracts";
import {
  answerScopedInteraction,
  cancelScopedInteraction,
  controlScopedChild,
  listScopedSubagents,
  readScopedRunEvents,
  replyScopedChildApproval,
  sendScopedChildMessage,
} from "../src/lib/subagent-scoped-client";

const FENCE = "f".repeat(64);
const CAPS = { read: true, write: true, approve: true };
const CALLS: { url: URL; method: string; body?: Record<string, unknown> }[] = [];
let route: (url: URL, method: string, body?: Record<string, unknown>) => Response;
const json = (value: unknown, status = 200) => new Response(JSON.stringify(value), { status, headers: { "Content-Type": "application/json" } });

const baseScope = (over: Record<string, unknown> = {}): Record<string, unknown> => ({
  principal_id: "owner", generation: 3, workspace_id: "ws1", session_id: "s1",
  peer_session_id: null, peer: null, range: "session", root_turn_id: null,
  tree_id: null, agent_id: null, task_id: null, activation_id: null, run_id: null,
  binding_revision: null, project_id: null, project_access_revision: null,
  capabilities: CAPS, fence: FENCE, ...over,
});
const pageScope = (over: Record<string, unknown> = {}) => baseScope(over);
const childScope = (agentId = "a1", over: Record<string, unknown> = {}) => baseScope({
  tree_id: "tree1", agent_id: agentId, task_id: "task1", activation_id: "act1",
  tree_revision: 2, tree_status: "open", member_revision: 4, member_status: "active",
  tree_root_turn_id: "turn-tree", task_revision: 1, activation_instance: 1, ...over,
});
const runScope = (over: Record<string, unknown> = {}) => childScope("a1", {
  run_id: "r1", selected: { task_id: "task1", activation_id: "act1", owner_turn_id: null, source_version: 1 }, ...over,
});
const summary = (agentId: string, path = agentId) => ({
  agent_id: agentId, tree_id: "tree1", root_turn_id: null, path,
  role: "agent", status: "active", profile: "worker", depth: 1, scope: childScope(agentId),
});
const taskRow = (ordinal: number) => ({
  id: `task-${ordinal}`, agent_id: "a1", tree_id: "tree1", ordinal, status: "running",
  run_id: "r1", parent_run_id: null, source_version: 1, provider_version: "sdk@1",
  profile_version: "worker@1", input: { text: "hi" }, input_hash: "h".repeat(64),
  request_key: "key-" + ordinal, request_hash: "r".repeat(64), revision: 1,
  input_closed: false, created_at: ordinal, finished_at: null,
});
const activationRow = (instance: number) => ({
  id: `act-${instance}`, agent_id: "a1", tree_id: "tree1", instance, status: "resident",
  provider_version: "sdk@1", cleanup_code: null, created_at: instance, resident_at: instance + 1, released_at: null,
});
const runRow = (runId = "r1", created = 1) => ({
  run_id: runId, task_id: "task1", agent_id: "a1", activation_id: "act1", tree_id: "tree1",
  owner_session_id: "s1", owner_turn_id: null, source_version: 1, created_at: created,
  status: "awaiting", code: null, trace_id: "trace1", root_span_id: "span1",
});
const event = (seq: number, runId = "r1") => ({ run_id: runId, seq, event_id: `e-${seq}`, kind: "text", data: {}, at: seq + 1 });
const approvalRecord = () => ({
  request_id: "req-1", call_id: "call-1", name: "shell", arguments: { command: "ls" },
  arguments_hash: "a".repeat(64), tool_hash: "b".repeat(64), expires_at: null,
});
const pendingRow = (status = "pending") => ({
  id: "req-1", kind: "user_input", status, revision: 1, workspace_id: "ws1", owner_id: "owner",
  session_id: "s1", run_id: "r1", turn_id: "turn1", request_key: "q-key", mode_revision: 0,
  payload: { questions: [{ id: "q1", prompt: "?", mode: "single", options: [{ id: "o1", label: "L", description: "" }], allow_text: true }] },
  response: null, created_at: 1, updated_at: 2,
});
const runView = (runId = "r1") => ({
  id: runId, request_key: "key", status: "awaiting", trace_id: "trace1", root_span_id: "span1",
  created_at: 1, finished_at: null, code: null, stop_requested: false,
});
const traceDetail = (spanRunId = "r1") => ({
  run_id: "r1", trace_id: "trace1", complete: false, reasons: [],
  spans: [{ run_id: spanRunId, trace_id: "trace1", span_id: "span1", parent_span_id: null, kind: "run", start: 1, end: null, status: "ok", attributes: {} }],
});
const HANDLE: ScopedChildHandle = { fence: FENCE, activation_id: "act1", task_id: "task1" };

beforeEach(() => {
  CALLS.length = 0;
  route = () => { throw new Error("unexpected request"); };
  vi.stubGlobal("fetch", vi.fn(async (input: RequestInfo | URL, options: RequestInit = {}) => {
    const url = new URL(String(input), "http://localhost");
    const method = options.method ?? "GET";
    const body = options.body ? JSON.parse(String(options.body)) as Record<string, unknown> : undefined;
    CALLS.push({ url, method, body });
    return route(url, method, body);
  }));
});
afterEach(() => {
  vi.unstubAllGlobals();
  vi.restoreAllMocks();
});

test("scope parsing fails closed on bad responses and missing identity", () => {
  const parsed = parseSubagentScope(runScope(), { workspaceId: "ws1", sessionId: "s1", agentId: "a1", runId: "r1" });
  expect(parsed.capabilities).toEqual(CAPS);
  expect(parsed.fence).toBe(FENCE);
  expect(parsed.selected).toEqual({ task_id: "task1", activation_id: "act1", owner_turn_id: null, source_version: 1 });

  const missingCaps = runScope(); delete missingCaps.capabilities;
  expect(() => parseSubagentScope(missingCaps, {})).toThrow();
  expect(() => parseSubagentScope({ ...runScope(), fence: "nothex" }, {})).toThrow();
  expect(() => parseSubagentScope(runScope(), { workspaceId: "other" })).toThrow();
  expect(() => parseSubagentScope(runScope(), { agentId: "a2" })).toThrow();
  expect(() => parseSubagentScope(runScope(), { runId: "r2" })).toThrow();
  expect(() => parseSubagentScope(null, {})).toThrow();
  expect(() => parseSubagentScope([runScope()], {})).toThrow();
});

test("root turn expectation distinguishes session-null from root-turn range", () => {
  expect(() => parseSubagentScope(childScope(), { rootTurnId: "t1" })).toThrow();
  expect(() => parseSubagentScope(childScope("a1", { range: "root_turn", root_turn_id: "t1" }), { rootTurnId: "t2" })).toThrow();
  expect(parseSubagentScope(childScope("a1", { range: "root_turn", root_turn_id: "t1" }), { rootTurnId: "t1" }).range).toBe("root_turn");
  // session范围：无agent时root_turn_id必须为null；带agent时允许树自身root turn。
  expect(parseSubagentScope(pageScope(), { rootTurnId: null }).root_turn_id).toBeNull();
  expect(() => parseSubagentScope(pageScope({ root_turn_id: "t1" }), { rootTurnId: null })).toThrow();
  expect(parseSubagentScope(childScope(), { sessionRange: true }).tree_root_turn_id).toBe("turn-tree");
  expect(() => parseSubagentScope(childScope("a1", { range: "root_turn", root_turn_id: "t1" }), { sessionRange: true })).toThrow();
});

test("members page parses summaries, enforces order and binding, tolerates extension fields", () => {
  const parsed = parseScopedMembersPage(
    { subagents: [summary("a1", "a"), summary("b1", "b")], next_cursor: "cur-1", scope: pageScope({ future_field: 1 }) },
    { workspaceId: "ws1", sessionId: "s1" },
  );
  expect(parsed.next_cursor).toBe("cur-1");
  expect(parsed.subagents.map(member => member.agent_id)).toEqual(["a1", "b1"]);
  expect(parsed.subagents[0]!.scope.agent_id).toBe("a1");
  expect("provider" in parsed.subagents[0]!).toBe(false);
  expect("future_field" in parsed.scope).toBe(false);

  expect(() => parseScopedMembersPage(
    { subagents: [summary("b1", "b"), summary("a1", "a")], next_cursor: null, scope: pageScope() },
    { workspaceId: "ws1", sessionId: "s1" },
  )).toThrow();
  const unbound = summary("a1"); (unbound.scope as Record<string, unknown>)["agent_id"] = "a2";
  expect(() => parseScopedMembersPage({ subagents: [unbound], next_cursor: null, scope: pageScope() }, { workspaceId: "ws1", sessionId: "s1" })).toThrow();
  expect(() => parseScopedMembersPage({ subagents: [], next_cursor: "cur", scope: pageScope() }, { workspaceId: "ws1", sessionId: "s1" })).toThrow();
  // 子scope必须与页scope同一读者身份：principal/generation/workspace/session任一漂移都拒绝。
  for (const drift of [
    { principal_id: "other" }, { generation: 2 }, { workspace_id: "ws2" }, { session_id: "s2" },
  ]) {
    const drifted = summary("a1");
    Object.assign(drifted.scope as Record<string, unknown>, drift);
    expect(() => parseScopedMembersPage(
      { subagents: [drifted], next_cursor: null, scope: pageScope() }, { workspaceId: "ws1", sessionId: "s1" },
    )).toThrow();
  }
  // root turn 范围的成员分页：页scope与每个子scope都必须处于该turn。
  const rootTurnScope = pageScope({ range: "root_turn", root_turn_id: "t1" });
  const rootChild = { ...summary("a1", "a"), scope: childScope("a1", { range: "root_turn", root_turn_id: "t1" }) };
  const rootPage = parseScopedMembersPage(
    { subagents: [rootChild], next_cursor: null, scope: rootTurnScope },
    { workspaceId: "ws1", sessionId: "s1", rootTurnId: "t1" },
  );
  expect(rootPage.scope.range).toBe("root_turn");
  expect(rootPage.subagents[0]!.scope.root_turn_id).toBe("t1");
  // 子scope仍处于session范围 → 拒绝。
  expect(() => parseScopedMembersPage(
    { subagents: [summary("a1", "a")], next_cursor: null, scope: rootTurnScope },
    { workspaceId: "ws1", sessionId: "s1", rootTurnId: "t1" },
  )).toThrow();
});

test("history pages validate per-kind rows, identity and ordering", () => {
  const expectation = { workspaceId: "ws1", sessionId: "s1", agentId: "a1" };
  const tasks = parseScopedHistoryPage({ tasks: [taskRow(1), taskRow(2)], next_cursor: "cur", scope: childScope() }, "tasks", expectation);
  expect(tasks.kind).toBe("tasks");
  expect(tasks.items.map(row => row.ordinal)).toEqual([1, 2]);
  const activations = parseScopedHistoryPage(
    { activations: [activationRow(1), activationRow(2)], next_cursor: null, scope: childScope() }, "activations", expectation,
  );
  expect(activations.items.map(row => row.status)).toEqual(["resident", "resident"]);
  const runs = parseScopedHistoryPage({ runs: [runRow("r0", 1), runRow("r1", 2)], next_cursor: null, scope: childScope() }, "runs", expectation);
  expect(runs.items[0]!.status).toBe("awaiting");
  expect(runs.items[0]!.owner_turn_id).toBeNull();

  expect(() => parseScopedHistoryPage({ tasks: [taskRow(2), taskRow(1)], next_cursor: null, scope: childScope() }, "tasks", expectation)).toThrow();
  expect(() => parseScopedHistoryPage({ runs: [runRow()], next_cursor: null, scope: childScope() }, "activations", expectation)).toThrow();
  const foreign = runRow(); (foreign as Record<string, unknown>)["agent_id"] = "a2";
  expect(() => parseScopedHistoryPage({ runs: [foreign], next_cursor: null, scope: childScope() }, "runs", expectation)).toThrow();
  // runs 额外身份：owner_session绑定、root turn归属、run_id去重。
  const drifted = runRow(); (drifted as Record<string, unknown>)["owner_session_id"] = "s2";
  expect(() => parseScopedHistoryPage({ runs: [drifted], next_cursor: null, scope: childScope() }, "runs", expectation)).toThrow();
  const offTurn = runRow(); (offTurn as Record<string, unknown>)["owner_turn_id"] = "t2";
  expect(() => parseScopedHistoryPage(
    { runs: [offTurn], next_cursor: null, scope: childScope("a1", { range: "root_turn", root_turn_id: "t1" }) },
    "runs", { ...expectation, rootTurnId: "t1" },
  )).toThrow();
  expect(parseScopedHistoryPage(
    { runs: [{ ...runRow(), owner_turn_id: "t1" }], next_cursor: null, scope: childScope("a1", { range: "root_turn", root_turn_id: "t1" }) },
    "runs", { ...expectation, rootTurnId: "t1" },
  ).items[0]!.owner_turn_id).toBe("t1");
  expect(() => parseScopedHistoryPage(
    { runs: [runRow("r1", 1), runRow("r1", 2)], next_cursor: null, scope: childScope() }, "runs", expectation,
  )).toThrow();
  const broken = runRow(); delete (broken as Record<string, unknown>).trace_id;
  expect(() => parseScopedHistoryPage({ runs: [broken], next_cursor: null, scope: childScope() }, "runs", expectation)).toThrow();
});

test("events page binds run identity and requires paired pagination", () => {
  const expectation = { workspaceId: "ws1", sessionId: "s1", agentId: "a1", runId: "r1" };
  const happy = parseScopedEventsPage(
    { events: [event(0), event(1)], event_count: 2, status: "awaiting", next_cursor: null, next_from_seq: null, scope: runScope() },
    expectation,
  );
  expect(happy.events).toHaveLength(2);
  expect(happy.status).toBe("awaiting");
  const paged = parseScopedEventsPage(
    { events: [event(0)], event_count: 9, status: "running", next_cursor: "cur", next_from_seq: 1, scope: runScope() },
    expectation,
  );
  expect(paged.next_from_seq).toBe(1);

  expect(() => parseScopedEventsPage(
    { events: [event(0, "other")], event_count: 1, status: "running", next_cursor: null, next_from_seq: null, scope: runScope() },
    expectation,
  )).toThrow();
  expect(() => parseScopedEventsPage(
    { events: [event(0)], event_count: 1, status: "running", next_cursor: "cur", next_from_seq: null, scope: runScope() },
    expectation,
  )).toThrow();
  expect(() => parseScopedEventsPage(
    { events: [event(0), event(1)], event_count: 1, status: "running", next_cursor: null, next_from_seq: null, scope: runScope() },
    expectation,
  )).toThrow();
});

test("envelopes verify run identity; approvals tolerate server-side run_id omission", () => {
  const expectation = { workspaceId: "ws1", sessionId: "s1", agentId: "a1", runId: "r1" };
  expect(parseScopedRunEnvelope({ scope: runScope(), run: runView() }, expectation).run.id).toBe("r1");
  expect(() => parseScopedRunEnvelope({ scope: runScope(), run: runView("r2") }, expectation)).toThrow();
  expect(parseScopedTraceEnvelope({ scope: runScope(), trace: traceDetail() }, expectation).trace.spans).toHaveLength(1);
  expect(() => parseScopedTraceEnvelope({ scope: runScope(), trace: traceDetail("r2") }, expectation)).toThrow();

  const approvals = parseScopedApprovalsEnvelope({ scope: runScope(), approvals: [approvalRecord()] }, expectation);
  expect(approvals.approvals[0]!.run_id).toBeUndefined();
  expect(parseScopedApprovalsEnvelope(
    { scope: runScope(), approvals: [{ ...approvalRecord(), run_id: "r1" }] }, expectation,
  ).approvals[0]!.run_id).toBe("r1");
  expect(() => parseScopedApprovalsEnvelope(
    { scope: runScope(), approvals: [{ ...approvalRecord(), run_id: "r2" }] }, expectation,
  )).toThrow();

  const interactions = parseScopedInteractionsEnvelope(
    { scope: runScope(), pending: [pendingRow()], mode: "execute", revision: 0 }, expectation,
  );
  expect(interactions.pending[0]!.kind).toBe("user_input");
  const foreignRow = pendingRow(); (foreignRow as Record<string, unknown>)["run_id"] = "r2";
  expect(() => parseScopedInteractionsEnvelope(
    { scope: runScope(), pending: [foreignRow], mode: "execute", revision: 0 }, expectation,
  )).toThrow();
  expect(() => parseScopedApprovalsEnvelope(null, expectation)).toThrow();
  expect(() => parseScopedRunEnvelope([], expectation)).toThrow();
});

test("scoped client reads build exact paths, queries and reject conflicting cursors locally", async () => {
  route = url => url.pathname.endsWith("/scope/members")
    ? json({ subagents: [], next_cursor: null, scope: pageScope({ range: "root_turn", root_turn_id: "t1" }) })
    : json({ events: [], event_count: 0, status: "queued", next_cursor: null, next_from_seq: null, scope: runScope() });
  const page = await listScopedSubagents("key", "ws1", "s1", { rootTurnId: "t1", cursor: "c", limit: 2 });
  expect(page.subagents).toEqual([]);
  const [list] = CALLS;
  expect(list!.method).toBe("GET");
  expect(list!.url.pathname).toBe("/v2/workspaces/ws1/sessions/s1/subagents/scope/members");
  expect(list!.url.searchParams.get("root_turn_id")).toBe("t1");
  expect(list!.url.searchParams.get("cursor")).toBe("c");
  expect(list!.url.searchParams.get("limit")).toBe("2");

  await readScopedRunEvents("key", "ws1", "s1", "a1", "r1", { fromSeq: 8 });
  const [events] = CALLS.slice(-1);
  expect(events!.url.pathname).toBe("/v2/workspaces/ws1/sessions/s1/subagents/a1/runs/r1/events");
  expect(events!.url.searchParams.get("from_seq")).toBe("8");

  CALLS.length = 0;
  await expect(readScopedRunEvents("key", "ws1", "s1", "a1", "r1", { cursor: "c", fromSeq: 5 })).rejects.toThrow();
  expect(CALLS).toHaveLength(0);
});

test("write posts carry the exact handle and receipts are echoed back faithfully", async () => {
  const body: ScopedChildMessageBody = { ...HANDLE, request_key: "k:1", text: "hi", wake: "queue_only" };
  route = (url, method) => method === "POST" && url.pathname.endsWith("/scoped/messages")
    ? json({ agent_id: "a1", message_id: "m1", seq: 2, accepted: true, started: false, delivery: "queued" })
    : json({ agent_id: "a1", interrupted: true, activation_id: "act1", task_id: "task1", stopped_run_ids: ["r1"], cleanup: [] });
  const receipt = await sendScopedChildMessage("key", "ws1", "s1", "a1", body, { rootTurnId: "t1", runId: "r1" });
  expect(receipt.started).toBe(false);
  const [sent] = CALLS;
  expect(sent!.method).toBe("POST");
  expect(sent!.url.pathname).toBe("/v2/workspaces/ws1/sessions/s1/subagents/a1/scoped/messages");
  expect(sent!.url.searchParams.get("root_turn_id")).toBe("t1");
  expect(sent!.url.searchParams.get("run_id")).toBe("r1");
  expect(sent!.body).toEqual({ fence: FENCE, activation_id: "act1", task_id: "task1", request_key: "k:1", text: "hi", wake: "queue_only" });

  const control = await controlScopedChild("key", "ws1", "s1", "a1", "interrupt", HANDLE, { runId: "r1" });
  const [posted] = CALLS.slice(-1);
  expect(posted!.url.pathname).toBe("/v2/workspaces/ws1/sessions/s1/subagents/a1/scoped/interrupt");
  expect(posted!.body).toEqual(HANDLE);
  expect(control.interrupted).toBe(true);
  expect(control.stopped_run_ids).toEqual(["r1"]);
  route = () => json({ agent_id: "a1", interrupted: true, activation_id: "act2", task_id: "task1", stopped_run_ids: [], cleanup: [] });
  await expect(() => controlScopedChild("key", "ws1", "s1", "a1", "interrupt", HANDLE)).rejects.toThrow();

  CALLS.length = 0;
  await expect(sendScopedChildMessage("key", "ws1", "s1", "a1", { ...body, fence: "bad" })).rejects.toThrow();
  expect(CALLS).toHaveLength(0);
});

test("approval replies are posted as-is; server denial surfaces and client never self-gates", async () => {
  route = () => json({ error: { code: "permission_denied" } }, 403);
  const reply = { request_key: "approval-key", call_id: "call-1", arguments_hash: "a".repeat(64), tool_hash: "b".repeat(64), allow: true, scope: "once" as const };
  const failure = replyScopedChildApproval("key", "ws1", "s1", "a1", "r1", "req-1", { ...HANDLE, reply }, { rootTurnId: "t1" });
  await expect(failure).rejects.toBeInstanceOf(RequestError);
  await expect(failure).rejects.toMatchObject({ status: 403, code: "permission_denied" });
  const [posted] = CALLS;
  expect(posted!.method).toBe("POST");
  expect(posted!.url.pathname).toBe("/v2/workspaces/ws1/sessions/s1/subagents/a1/runs/r1/approvals/req-1");
  expect(posted!.url.searchParams.get("root_turn_id")).toBe("t1");
  expect(posted!.body).toEqual({ ...HANDLE, reply });

  CALLS.length = 0;
  await expect(replyScopedChildApproval(
    "key", "ws1", "s1", "a1", "r1", "req-1",
    { ...HANDLE, reply: { ...reply, allow: false, scope: "session" } },
  )).rejects.toThrow();
  expect(CALLS).toHaveLength(0);
});

test("interaction answers and cancels bind the exact run and settled status", async () => {
  route = (url) => url.pathname.endsWith("/answer")
    ? json({ ...pendingRow("answered"), response: { answers: [] }, revision: 2, updated_at: 3 })
    : json({ ...pendingRow("cancelled"), response: { reason: "x" }, revision: 2, updated_at: 3 });
  const answerBody: ScopedChildAnswerBody = {
    ...HANDLE, call_id: "call-1",
    reply: { request_key: "mut-key", expected_revision: 1, answers: [{ question_id: "q1", option_ids: ["o1"], text: null }], confirmed: null },
  };
  const answered = await answerScopedInteraction("key", "ws1", "s1", "a1", "r1", "req-1", answerBody, { rootTurnId: "t1" });
  expect(answered.status).toBe("answered");
  const [answer] = CALLS;
  expect(answer!.url.pathname).toBe("/v2/workspaces/ws1/sessions/s1/subagents/a1/runs/r1/interactions/req-1/answer");
  expect(answer!.url.searchParams.get("root_turn_id")).toBe("t1");
  expect(answer!.body).toEqual(answerBody);

  const cancelBody: ScopedChildCancelBody = { ...HANDLE, call_id: "call-1", reply: { request_key: "mut-key", expected_revision: 1, reason: "x" } };
  const cancelled = await cancelScopedInteraction("key", "ws1", "s1", "a1", "r1", "req-1", cancelBody);
  expect(cancelled.status).toBe("cancelled");

  expect(() => parseScopedInteractionSettle(pendingRow(), "answer", { workspaceId: "ws1", sessionId: "s1", runId: "r1" })).toThrow();
  expect(() => parseScopedInteractionSettle(
    { ...pendingRow("answered"), run_id: "r2" }, "answer", { workspaceId: "ws1", sessionId: "s1", runId: "r1" },
  )).toThrow();
  await expect(() => answerScopedInteraction(
    "key", "ws1", "s1", "a1", "r1", "req-1",
    { ...answerBody, reply: { ...answerBody.reply, expected_revision: 0 } },
  )).rejects.toThrow();
});
