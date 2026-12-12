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
    if (url === "/v2/me") return respond({ principal_id: "owner-1", generation: 1, legacy: false, workspaces: [{ workspace_id: "local", role: "admin", approve: true }], target_keys: [] });
    if (url.includes("/workspace-review")) return respond({ selection: null, preparation: null,
      delivery_id: new URL(url, "http://localhost").searchParams.get("delivery_id"), source_message_id: null,
      execution: { current_phase: null, phases: [], source_run_id: null },
      capabilities: { can_select: false, can_collect: false, can_integrate: false, can_discard: false, can_approve: true, blocked_reasons: {} },
      project_access: null, user_preference: { source_message_id: null, mode: null, baseline_source: null, working_tree_allowed: false }, artifacts: [], actions: [] });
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
    if (url.includes("/subagents/scope/members")) {
      const parsed = new URL(url, "http://localhost");
      const session = parsed.pathname.split("/sessions/")[1]!.split("/")[0]!;
      const turn = parsed.searchParams.get("root_turn_id");
      const scope = { principal_id: "owner-1", generation: 1, workspace_id: "local", session_id: session,
        peer_session_id: session, peer: {}, range: "root_turn", root_turn_id: turn,
        tree_id: null, agent_id: null, task_id: null, activation_id: null, run_id: null,
        binding_revision: 1, project_id: null, project_access_revision: null,
        capabilities: { read: true, write: false, approve: false }, fence: "a".repeat(64) };
      return respond({ subagents: [{ agent_id: "sa-child", tree_id: "tree-1", root_turn_id: turn,
        path: "0/1", role: "agent", status: "active", profile: "样本子代理", depth: 1,
        scope: { ...scope, tree_id: "tree-1", agent_id: "sa-child" } }], next_cursor: null, scope });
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
    canWrite={true} canApprove={true} refresh={0} onClose={closed} onChanged={changed} {...props} />));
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
  vi.useRealTimers();
});

function body() { return document.body; }

function urls(part: string) { return calls.filter(call => call.url.includes(part)).map(call => call.url); }

test("run_id 为 null 时先经 turn 解析，能力请求携带解析出的运行", async () => {
  await render();
  expect(body().textContent).toContain("脚本沙箱");
  expect(body().textContent).toContain("等待审批");
  expect(urls("/execution-environment")).toHaveLength(1);
  expect(urls("/execution-environment")[0]).toContain("/sessions/sess-live/execution-environment?run_id=run-live");
  expect(urls("/sessions/sess-live/turns/turn-live").filter(u => !u.includes("/events?"))).toHaveLength(1);
  // beta 的 turn 与能力视图从未被请求
  expect(calls.some(call => call.url.includes(BETA.sessionId))).toBe(false);
  expect(body().textContent).not.toContain("dev_shell");
});

test("成员入口优先打开已启动的活跃任务，排队回报仍可精确查看", async () => {
  const original = mockFetch();
  vi.stubGlobal("fetch", vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
    const url = String(input instanceof Request ? input.url : input);
    if (url.includes("/collaboration/conversations/room-1/deliveries?")) {
      calls.push({ url, method: "GET" });
      return { ok: true, status: 200, json: async () => [
        { ...capturedDelivery("d-live", "alpha", "running", "sess-live", "turn-live"), created_at: 1 },
        { id: "waiting-report", target: { agent_id: "alpha", version: 1 }, status: "running", launch: null, code: null, created_at: 2 },
      ] };
    }
    return original(input, init);
  }));
  await render();
  expect(urls("/execution-environment")[0]).toContain("/sessions/sess-live/execution-environment?run_id=run-live");
  expect(body().textContent).not.toContain("投递尚未启动");
  const select = body().querySelector<HTMLSelectElement>("#collab-execution-select")!;
  expect(select.value).toBe("1");
  await render({ refresh: 1 });
  expect(select.value).toBe("1");
  calls.length = 0;
  await render({ deliveryId: "waiting-report" });
  expect(body().textContent).toContain("投递尚未启动");
  expect(urls("/execution-environment")).toHaveLength(0);
});

