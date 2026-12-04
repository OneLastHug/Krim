import { act } from "react";
import { createRoot, type Root } from "react-dom/client";
import { afterEach, beforeEach, expect, test, vi } from "vitest";
import ExecutionDetails, { parseCapability, parseDeliveries, parseSubagents, parseTurn, type ExecutionDetailsProps } from "./ExecutionDetails";

// 投递/turn/run 取自 tests/agent_core/fixtures/collaboration_s7_api_r10.json 的实际捕获。
const ALPHA = {
  deliveryId: "c712bbcee7d64d40b98daa7a69e3008c",
  sessionId: "682c5c65-3d03-4352-8768-6a8f29ffc8b4",
  turnId: "7676274e-e4e6-4406-baa2-eab1bd8c5478",
  runId: "150cfd0f-3ddd-4851-957d-d35e62d840c9",
};
const BETA = {
  deliveryId: "f76a434afb704ed98a132bf6e337d067",
  sessionId: "af43a432-00a5-416d-bc55-01e408c579fc",
  turnId: "aa65fe44-28f4-4717-afdc-f992b7d5f6e9",
  runId: "7f58c19f-2980-4ec5-8c7d-82d02b231786",
};

let root: Root;
let host: HTMLDivElement;
const changed = vi.fn();
const closed = vi.fn();
const calls: { url: string; method: string; body?: unknown }[] = [];

// r10 捕获形状：launch.run_id 为 null，target 是 {agent_id, version}。
function capturedDelivery(id: string, agent: string, status: string, sessionId: string, turnId: string) {
  return {
    id, message_id: "m-" + id,
    target: { agent_id: agent, version: 1 },
    status,
    launch: { delivery_id: id, agent_thread_id: "thread-" + id, context_segment_id: "cs-" + id, session_id: sessionId, turn_id: turnId, run_id: null },
    code: null, reply_message_id: null,
  };
}

function capturedTurn(turnId: string, sessionId: string, runId: string | null, status = "completed") {
  return { id: turnId, session_id: sessionId, status, run_id: runId, code: null };
}

const record = {
  schema_version: "execution-capabilities/1",
  session_id: ALPHA.sessionId, run_id: ALPHA.runId, project_id: null,
  environment: { kind: "sandbox", selection_source: "project", binding_revision: 3 },
  environment_label: "脚本沙箱", environment_unavailable_reason: null,
  binding_error: null, source_error: null,
  role: { agent: { agent_id: "alpha", version: 4 }, name: "alpha", role_prompt: "提示词", model_selection: null, tools: ["collab_send"], may_delegate: false },
  configured_role: { name: "alpha", role_prompt: "提示词", model_selection: null, tools: ["collab_send"], may_delegate: false },
  model_catalog: null,
  configured_model: { gateway_id: "g", model_id: "m1", reasoning_level: "high" },
  model_source: "role",
  session_frozen_model: { model: "m1", reasoning_effort: "high" },
  run_frozen_model: { model: "m1", reasoning_effort: "high" },
  run_status: "awaiting",
  context: { source: "session.context_policy", policy: { max_tokens: 100000, compaction_trigger_tokens: 80000, reserved_output_tokens: 16000, max_bytes: 20000000, max_messages: 2000, counter_version: "v1" } },
  environment_tools: ["sandbox_read"],
  role_tool_ceiling: ["collab_send"], source_tool_ceiling: null,
  policy_eligible_tools: ["collab_send", "sandbox_read"],
  tools: [
    { name: "collab_send", eligible: true, approval: "not_required" },
    { name: "shell", eligible: false, unavailable_reason: "project_not_associated" },
    { name: "old_tool", kind: "last_request", eligible: false, unavailable_reason: "requires_runtime_recheck", last_model_fingerprint: "f2" },
  ],
  last_model_request_tools: { tools: [{ name: "collab_send", fingerprint: "f1" }, { name: "old_tool", fingerprint: "f2" }] },
  pending_approvals: [{
    call_id: "call-1", name: "shell", request_id: "req-1",
    arguments: { command: "ls" }, arguments_hash: "a".repeat(64), tool_hash: "b".repeat(64), expires_at: 9,
  }],
  execution_policy: "manual",
};

const subagent = {
  agent_id: "sa-1", tree_id: "tree-1", path: "0", role: "root", status: "active", depth: 0,
  profile: "family", provider: "krim", workdir: null, revision: 1, current_task_id: null,
  parent_path: null, tree_status: "open", route_key: null, activation: null, task: null, title: "样本子代理",
};

const interactions = {
  mode: "execute", revision: 1,
  pending: [{
    id: "int-1", kind: "plan_confirmation", status: "pending", revision: 2,
    workspace_id: "local", owner_id: "owner-1", session_id: "sess-live",
    run_id: "run-live", turn_id: "turn-live", request_key: "rk-1", mode_revision: 1,
    payload: { plan: "第一步\n第二步" }, response: null, created_at: 1, updated_at: 2,
  }],
};

const turns = new Map<string, { turnId: string; sessionId: string; runId: string | null }>([
  [ALPHA.turnId, { turnId: ALPHA.turnId, sessionId: ALPHA.sessionId, runId: ALPHA.runId }],
  [BETA.turnId, { turnId: BETA.turnId, sessionId: BETA.sessionId, runId: BETA.runId }],
  ["turn-live", { turnId: "turn-live", sessionId: "sess-live", runId: "run-live" }],
]);
const capabilities = new Map<string, unknown>([
  [ALPHA.runId, record],
  ["run-live", { ...record, session_id: "sess-live", run_id: "run-live" }],
]);

function mockFetch() {
  return vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
    const url = String(input instanceof Request ? input.url : input);
    const body = init?.body === undefined ? undefined : JSON.parse(String(init.body));
    calls.push({ url, method: init?.method ?? "GET", body });
    const respond = (payload: unknown, ok = true, status = 200) => ({ ok, status, json: async () => payload });
    if (url.includes("/collaboration/conversations/room-1/deliveries?")) {
      return respond([
        capturedDelivery(ALPHA.deliveryId, "alpha", "completed", ALPHA.sessionId, ALPHA.turnId),
        capturedDelivery(BETA.deliveryId, "beta", "completed", BETA.sessionId, BETA.turnId),
        capturedDelivery("d-live", "alpha", "running", "sess-live", "turn-live"),
      ]);
    }
    const turn = url.match(/\/sessions\/([^/]+)\/turns\/([^/?]+)/);
    if (turn) {
      const known = turns.get(turn[2]!);
      if (!known) return respond({ error: { code: "not_found" } }, false, 404);
      // 返回存储的 turn 本体；会话与投递的一致性由组件核对（模拟错误服务端返回）。
      return respond(capturedTurn(known.turnId, known.sessionId, known.runId));
    }    if (url.includes("/execution-environment")) {
      const runId = url.match(/[?&]run_id=([^&]+)/)?.[1];
      const payload = runId ? capabilities.get(decodeURIComponent(runId)) : undefined;
      return payload === undefined ? respond({ error: { code: "not_found" } }, false, 404) : respond(payload);
    }
    if (url.includes("/subagents")) return respond({ subagents: [subagent], next_after_path: null });
    if (url.includes("/interactions")) {
      if (url.endsWith("/answer") || url.endsWith("/cancel")) return respond({ request_id: "int-1", status: "answered" });
      return respond(interactions);
    }
    if (url.includes("/approvals/req-1")) return respond({ session_id: ALPHA.sessionId, request_key: body?.request_key, status: "completed" });
    if (url.endsWith("/cancel")) return respond({ cancelled: true });
    return respond({ error: { code: "not_found" } }, false, 404);
  });
}

async function settle() {
  for (let i = 0; i < 60; i++) await act(async () => { await Promise.resolve(); });
}

async function render(props?: Partial<ExecutionDetailsProps>) {
  await act(async () => root.render(<ExecutionDetails
    apiKey="key-1" workspace="local" roomId="room-1" memberId="alpha" memberName="样本成员"
    canWrite={true} refresh={0} onClose={closed} onChanged={changed} {...props} />));
  await settle();
}