test("网页创建的角色能够读取工作区并启用当前运行的审批与停止", async () => {
  const agentId = "agent-00000000-0000-4000-8000-000000000001";
  const original = mockFetch();
  vi.stubGlobal("fetch", vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
    const url = String(input instanceof Request ? input.url : input);
    if (url.includes("/deliveries?")) return { ok: true, status: 200, json: async () => [
      capturedDelivery("d-live", agentId, "running", "sess-live", "turn-live"),
    ] };
    return original(input, init);
  }));
  await render({ memberId: agentId });
  expect(urls(`/agents/${agentId}/workspace-review`)).toHaveLength(1);
  const buttons = Array.from(body().querySelectorAll("button"));
  expect(buttons.find(button => button.textContent?.trim() === "允许一次")?.disabled).toBe(false);
  expect(buttons.find(button => button.textContent?.trim() === "停止执行")?.disabled).toBe(false);
});

test("网页创建但尚未执行的角色仍可读取工作区和选择工作模式", async () => {
  const agentId = "agent-00000000-0000-4000-8000-000000000001";
  const original = mockFetch();
  vi.stubGlobal("fetch", vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
    const url = String(input instanceof Request ? input.url : input);
    if (url.includes("/deliveries?")) return { ok: true, status: 200, json: async () => [] };
    if (url.includes("/workspace-review")) {
      const response = await original(input, init);
      const payload = await response.json() as Record<string, unknown>;
      return { ...response, json: async () => ({
        ...payload, project_access: "write",
        capabilities: { ...(payload.capabilities as Record<string, unknown>), can_select: true },
      }) };
    }
    return original(input, init);
  }));
  await render({ memberId: agentId });
  expect(urls(`/agents/${agentId}/workspace-review`)).toHaveLength(1);
  expect(body().textContent).toContain("该成员还没有已启动的执行记录。");
  expect(body().textContent).not.toContain("读取失败，请刷新");
  const modeButton = Array.from(body().querySelectorAll("button"))
    .find(button => button.textContent?.trim() === "工作模式");
  expect(modeButton?.disabled).toBe(false);
  expect(calls.some(call => call.url.includes("/execution-environment"))).toBe(false);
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

test("旧环境记录显示只读提示并可切换最新执行，无需新建会话", async () => {
  capabilities.set(ALPHA.runId, { ...record, binding_error: "environment_binding_changed" });
  const original = mockFetch();
  vi.stubGlobal("fetch", vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
    const response = await original(input, init);
    const url = String(input instanceof Request ? input.url : input);
    if (url.includes("/workspace-review") && url.includes(ALPHA.deliveryId)) {
      const value = await response.json() as Record<string, unknown>;
      return { ...response, json: async () => ({ ...value, read_only_reason: "environment_binding_changed" }) };
    }
    return response;
  }));
  await render({ deliveryId: ALPHA.deliveryId });
  expect(body().textContent).toContain("此执行记录只读");
  expect(body().textContent).not.toContain("请使用新会话");
  expect(body().textContent).not.toContain("重试读取");
  const latest = [...body().querySelectorAll<HTMLButtonElement>("button")].find(value => value.textContent === "查看最新执行");
  expect(latest).toBeTruthy();
  await act(async () => latest!.click()); await settle();
  expect(urls("/sessions/sess-live/execution-environment")).toHaveLength(1);
  expect(body().textContent).not.toContain("此执行记录只读");
  expect(calls.some(value => value.method !== "GET")).toBe(false);
});

test("最新未启动投递按创建时间展示，不借用 UUID 较大的旧运行", async () => {
  const original = mockFetch();
  vi.stubGlobal("fetch", vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
    const url = String(input instanceof Request ? input.url : input);
    if (url.includes("/deliveries?")) return { ok: true, status: 200, json: async () => [
      { ...capturedDelivery("z-old", "alpha", "failed", ALPHA.sessionId, ALPHA.turnId), created_at: 10, code: "permission_denied" },
      { id: "a-new", target: { agent_id: "alpha", version: 1 }, status: "failed", code: "execution_unknown", launch: null, created_at: 20 },
    ] };
    return original(input, init);
  }));
  await render();
  expect(body().textContent).toContain("投递尚未启动");
  expect(body().textContent).toContain("execution_unknown");
  expect(body().textContent).not.toContain("脚本沙箱");
  expect(calls.some(call => call.url.includes("/turns/"))).toBe(false);
  expect(calls.some(call => call.url.includes("/execution-environment"))).toBe(false);
  expect(urls("/workspace-review")[0]).toContain("delivery_id=a-new");
});