beforeEach(() => {
  calls.length = 0;
  changed.mockReset(); closed.mockReset();
  turns.set(ALPHA.turnId, { turnId: ALPHA.turnId, sessionId: ALPHA.sessionId, runId: ALPHA.runId });
  turns.set(BETA.turnId, { turnId: BETA.turnId, sessionId: BETA.sessionId, runId: BETA.runId });
  turns.set("turn-live", { turnId: "turn-live", sessionId: "sess-live", runId: "run-live" });
  capabilities.set(ALPHA.runId, record);
  capabilities.set("run-live", { ...record, session_id: "sess-live", run_id: "run-live" });
  vi.stubGlobal("fetch", mockFetch());
  (globalThis as typeof globalThis & { IS_REACT_ACT_ENVIRONMENT: boolean }).IS_REACT_ACT_ENVIRONMENT = true;
  host = document.createElement("div");
  document.body.append(host);
  root = createRoot(host);
});
afterEach(async () => {
  await act(async () => root.unmount());
  host.remove();
  vi.unstubAllGlobals();
});

function body() { return document.body; }

function urls(part: string) { return calls.filter(call => call.url.includes(part)).map(call => call.url); }

test("run_id 为 null 时先经 turn 解析，能力请求携带解析出的运行", async () => {
  await render();
  expect(body().textContent).toContain("脚本沙箱");
  expect(body().textContent).toContain("等待审批");
  expect(urls("/execution-environment")).toHaveLength(1);
  expect(urls("/execution-environment")[0]).toContain("/sessions/sess-live/execution-environment?run_id=run-live");
  expect(urls("/sessions/sess-live/turns/turn-live")).toHaveLength(1);
  // beta 的 turn 与能力视图从未被请求
  expect(calls.some(call => call.url.includes(BETA.sessionId))).toBe(false);
  expect(body().textContent).not.toContain("dev_shell");
});

test("多条执行记录可切换且只取所选投递的 turn 与运行", async () => {
  await render();
  const select = body().querySelector<HTMLSelectElement>("#collab-execution-select");
  expect(select?.options).toHaveLength(2);
  await act(async () => {
    select!.value = "1";
    select!.dispatchEvent(new Event("change", { bubbles: true }));
  });
  await settle();
  const fetched = urls("/execution-environment");
  expect(fetched).toHaveLength(2);
  expect(fetched[1]).toContain(`/sessions/${ALPHA.sessionId}/execution-environment?run_id=${ALPHA.runId}`);
  expect(urls(`/sessions/${ALPHA.sessionId}/turns/${ALPHA.turnId}`).length).toBeGreaterThanOrEqual(1);
});

test("没有已启动投递时显示空态且不读取 turn 或能力视图", async () => {
  const fetch = vi.fn(async (input: RequestInfo | URL) => {
    const url = String(input instanceof Request ? input.url : input);
    calls.push({ url, method: "GET" });
    return { ok: true, status: 200, json: async () => [] };
  });
  vi.stubGlobal("fetch", fetch);
  await render();
  expect(body().textContent).toContain("该成员还没有已启动的执行记录。");
  expect(calls.some(call => call.url.includes("/execution-environment"))).toBe(false);
  expect(calls.some(call => call.url.includes("/turns/"))).toBe(false);
});

test("owner-only 视图返回 404 时显示无权并清空记录", async () => {
  capabilities.delete("run-live");
  await render();
  expect(body().textContent).toContain("当前身份无权读取此执行记录。");
  expect(body().textContent).not.toContain("脚本沙箱");
  expect(body().textContent).not.toContain("样本子代理");
});

test("turn 与所选投递不一致时不显示记录", async () => {
  turns.set("turn-live", { turnId: "turn-live", sessionId: "sess-other", runId: "run-live" });
  await render();
  expect(body().textContent).toContain("返回的执行轮次与所选投递不一致，已停止显示。");
  expect(calls.some(call => call.url.includes("/execution-environment"))).toBe(false);
});

test("turn 尚无运行时显示等待且不发能力请求", async () => {
  turns.set("turn-live", { turnId: "turn-live", sessionId: "sess-live", runId: null });
  await render();
  expect(body().textContent).toContain("投递已启动，运行尚未开始");
  expect(calls.some(call => call.url.includes("/execution-environment"))).toBe(false);
});