test("明确打开未启动投递时保持该记录，历史投递仍可手动选择", async () => {
  const original = mockFetch();
  vi.stubGlobal("fetch", vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
    const url = String(input instanceof Request ? input.url : input);
    if (url.includes("/deliveries?")) return { ok: true, status: 200, json: async () => [
      { id: "failed", target: { agent_id: "alpha", version: 1 }, status: "failed", code: "workspace_initialization_failed", launch: null, created_at: 10 },
      { ...capturedDelivery(ALPHA.deliveryId, "alpha", "completed", ALPHA.sessionId, ALPHA.turnId), created_at: 20 },
    ] };
    return original(input, init);
  }));
  await render({ deliveryId: "failed" });
  expect(body().textContent).toContain("工作区初始化未能启动");
  expect(calls.some(call => call.url.includes("/execution-environment"))).toBe(false);
  const select = body().querySelector<HTMLSelectElement>("#collab-execution-select")!;
  expect(select.value).toBe("1");
  await act(async () => { select.value = "0"; select.dispatchEvent(new Event("change", { bubbles: true })); });
  await settle();
  expect(urls("/execution-environment")[0]).toContain(ALPHA.runId);
});

test("找不到所点投递时不回落到其他执行", async () => {
  await render({ deliveryId: "missing" });
  expect(body().textContent).toContain("服务端返回的记录格式无效");
  expect(calls.some(call => call.url.includes("/turns/"))).toBe(false);
  expect(calls.some(call => call.url.includes("/execution-environment"))).toBe(false);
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


test("子代理列表限定所选根轮次并提供独立查看入口", async () => {
  await render();
  const scoped = calls.filter(call => call.url.includes("/subagents/scope/members"));
  expect(scoped).toHaveLength(1);
  expect(scoped[0]!.url).toContain("/sessions/sess-live/");
  expect(new URL(scoped[0]!.url, "http://localhost").searchParams.get("root_turn_id")).toBe("turn-live");
  expect(body().textContent).toContain("样本子代理");
  expect([...body().querySelectorAll("button")].some(button => button.textContent?.trim() === "查看")).toBe(true);
});


test("真实 current consumer 覆盖旧 writer launch，历史阶段保持只读", async () => {
  const original = mockFetch();
  capabilities.set("consumer-run", { ...record, session_id: "consumer-session", run_id: "consumer-run" });
  vi.stubGlobal("fetch", vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
    const url = String(input instanceof Request ? input.url : input);
    if (url.includes("/workspace-review")) {
      calls.push({ url, method: "GET" });
      const deliveryId = new URL(url, "http://localhost").searchParams.get("delivery_id");
      return { ok: true, status: 200, json: async () => ({ selection: null, preparation: null, delivery_id: deliveryId, source_message_id: null,
        execution: { current_phase: "consumer", source_run_id: "run-live", phases: [
          { phase: "writer", phase_index: 1, session_id: "sess-live", segment_id: "writer-segment", turn_id: "turn-live", run_id: "run-live", status: "completed", is_current: false, mode: "isolated", access: "write", baseline_source: "git_head" },
          { phase: "consumer", phase_index: 2, session_id: "consumer-session", segment_id: "consumer-segment", turn_id: "consumer-turn", run_id: "consumer-run", status: "running", is_current: true, mode: "isolated", access: "read", baseline_source: "git_head" },
        ] }, capabilities: { can_select: false, can_collect: false, can_integrate: false, can_discard: false, can_approve: true, blocked_reasons: {} }, project_access: "write",
        user_preference: { source_message_id: null, mode: null, baseline_source: null, working_tree_allowed: false }, artifacts: [], actions: [] }) };
    }
    return original(input, init);
  }));
  await render(); await settle();
  expect(body().querySelector("[data-current-workspace-run]")?.textContent).toBe("consumer-run");
  expect(body().querySelector("[data-source-writer-run]")?.textContent).toBe("run-live");
  expect(calls.some(call => call.url.includes("/sessions/consumer-session/execution-environment?run_id=consumer-run"))).toBe(true);
  const history = [...body().querySelectorAll<HTMLButtonElement>("button")].find(button => button.textContent === "查看历史运行");
  expect(history).toBeTruthy();
  await act(async () => history!.click()); await settle();
  expect(body().textContent).toContain("正在查看历史阶段，只读");
  expect([...body().querySelectorAll<HTMLButtonElement>("button")].find(button => button.textContent === "停止执行")?.disabled).toBe(true);
  const decision = [...body().querySelectorAll<HTMLButtonElement>("button")].find(button => button.textContent === "允许一次");
  expect(decision?.disabled).toBe(true);
  expect(calls.filter(call => call.method === "POST")).toHaveLength(0);
});


test("bootstrap 批准后同阶段迟到的 write 审批自动出现且保留提问草稿", async () => {
  vi.useFakeTimers();
  const original = mockFetch();
  let approved = false, writeReady = false;
  const question = { ...interactions.pending[0]!, id: "draft-question", kind: "user_input", revision: 1,
    payload: { questions: [{ id: "q1", prompt: "保留当前草稿", mode: "text", options: [], allow_text: true }] } };
  const respond = (value: unknown) => ({ ok: true, status: 200, json: async () => value });
  vi.stubGlobal("fetch", vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
    const url = String(input instanceof Request ? input.url : input);
    if (url.includes("/execution-environment") && url.includes("run_id=run-live")) {
      calls.push({ url, method: "GET" });
      return respond({ ...record, session_id: "sess-live", run_id: "run-live", run_status: "awaiting",
        pending_approvals: approved ? writeReady ? [{ ...record.pending_approvals[0]!, request_id: "write-request", call_id: "write-call", name: "sandbox_write", arguments: { path: "result.txt", content: "完成" } }] : [] : record.pending_approvals });
    }
    if (url.endsWith("/turns/turn-live/approvals/req-1") && init?.method === "POST") {
      calls.push({ url, method: "POST", body: JSON.parse(String(init.body)) }); approved = true;
      return respond({ session_id: "sess-live", request_key: "approved", status: "completed" });
    }
    if (url.endsWith("/sessions/sess-live/interactions")) { calls.push({ url, method: "GET" }); return respond({ mode: "execute", revision: 1, pending: [question] }); }
    return original(input, init);
  }));
  await render();
  await act(async () => [...body().querySelectorAll<HTMLButtonElement>("button")].find(button => button.textContent === "允许一次")!.click());
  await settle();
  expect(body().textContent).not.toContain("sandbox_write");
  const input = body().querySelector<HTMLTextAreaElement>('textarea[aria-label="保留当前草稿"]')!;
  expect(input).toBeTruthy();
  await act(async () => { Object.getOwnPropertyDescriptor(HTMLTextAreaElement.prototype, "value")!.set!.call(input, "未提交的回答"); input.dispatchEvent(new Event("input", { bubbles: true })); input.focus(); });
  const beforeDeliveries = calls.filter(call => call.url.includes("/deliveries?")).length;
  writeReady = true;
  await act(async () => { await vi.advanceTimersByTimeAsync(1500); });
  await settle();
  expect(body().textContent).toContain("sandbox_write");
  expect(body().querySelector('textarea[aria-label="保留当前草稿"]')).toBe(input);
  expect(input.value).toBe("未提交的回答");
  expect(document.activeElement).toBe(input);
  expect(calls.filter(call => call.url.includes("/deliveries?")).length).toBe(beforeDeliveries);
  const decisions = calls.filter(call => call.method === "POST"); expect(decisions).toHaveLength(1);
  expect(calls.filter(call => call.url.includes("/execution-environment") && call.url.includes("run_id=run-live")).length).toBeGreaterThanOrEqual(3);
  await act(async () => root.render(null));
  const afterUnmount = calls.length;
  await act(async () => { await vi.advanceTimersByTimeAsync(5000); });
  expect(calls).toHaveLength(afterUnmount);
});