test("允许/拒绝走 turn approvals 端点，允许可携带会话范围，拒绝固定单次", async () => {
  await render();
  const buttons = () => Array.from(body().querySelectorAll("button")).filter(item => ["允许一次", "允许本会话", "拒绝"].includes(item.textContent?.trim() ?? ""));
  expect(buttons().length).toBe(3);
  const [once, session, deny] = buttons();
  await act(async () => once!.click());
  await settle();
  let reply = calls.find(call => call.url.endsWith("/approvals/req-1"));
  expect(reply?.method).toBe("POST");
  expect(reply?.body).toMatchObject({ call_id: "call-1", arguments_hash: "a".repeat(64), tool_hash: "b".repeat(64), allow: true });
  expect(reply?.body).not.toHaveProperty("scope");
  expect(changed).toHaveBeenCalled();
  await act(async () => session!.click());
  await settle();
  reply = calls.filter(call => call.url.endsWith("/approvals/req-1")).at(-1);
  expect(reply?.body).toMatchObject({ allow: true, scope: "session" });
  await act(async () => deny!.click());
  await settle();
  reply = calls.filter(call => call.url.endsWith("/approvals/req-1")).at(-1);
  expect(reply?.body).toMatchObject({ allow: false });
  expect(reply?.body).not.toHaveProperty("scope");
});

test("计划确认走 interactions answer 端点并携带请求修订", async () => {
  await render();
  expect(body().textContent).toContain("计划确认");
  expect(body().textContent).toContain("第一步");
  const confirm = Array.from(body().querySelectorAll("button")).find(item => item.textContent?.trim() === "确认执行");
  await act(async () => confirm!.click());
  await settle();
  const answer = calls.find(call => call.url.endsWith("/interactions/int-1/answer"));
  expect(answer?.method).toBe("POST");
  expect(answer?.body).toMatchObject({ expected_revision: 2, answers: [], confirmed: true });
  expect(changed).toHaveBeenCalled();
});

test("停止执行调用投递取消并触发上级刷新；不可写时禁用", async () => {
  await render({ canWrite: false });
  let stop = Array.from(body().querySelectorAll("button")).find(item => item.textContent?.trim() === "停止执行");
  expect(stop).toBeTruthy();
  expect(stop!.disabled).toBe(true);
  await render({ canWrite: true });
  stop = Array.from(body().querySelectorAll("button")).find(item => item.textContent?.trim() === "停止执行");
  expect(stop!.disabled).toBe(false);
  await act(async () => stop!.click());
  await settle();
  const cancel = calls.find(call => call.url.endsWith("/deliveries/d-live/cancel"));
  expect(cancel?.method).toBe("POST");
  expect(changed).toHaveBeenCalled();
});

test("解析器拒绝不完整或跨运行的记录", () => {
  expect(() => parseCapability({ ...record, schema_version: "other/1" })).toThrow();
  expect(() => parseCapability({ ...record, tools: "no" })).toThrow();
  expect(() => parseCapability({ ...record, pending_approvals: [{ name: "shell" }] })).toThrow();
  expect(() => parseSubagents({ subagents: [{ agent_id: "x" }] })).toThrow();
  expect(parseSubagents({ subagents: [subagent], next_after_path: "9" }).truncated).toBe(true);
  const page = parseDeliveries([capturedDelivery("d-1", "alpha", "completed", "sess-1", "t-1")]);
  expect(page.complete).toBe(true);
  expect(page.entries[0]!.targetId).toBe("alpha");
  expect(page.entries[0]!.launch!.runId).toBeNull();
  expect(() => parseDeliveries({ items: [{ id: "d", target: { version: 1 } }] })).toThrow();
  const turn = parseTurn(capturedTurn("t-1", "sess-1", null));
  expect(turn).toEqual({ turnId: "t-1", sessionId: "sess-1", status: "completed", runId: null });
  expect(() => parseTurn({ id: "t", session_id: 5 })).toThrow();
});