test("旧阶段轮询的迟到审批不会回填新选择", async () => {
  vi.useFakeTimers();
  const original = mockFetch();
  let hold = false, release!: (value: { ok: boolean; status: number; json: () => Promise<unknown> }) => void;
  const gate = new Promise<{ ok: boolean; status: number; json: () => Promise<unknown> }>(resolve => { release = resolve; });
  let pollSignal: AbortSignal | null | undefined;
  vi.stubGlobal("fetch", vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
    const url = String(input instanceof Request ? input.url : input);
    if (hold && url.includes("/execution-environment?run_id=run-live")) {
      calls.push({ url, method: "GET" }); pollSignal = init?.signal; return gate;
    }
    return original(input, init);
  }));
  await render(); hold = true;
  await act(async () => { await vi.advanceTimersByTimeAsync(1500); });
  expect(pollSignal).toBeTruthy();
  const select = body().querySelector<HTMLSelectElement>("#collab-execution-select")!;
  await act(async () => { select.value = "1"; select.dispatchEvent(new Event("change", { bubbles: true })); });
  await settle(); expect(pollSignal?.aborted).toBe(true);
  await act(async () => { release({ ok: true, status: 200, json: async () => ({ ...record, session_id: "sess-live", run_id: "run-live", pending_approvals: [{ ...record.pending_approvals[0]!, name: "旧阶段迟到写入" }] }) }); await gate; });
  await settle();
  expect(body().textContent).not.toContain("旧阶段迟到写入");
  expect(body().textContent).toContain(ALPHA.runId);
});


test("同一投递的父详情 refresh 不取消正在校验身份的收集请求", async () => {
  const original = mockFetch();
  const hex = "a".repeat(64);
  let holdNextMe = false, release!: (value: { ok: boolean; status: number; json: () => Promise<unknown> }) => void;
  const gate = new Promise<{ ok: boolean; status: number; json: () => Promise<unknown> }>(resolve => { release = resolve; });
  const respond = (value: unknown) => ({ ok: true, status: 200, json: async () => value });
  vi.stubGlobal("fetch", vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
    const url = String(input instanceof Request ? input.url : input);
    if (url === "/v2/me" && holdNextMe) { holdNextMe = false; calls.push({ url, method: "GET" }); return gate; }
    if (url.includes("/workspace-review")) {
      calls.push({ url, method: "GET" });
      return respond({ selection: null, delivery_id: "d-live", source_message_id: "message-live", project_access: "write",
        preparation: { id: "preparation", segment_id: "writer-segment", phase: "ready", revision: 2, run_id: "writer-run", binding: null, directory: ".agent-workspaces/peer", write_revision: 1, dirty: true, baseline_source: "git_head", access: "write", active_action_id: null, artifacts: [] },
        execution: { current_phase: "consumer", source_run_id: "writer-run", phases: [
          { phase: "writer", phase_index: 1, session_id: "writer-session", segment_id: "writer-segment", turn_id: "writer-turn", run_id: "writer-run", status: "completed", is_current: false, mode: "isolated", access: "write", baseline_source: "git_head" },
          { phase: "consumer", phase_index: 2, session_id: "sess-live", segment_id: "consumer-segment", turn_id: "turn-live", run_id: "run-live", status: "completed", is_current: true, mode: "isolated", access: "read", baseline_source: "git_head" },
        ] }, capabilities: { can_select: true, can_collect: true, can_integrate: false, can_discard: false, can_approve: true, blocked_reasons: {} },
        user_preference: { source_message_id: "message-live", mode: null, baseline_source: null, working_tree_allowed: false }, artifacts: [], actions: [] });
    }
    if (url.endsWith("/workspace/collect") && init?.method === "POST") {
      calls.push({ url, method: "POST", body: JSON.parse(String(init.body)) });
      return respond({ id: "collected", preparation_id: "preparation", segment_id: "writer-segment", source_run_id: "writer-run", write_revision: 1,
        patch: { mode: "isolated_write", source_project_id: "project", workspace_project_id: "project", directory: ".agent-workspaces/peer", input_version: 1, baseline_fingerprint: hex, changes: [], truncated: false, created_at: 1, fingerprint: hex } });
    }
    return original(input, init);
  }));
  await render(); await settle();
  const collect = [...body().querySelectorAll<HTMLButtonElement>("button")].find(button => button.textContent === "收集变更")!;
  expect(collect.disabled).toBe(false);
  holdNextMe = true;
  await act(async () => { collect.click(); await Promise.resolve(); });
  expect(collect.disabled).toBe(true);
  await render({ refresh: 1 }); await settle();
  expect(body().querySelector('[data-current-workspace-run]')?.textContent).toBe("run-live");
  expect([...body().querySelectorAll<HTMLButtonElement>("button")].find(button => button.textContent === "收集变更")).toBe(collect);
  await act(async () => { release(respond({ principal_id: "owner-1", generation: 1, legacy: false, workspaces: [{ workspace_id: "local", role: "admin", approve: true }], target_keys: [] })); await gate; });
  await settle();
  const writes = calls.filter(call => call.url.endsWith("/workspace/collect") && call.method === "POST");
  expect(writes).toHaveLength(1);
  expect(writes[0]!.url).toContain("/executions/d-live/workspace/collect");
  expect([...body().querySelectorAll<HTMLButtonElement>("button")].find(button => button.textContent === "收集变更" || button.textContent === "重新收集")?.disabled).toBe(false);
});

test("执行记录下拉项显示序号、时间与触发消息摘要，状态页展示工具调用与回复时间线", async () => {
  const original = mockFetch();
  vi.stubGlobal("fetch", vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
    const url = String(input instanceof Request ? input.url : input);
    if (url.includes("/turns/turn-live/events?")) {
      calls.push({ url, method: "GET" });
      return {
        ok: true,
        status: 200,
        json: async () => [
          {
            run_id: "run-live",
            seq: 1,
            kind: "tool_start",
            data: { step_index: 0, call_id: "c1", name: "sandbox_shell", arguments: { command: "npm test -- audio.spec.js" } },
          },
          {
            run_id: "run-live",
            seq: 2,
            kind: "tool_end",
            data: { step_index: 0, call_id: "c1", name: "sandbox_shell", status: "ok", result_available: true, value: { stdout: "6 passed", exit_code: 0 } },
          },
          {
            run_id: "run-live",
            seq: 3,
            kind: "text",
            data: { step_index: 1, text: "已抽离 audio.js 并通过全部 6 项单测。" },
          },
        ],
      };
    }
    return original(input, init);
  }));
  await render({
    messagePreviews: {
      "m-d-live": { text: "@alpha 把 game.js 里的 WebAudio 蜂鸣逻辑抽离成独立 audio.js", createdAt: 1797097000 },
      [`m-${ALPHA.deliveryId}`]: { text: "@alpha 先检查目录结构", createdAt: 1797096000 },
    },
  });
  await settle();

  const options = [...body().querySelectorAll<HTMLOptionElement>("#collab-execution-select option")].map(o => o.textContent ?? "");
  expect(options[0]).toContain("#2");
  expect(options[0]).toContain("执行中");
  expect(options[0]).toContain("把 game.js 里的 WebAudio");
  expect(options[1]).toContain("#1");
  expect(options[1]).toContain("先检查目录结构");

  const trigger = body().querySelector("[data-execution-trigger]");
  expect(trigger?.textContent).toContain("把 game.js 里的 WebAudio 蜂鸣逻辑抽离成独立 audio.js");

  const timeline = body().querySelector("[data-execution-timeline]");
  expect(timeline?.textContent).toContain("已抽离 audio.js 并通过全部 6 项单测。");
  expect(timeline?.textContent).toContain("npm test -- audio.spec.js");
  expect(body().querySelector("details.collab-meta-fold")?.textContent).toContain("运行配置与环境");
});
