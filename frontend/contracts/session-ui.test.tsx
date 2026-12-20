import { act } from "react";
import { createRoot, type Root } from "react-dom/client";
import { StrictMode } from "react";
import { afterEach, beforeEach, expect, test, vi } from "vitest";
import { App } from "../src/App";
import { CURRENT, INTENTS, KNOWN, prepareIntent, readDraft, readIntents, saveDraft } from "../src/lib/session-requests";
import { parseSession } from "../src/lib/session-contracts";
import { navigationObservation, navigationObservationPage } from "./observability-navigation-fixture";

let root: Root, container: HTMLDivElement;
let override: ((path: string, options: RequestInit) => Response | Promise<Response> | undefined) | undefined;
const releases: (() => void)[] = [];
const calls: { path: string; method: string; body: unknown }[] = [];
let initialTurn: ReturnType<typeof turn> | null = null;
const CONTROLS = "krim.agent-core.controls/1";
const json = (body: unknown, status = 200) => new Response(JSON.stringify(body), { status, headers: { "Content-Type": "application/json" } });
const session = (id = "A", key = "created") => ({ id, workspace_id: "local", owner_id: "local", create_key: key, title: "演示", target_key: "target-http", target_fingerprint: "0".repeat(64), context_policy: { max_bytes: 131072, max_messages: 256, reserved_output_tokens: 2048, counter_version: "approx-utf8/1" }, revision: 0, status: "open", dispatch_paused: false, created_at: 1, closed_at: null });
beforeEach(() => {
  localStorage.clear(); history.replaceState({}, "", "/ui/?view=chat"); calls.length = 0; override = undefined; initialTurn = null;
  container = document.createElement("div"); document.body.append(container); root = createRoot(container);
  (globalThis as unknown as { IS_REACT_ACT_ENVIRONMENT: boolean }).IS_REACT_ACT_ENVIRONMENT = true;
  vi.stubGlobal("fetch", vi.fn(async (input: RequestInfo | URL, options: RequestInit = {}) => {
    const path = String(input), method = options.method ?? "GET", body: unknown = options.body ? JSON.parse(String(options.body)) : null;
    calls.push({ path, method, body });
    const overridden = override?.(path, options); if (overridden !== undefined) return overridden;
    if (path === "/healthz") return json({ http_enabled: false });
    if (path === "/v2/me") return json({ principal_id: "local", generation: 1, legacy: true, target_keys: ["target-http"], workspaces: [{ workspace_id: "local", role: "admin", approve: true }] });
    // 账号接入后的新身份链路：legacy服务器资料返回409 account_management_unavailable，接入信息404。
    if (path === "/v2/me/profile") return json({ error: { code: "account_management_unavailable" } }, 409);
    if (path.startsWith("/v2/targets/")) return json({ error: { code: "not_found" } }, 404);
    if (method === "POST" && path.endsWith("/sessions/A/turns")) { initialTurn = turn(body as Parameters<typeof turn>[0]); return json(initialTurn, 202); }
    if (path.includes("/turns?")) return json(initialTurn ? [initialTurn] : []);
    if (path.includes("/turns")) return json([]);
    if (method === "POST" && path.endsWith("/sessions")) return json(session("A", (body as { request_key: string }).request_key), 201);
    if (path.endsWith("/sessions/A")) return json(session());
    return json([]);
  }));
});
afterEach(async () => { await act(async () => root.unmount()); await act(async () => { for (const release of releases.splice(0)) release(); await Promise.resolve(); }); container.remove(); vi.unstubAllGlobals(); });
async function until(check: () => void) { let error: unknown; for (let i = 0; i < 60; i++) { try { check(); return; } catch (value) { error = value; await act(async () => { await new Promise(r => setTimeout(r, 0)); }); } } throw error; }
function button(label: string) { const item = [...document.querySelectorAll("button")].find(b => b.getAttribute("aria-label") === label || b.textContent?.trim() === label); expect(item, label).toBeTruthy(); return item!; }
// 侧栏「新建对话」按钮：aria-label 与聊天工具栏同名按钮重复，需容器限定。
function createButton() { const item = document.querySelector<HTMLButtonElement>(".sidebar-buttons [aria-label='新建对话']"); expect(item, "新建对话").toBeTruthy(); return item!; }
function menuItem(label: string) { const item = [...document.querySelectorAll<HTMLButtonElement>("[role='menuitem']")].find(b => b.textContent?.trim() === label); expect(item, label).toBeTruthy(); return item!; }
// 顶栏「更多操作」菜单：刷新对话/关闭对话等由常驻按钮改为菜单项，须先弹出菜单。
async function openMorePopover() { await act(async () => (document.querySelector("header.chat-toolbar [aria-label='更多操作']") as HTMLButtonElement).click()); await until(() => expect(document.querySelector(".popover-menu[aria-label='更多操作']")).toBeTruthy()); }
// 连接入口在侧栏账号菜单：账号菜单 → 「切换账号」→ Dialog（登录先 GET /v2/me 验证再应用）。
async function openAccountMenu() { await act(async () => (document.querySelector('[aria-label="账号菜单"]') as HTMLButtonElement).click()); await until(() => expect(document.querySelector(".popover-menu[aria-label='账号菜单']")).toBeTruthy()); }

test.each(["右侧信息栏", "消息栏", "新任务卡片"])("%s 可在创建会话前选择项目并准备环境，三个入口共享真实状态", async entry => {
  const previousWidth = window.innerWidth;
  window.innerWidth = 1440;
  const project = { project_id: "draft-project", environment_id: "sandbox-env", principal_id: "local", workspace_id: "local", title: "草稿图床项目", generation: 0, status: "unprovisioned", created_at: 1, updated_at: 1 };
  const environment = { owner_id: "local", project_id: project.project_id, environment_id: "draft-env", generation: 1, state: "ready" };
  let prepared = false;
  override = (path, options) => {
    if (path === "/v2/me") return json({ principal_id: "local", generation: 1, legacy: true, target_keys: ["target-development"], workspaces: [{ workspace_id: "local", role: "admin", approve: true }] });
    if (path === "/v2/me/sandbox/projects?offset=0&limit=100") return json({ items: [project], total: 1, offset: 0, limit: 100 });
    if (path === "/v2/me/sandbox/projects/draft-project") return json(project);
    if (path === "/v2/me/development/projects/draft-project/environment") return prepared ? json(environment) : json({ error: { code: "not_found" } }, 404);
    if (path === "/v2/me/development/projects/draft-project/prepare" && options.method === "POST") { prepared = true; return json(environment); }
    return undefined;
  };
  try {
    await act(async () => root.render(<StrictMode><App /></StrictMode>));
    await until(() => expect((container.querySelector('.empty-setup-card[data-kind="project"]') as HTMLButtonElement)?.disabled).toBe(false));
    if (entry === "右侧信息栏") {
      await act(async () => button("开发信息栏").click());
      await until(() => expect(container.querySelector(".g-info")).toBeTruthy());
    }
    const selector = entry === "右侧信息栏" ? '.g-info [title="项目"]' : '.empty-setup-card[data-kind="project"]';
    await act(async () => (entry === "消息栏" ? button("选择项目") : container.querySelector<HTMLButtonElement>(selector)!).click());
    await until(() => expect(document.querySelector('input[name="dev-project"][value="draft-project"]')).toBeTruthy());
    await act(async () => (document.querySelector('input[name="dev-project"][value="draft-project"]') as HTMLInputElement).click());
    expect(button("使用项目").disabled).toBe(false);
    await act(async () => button("使用项目").click());
    await until(() => expect(container.querySelector(`.g-info [title="${project.title}"]`)?.textContent).toContain(project.title));
    expect(container.querySelector('.empty-setup-card[data-kind="project"]')?.textContent).toContain(project.title);
    expect(calls.filter(call => call.method !== "GET")).toEqual([]);
    expect(calls.some(call => call.path.includes("/sandbox/sessions/"))).toBe(false);
    await act(async () => container.querySelector<HTMLButtonElement>('.g-info [title="Linux 容器"]')!.click());
    await until(() => expect(button("准备环境").disabled).toBe(false));
    await act(async () => button("准备环境").click());
    await until(() => expect(document.querySelector('[role="dialog"]')?.textContent).toContain("已就绪"));
    expect(container.querySelector('.g-info [title="Linux 容器"]')?.textContent).toContain("已就绪");
    expect(calls.filter(call => call.method !== "GET").map(call => call.path)).toEqual(["/v2/me/development/projects/draft-project/prepare"]);
    expect(new URL(location.href).searchParams.has("session")).toBe(false);
    expect(localStorage.getItem("krim.development.writes/1")).toBe("[]");
  } finally { window.innerWidth = previousWidth; }
});

test("侧栏会话只展示标题，不再渲染或朗读创建时间", async () => {
  history.replaceState({}, "", "/ui/?view=chat&workspace=local&session=A");
  override = path => path === "/v2/workspaces/local/sessions?limit=50" ? json([session()]) : undefined;
  await act(async () => root.render(<App />));
  await until(() => expect(container.querySelector(".chat-session-row .session-select")).toBeTruthy());
  const row = container.querySelector(".chat-session-row")!;
  expect(row.querySelector(".chat-session-label")?.textContent).toBe("演示");
  expect(row.querySelector("small, time, [id^='session-created-']")).toBeNull();
  expect(row.querySelector(".session-select")?.getAttribute("aria-describedby")).toBeNull();
  expect(calls.filter(value => value.method !== "GET")).toHaveLength(0);
});

test("真实App StrictMode对话入口零自动POST，新建仅由显式操作", async () => {
  await act(async () => root.render(<StrictMode><App /></StrictMode>));
  expect(calls.filter(c => c.method === "POST")).toEqual([]);
  await act(async () => button("导航到对话").click());
  await until(() => expect(createButton()).toBeTruthy());
  expect(calls.filter(c => c.method === "POST")).toEqual([]);
  await act(async () => createButton().click());
  expect(document.querySelector(".session-create-dialog")).toBeNull();
  expect(calls.filter(c => c.method === "POST")).toEqual([]);
  await type("chat-prompt", "从首条任务创建会话");
  await act(async () => button("发送").click());
  await until(() => expect(calls.filter(c => c.method === "POST" && c.path.endsWith("/sessions"))).toHaveLength(1));
  await until(() => expect(calls.filter(c => c.method === "POST" && c.path.endsWith("/A/turns"))).toHaveLength(1));
  expect((calls.find(c => c.method === "POST" && c.path.endsWith("/sessions"))!.body as { title: string }).title).toBe("从首条任务创建会话");
  await until(() => expect(new URL(location.href).searchParams.get("session")).toBe("A"));
});

test("旧创建结果未知不锁新建入口，新草稿使用独立请求键且保留旧请求", async () => {
  const base = "/v2/workspaces/local/sessions";
  let attempts = 0;
  override = (path, options) => {
    if (path === base && options.method === "POST" && ++attempts === 1) return Promise.reject(new TypeError("response lost"));
    return undefined;
  };
  await act(async () => root.render(<App />));
  await until(() => expect(createButton().disabled).toBe(false));
  await act(async () => createButton().click());
  const firstDraft = new URL(location.href).searchParams.get("draft");
  await type("chat-prompt", "旧任务");
  await act(async () => button("发送").click());
  await until(() => expect(readIntents(localStorage)).toHaveLength(1));
  const original = readIntents(localStorage)[0]!;
  await act(async () => createButton().click());
  expect(new URL(location.href).searchParams.get("draft")).not.toBe(firstDraft);
  expect((document.getElementById("chat-prompt") as HTMLTextAreaElement).value).toBe("");
  await type("chat-prompt", "新任务");
  await act(async () => button("发送").click());
  await until(() => expect(calls.filter(call => call.path === base && call.method === "POST")).toHaveLength(2));
  const creations = calls.filter(call => call.path === base && call.method === "POST");
  expect((creations[0]!.body as { request_key: string }).request_key).not.toBe((creations[1]!.body as { request_key: string }).request_key);
  expect(readIntents(localStorage)).toContainEqual(original);
});

test("会话响应兼容null消息上限和旧整数，并拒绝无效值", () => {
  for (const max_messages of [null, 2, 256]) {
    const value = session();
    const raw = JSON.parse(JSON.stringify({ ...value, context_policy: { ...value.context_policy, max_messages } }));
    expect(parseSession(raw).context_policy.max_messages).toBe(max_messages);
  }
  for (const max_messages of [undefined, -1, 0, 1, 1.5, "256", true, Number.MAX_SAFE_INTEGER + 1]) {
    const value = session();
    const raw = JSON.parse(JSON.stringify({ ...value, context_policy: { ...value.context_policy, max_messages } }));
    expect(() => parseSession(raw)).toThrow();
  }
});

function seedLegacyUnknownRequest() {
  const requestScope = { principal_id: "local", generation: 1, workspace_id: "local", session_id: null };
  const { intent } = prepareIntent(localStorage, requestScope, "session", {
    title: "你可以管理自己的子代理使用什么模型吗", target_key: "target-http",
  });
  saveDraft(localStorage, requestScope, "原始草稿不要删除");
  override = path => path.includes("/sessions/by-key/") ? json({ error: { code: "not_found" } }, 404) : undefined;
  return { intent, requestScope };
}

test("旧请求查找404后可移出当前任务，刷新后不再锁定新草稿", async () => {
  const original = seedLegacyUnknownRequest();
  await act(async () => root.render(<App />));
  await until(() => expect(button("查找原请求")).toBeTruthy());
  await act(async () => button("查找原请求").click());
  await until(() => expect(container.textContent).toContain("未找到记录"));
  expect((document.getElementById("chat-prompt") as HTMLTextAreaElement).disabled).toBe(true);
  await act(async () => button("移出并开始新任务").click());
  await until(() => expect((document.getElementById("chat-prompt") as HTMLTextAreaElement).disabled).toBe(false));
  expect(container.textContent).not.toContain("未找到记录");
  expect(readIntents(localStorage)).toEqual([original.intent]);
  expect(readDraft(localStorage, original.requestScope)).toBe("原始草稿不要删除");
  const freshDraft = new URL(location.href).searchParams.get("draft");
  expect(freshDraft).toBeTruthy();
  await type("chat-prompt", "独立的新草稿");
  await act(async () => root.unmount()); root = createRoot(container);
  await act(async () => root.render(<App />));
  await until(() => expect((document.getElementById("chat-prompt") as HTMLTextAreaElement).disabled).toBe(false));
  expect((document.getElementById("chat-prompt") as HTMLTextAreaElement).value).toBe("独立的新草稿");
  expect(new URL(location.href).searchParams.get("draft")).toBe(freshDraft);
  expect(calls.filter(call => call.method !== "GET")).toEqual([]);
});

test("本机未知记录可明确移除，保留按钮不删除且不会取消服务端任务", async () => {
  const original = seedLegacyUnknownRequest();
  await act(async () => root.render(<App />));
  await until(() => expect(button("移除本机记录")).toBeTruthy());
  await act(async () => button("移除本机记录").click());
  await until(() => expect(document.querySelector('[role="dialog"][aria-label="移除本机未确认记录"]')).toBeTruthy());
  expect(document.body.textContent).toContain("不会取消服务端可能已经接收的任务");
  expect(readIntents(localStorage)).toEqual([original.intent]);
  await act(async () => button("保留记录").click());
  expect(readIntents(localStorage)).toEqual([original.intent]);
  await act(async () => button("移除本机记录").click());
  await act(async () => button("确认移除").click());
  await until(() => expect(readIntents(localStorage)).toEqual([]));
  await until(() => expect((document.getElementById("chat-prompt") as HTMLTextAreaElement).disabled).toBe(false));
  expect(container.textContent).not.toContain("提交结果未知");
  expect(readDraft(localStorage, original.requestScope)).toBe("原始草稿不要删除");
  expect(calls.filter(call => call.method !== "GET")).toEqual([]);
});

test("移除其他任务的未知记录不切换或覆盖正在编辑的新草稿", async () => {
  seedLegacyUnknownRequest();
  await act(async () => root.render(<App />));
  await until(() => expect(button("移出并开始新任务")).toBeTruthy());
  await act(async () => button("移出并开始新任务").click());
  await type("chat-prompt", "当前草稿必须保留");
  const route = location.href;
  const recovery = document.querySelector<HTMLDetailsElement>("details.chat-pending")!;
  await act(async () => { recovery.open = true; });
  await act(async () => button("移除本机记录").click());
  await act(async () => button("确认移除").click());
  await until(() => expect(readIntents(localStorage)).toEqual([]));
  expect(location.href).toBe(route);
  expect((document.getElementById("chat-prompt") as HTMLTextAreaElement).value).toBe("当前草稿必须保留");
  expect(calls.filter(call => call.method !== "GET")).toEqual([]);
});

test("真实App创建并重读默认null消息上限的会话", async () => {
  const base = "/v2/workspaces/local/sessions";
  let created: ReturnType<typeof session> | null = null;
  override = (path, options) => {
    if (path === base && options.method === "POST") {
      const body = JSON.parse(String(options.body)) as { request_key: string };
      created = session("A", body.request_key);
      return json({ ...created, context_policy: { ...created.context_policy, max_messages: null } }, 201);
    }
    if (path === base + "?limit=50") return json(created ? [{ ...created, context_policy: { ...created.context_policy, max_messages: null } }] : []);
    if (path === base + "/A" && created) return json({ ...created, context_policy: { ...created.context_policy, max_messages: null } });
    return undefined;
  };
  await act(async () => root.render(<StrictMode><App /></StrictMode>));
  await until(() => expect(createButton().disabled).toBe(false));
  await act(async () => createButton().click());
  await type("chat-prompt", "默认容量的首条任务");
  await act(async () => button("发送").click());
  await until(() => expect(new URL(location.href).searchParams.get("session")).toBe("A"));
  await until(() => expect((document.getElementById("chat-prompt") as HTMLTextAreaElement).disabled).toBe(false));
  await until(() => expect(calls.some(call => call.path === base + "/A")).toBe(true));
  await openMorePopover();
  await act(async () => menuItem("刷新对话").click());
  await until(() => expect(calls.filter(call => call.path === base + "/A").length).toBeGreaterThanOrEqual(2));
  await until(() => expect((document.getElementById("chat-prompt") as HTMLTextAreaElement).disabled).toBe(false));
  expect(calls.filter(call => call.method === "POST" && call.path === base)).toHaveLength(1);
  expect(container.textContent).not.toContain("对话响应无效");
  expect(readIntents(localStorage)).toEqual([]);
});

test("身份GET失败后刷新只读恢复且零POST", async () => {
  let reject = true;
  override = path => path === "/v2/me" && reject ? json({ error: { code: "execution_error" } }, 503) : undefined;
  await act(async () => root.render(<StrictMode><App /></StrictMode>));
  await until(() => expect(container.textContent).toContain("服务端内部执行异常"));
  reject = false;
  await act(async () => (document.querySelector('[aria-label="刷新对话"]') as HTMLButtonElement).click());
  await until(() => expect(createButton().disabled).toBe(false));
  expect(calls.filter(c => c.method === "POST")).toHaveLength(0);
});

test("保留挂载后身份重新验证被拒绝仍清空私有视图与草稿", async () => {
  server("none"); await mountExisting(); await type("chat-prompt", "未发送的私有草稿");
  const previous = override;
  override = (path, options) => path === "/v2/me" ? json({ error: { code: "unauthorized" } }, 401) : previous?.(path, options);
  await openMorePopover(); await act(async () => menuItem("刷新对话").click());
  await until(() => expect(container.textContent).toContain("密钥无效"));
  expect(container.querySelector(".chat-session-row")).toBeNull();
  expect((document.getElementById("chat-prompt") as HTMLTextAreaElement).disabled).toBe(true);
  expect((document.getElementById("chat-prompt") as HTMLTextAreaElement).value).toBe("");
  expect(calls.every(call => call.method === "GET")).toBe(true);
});

for (const rejectBinding of [false, true]) test(`新会话项目绑定${rejectBinding ? "失败时保留草稿且不发送" : "成功后按新版本发送首条消息"}`, async () => {
  const base = "/v2/workspaces/local/sessions", bindingPath = "/v2/me/sandbox/sessions/A/project";
  let created = false, bound = false, accepted: ReturnType<typeof turn> | null = null;
  let sidebar = { revision: 0, groups: [] as { id: string; title: string }[], sessions: [] as { session_id: string; group_id: string | null; parent_id: string | null; pinned: boolean }[] };
  const project = { project_id: "project-one", environment_id: "env-one", principal_id: "local", workspace_id: "local", title: "开发项目一", generation: 1, status: "ready", created_at: 1, updated_at: 1 };
  const environment = () => ({ owner_id: "local", project_id: "project-one", environment_id: "env-one", generation: 1, state: "ready" });
  const developmentSession = () => ({ ...session(), target_key: "target-development", revision: bound ? 1 : 0 });
  override = (path, options) => {
    const method = options.method ?? "GET";
    if (path === "/v2/me") return json({ principal_id: "local", generation: 1, legacy: true, target_keys: ["target-development"], workspaces: [{ workspace_id: "local", role: "admin", approve: true }] });
    if (path === "/v2/me/sandbox/projects?offset=0&limit=100") return json({ items: [project], total: 1, offset: 0, limit: 100 });
    if (path === "/v2/me/sandbox/projects/project-one") return json(project);
    if (path === "/v2/me/development/projects/project-one/environment") return json(environment());
    if (path === "/v2/me/development/projects/project-one/prepare" && method === "POST") return json(environment());
    if (path.endsWith("/session-sidebar")) {
      if (method === "PUT") { const body = JSON.parse(String(options.body)); sidebar = { revision: sidebar.revision + 1, groups: body.groups, sessions: body.sessions }; }
      return json(sidebar);
    }
    if (path === base && method === "POST") { created = true; return json({ ...developmentSession(), create_key: JSON.parse(String(options.body)).request_key }, 201); }
    if (path === base + "?limit=50") return json(created ? [developmentSession()] : []);
    if (path === base + "/A") return json(developmentSession());
    if (path === bindingPath) {
      if (method === "PUT") { if (rejectBinding) return json({ error: { code: "revision_conflict" } }, 409); bound = true; }
      return json({ session_id: "A", project_id: bound ? "project-one" : null, revision: bound ? 1 : 0, session_revision: bound ? 1 : 0, workspace_id: "local" });
    }
    if (path === base + "/A/turns" && method === "POST") { accepted = turn(JSON.parse(String(options.body))); return json(accepted, 202); }
    if (path === base + "/A/turns?offset=0&limit=50") return json(accepted ? [accepted] : []);
    return undefined;
  };
  await act(async () => root.render(<StrictMode><App/></StrictMode>));
  const sidebarEvents: CustomEvent[] = [];
  const onSidebarChanged = (event: Event) => sidebarEvents.push(event as CustomEvent);
  window.addEventListener("krim:sidebar-changed", onSidebarChanged);
  await until(() => expect(document.querySelector('.empty-setup-card[data-kind="project"]')).toBeTruthy());
  await act(async () => (document.querySelector('.empty-setup-card[data-kind="project"]') as HTMLButtonElement).click());
  await until(() => expect(document.querySelector('input[name="dev-project"][value="project-one"]')).toBeTruthy());
  await act(async () => (document.querySelector('input[name="dev-project"][value="project-one"]') as HTMLInputElement).click());
  await act(async () => [...document.querySelectorAll<HTMLButtonElement>('[aria-label="选择新会话项目"] button')].find(item => item.textContent?.trim() === "使用项目")!.click());
  await type("chat-prompt", "绑定后才发送的第一条任务");
  await act(async () => button("发送").click());
  await until(() => expect(calls.some(call => call.path === bindingPath && call.method === "PUT")).toBe(true));
  if (rejectBinding) {
    await until(() => expect(container.textContent).toContain("首条消息已保留"));
    expect(calls.filter(call => call.path === base + "/A/turns" && call.method === "POST")).toHaveLength(0);
    expect(calls.filter(call => call.path.endsWith("/prepare"))).toHaveLength(0);
    expect((document.getElementById("chat-prompt") as HTMLTextAreaElement).value).toBe("绑定后才发送的第一条任务");
  } else {
    await until(() => expect(accepted).not.toBeNull());
    const createCall = calls.find(call => call.method === "POST" && call.path === base)!;
    expect((createCall.body as { project_id?: string }).project_id).toBe("project-one");
    const sent = calls.filter(call => call.path === base + "/A/turns" && call.method === "POST");
    expect(sent).toHaveLength(1); expect((sent[0]!.body as { expected_revision: number }).expected_revision).toBe(1);
    // 项目即分组：创建后只通知侧栏重读，不再手工 PUT 排序。
    expect(sidebarEvents.some(event => event.detail?.workspace === "local")).toBe(true);
  }
  window.removeEventListener("krim:sidebar-changed", onSidebarChanged);
  expect(calls.filter(call => call.path.endsWith("/session-sidebar") && call.method === "PUT")).toHaveLength(0);
});

test("创建请求携带所选项目且后端已绑定时不再重绑，环境就绪后发送首条消息", async () => {
  const base = "/v2/workspaces/local/sessions", bindingPath = "/v2/me/sandbox/sessions/A/project";
  let created = false, accepted: ReturnType<typeof turn> | null = null;
  let sidebar = { revision: 0, groups: [] as { id: string; title: string }[], sessions: [] as { session_id: string; group_id: string | null; parent_id: string | null; pinned: boolean }[] };
  const project = { project_id: "project-one", environment_id: "env-one", principal_id: "local", workspace_id: "local", title: "开发项目一", generation: 1, status: "ready", created_at: 1, updated_at: 1 };
  const environment = () => ({ owner_id: "local", project_id: "project-one", environment_id: "env-one", generation: 1, state: "ready" });
  const developmentSession = () => ({ ...session(), target_key: "target-development", revision: 0 });
  override = (path, options) => {
    const method = options.method ?? "GET";
    if (path === "/v2/me") return json({ principal_id: "local", generation: 1, legacy: true, target_keys: ["target-development"], workspaces: [{ workspace_id: "local", role: "admin", approve: true }] });
    if (path === "/v2/me/sandbox/projects?offset=0&limit=100") return json({ items: [project], total: 1, offset: 0, limit: 100 });
    if (path === "/v2/me/sandbox/projects/project-one") return json(project);
    if (path === "/v2/me/development/projects/project-one/environment") return json(environment());
    if (path === "/v2/me/development/projects/project-one/prepare" && method === "POST") return json(environment());
    if (path.endsWith("/session-sidebar")) {
      if (method === "PUT") { const body = JSON.parse(String(options.body)); sidebar = { revision: sidebar.revision + 1, groups: body.groups, sessions: body.sessions }; }
      return json(sidebar);
    }
    if (path === base && method === "POST") { created = true; return json({ ...developmentSession(), create_key: JSON.parse(String(options.body)).request_key }, 201); }
    if (path === base + "?limit=50") return json(created ? [developmentSession()] : []);
    if (path === base + "/A") return json(developmentSession());
    if (path === bindingPath) return json({ session_id: "A", project_id: "project-one", revision: 1, session_revision: 0, workspace_id: "local" });
    if (path === base + "/A/turns" && method === "POST") { accepted = turn(JSON.parse(String(options.body))); return json(accepted, 202); }
    if (path === base + "/A/turns?offset=0&limit=50") return json(accepted ? [accepted] : []);
    return undefined;
  };
  await act(async () => root.render(<StrictMode><App/></StrictMode>));
  await until(() => expect(document.querySelector('.empty-setup-card[data-kind="project"]')).toBeTruthy());
  await act(async () => (document.querySelector('.empty-setup-card[data-kind="project"]') as HTMLButtonElement).click());
  await until(() => expect(document.querySelector('input[name="dev-project"][value="project-one"]')).toBeTruthy());
  await act(async () => (document.querySelector('input[name="dev-project"][value="project-one"]') as HTMLInputElement).click());
  await act(async () => [...document.querySelectorAll<HTMLButtonElement>('[aria-label="选择新会话项目"] button')].find(item => item.textContent?.trim() === "使用项目")!.click());
  await type("chat-prompt", "环境就绪后才发送的首条任务");
  await act(async () => button("发送").click());
  await until(() => expect(accepted).not.toBeNull());
  expect((calls.find(call => call.method === "POST" && call.path === base)!.body as { project_id?: string }).project_id).toBe("project-one");
  expect(calls.filter(call => call.path === bindingPath && call.method === "PUT")).toHaveLength(0);
  expect(calls.filter(call => call.method === "POST" && call.path.endsWith("/prepare"))).toHaveLength(1);
  expect(calls.filter(call => call.method === "POST" && call.path === base + "/A/turns")).toHaveLength(1);
  expect(calls.filter(call => call.path.endsWith("/session-sidebar") && call.method === "PUT")).toHaveLength(0);
});

test("从项目分组新建 target-http 会话携带项目并直接提交一次", async () => {
  override = (path, options) => {
    const method = options.method ?? "GET";
    if (path.endsWith("/session-sidebar")) {
      if (method === "PUT") return json({ error: { code: "sidebar_project_mismatch" } }, 409);
      return json({ revision: 0, groups: [{ id: "project-one", title: "项目一" }], sessions: [] });
    }
    return undefined;
  };
  await act(async () => root.render(<StrictMode><App /></StrictMode>));
  await until(() => expect(document.querySelector("[aria-label='在 项目一 新建会话']")).toBeTruthy());
  await act(async () => (document.querySelector("[aria-label='在 项目一 新建会话']") as HTMLButtonElement).click());
  await type("chat-prompt", "组内新建的普通会话");
  await act(async () => button("发送").click());
  await until(() => expect(calls.some(call => call.method === "POST" && call.path.endsWith("/sessions"))).toBe(true));
  expect((calls.find(call => call.method === "POST" && call.path.endsWith("/sessions"))!.body as { project_id?: string }).project_id).toBe("project-one");
  await until(() => expect(calls.some(call => call.method === "POST" && call.path.endsWith("/A/turns"))).toBe(true));
  // 非开发目标：只创建并提交一次，不触发绑定或环境准备。
  expect(calls.filter(call => call.method === "PUT" && call.path.includes("/project"))).toHaveLength(0);
  expect(calls.filter(call => call.method === "POST" && call.path.endsWith("/prepare"))).toHaveLength(0);
  expect(calls.filter(call => call.method === "POST" && call.path.endsWith("/A/turns"))).toHaveLength(1);
});

test("项目选择覆盖组内旧组，开发目标按所选项目准备并发送", async () => {
  const base = "/v2/workspaces/local/sessions", bindingPath = "/v2/me/sandbox/sessions/A/project";
  let created = false, bound = false, accepted: ReturnType<typeof turn> | null = null;
  const projectOne = { project_id: "project-one", environment_id: "env-one", principal_id: "local", workspace_id: "local", title: "项目一", generation: 1, status: "ready", created_at: 1, updated_at: 1 };
  const projectTwo = { project_id: "project-two", environment_id: "env-two", principal_id: "local", workspace_id: "local", title: "项目二", generation: 1, status: "ready", created_at: 2, updated_at: 2 };
  const environment = () => ({ owner_id: "local", project_id: "project-two", environment_id: "env-two", generation: 1, state: "ready" });
  const developmentSession = () => ({ ...session(), target_key: "target-development", revision: bound ? 1 : 0 });
  override = (path, options) => {
    const method = options.method ?? "GET";
    if (path === "/v2/me") return json({ principal_id: "local", generation: 1, legacy: true, target_keys: ["target-development"], workspaces: [{ workspace_id: "local", role: "admin", approve: true }] });
    if (path === "/v2/me/sandbox/projects?offset=0&limit=100") return json({ items: [projectOne, projectTwo], total: 2, offset: 0, limit: 100 });
    if (path === "/v2/me/sandbox/projects/project-two") return json(projectTwo);
    if (path === "/v2/me/development/projects/project-two/environment") return json(environment());
    if (path === "/v2/me/development/projects/project-two/prepare" && method === "POST") return json(environment());
    if (path.endsWith("/session-sidebar")) return json({ revision: 0, groups: [{ id: "project-one", title: "项目一" }], sessions: [] });
    if (path === base && method === "POST") { created = true; return json({ ...developmentSession(), create_key: JSON.parse(String(options.body)).request_key }, 201); }
    if (path === base + "?limit=50") return json(created ? [developmentSession()] : []);
    if (path === base + "/A") return json(developmentSession());
    if (path === bindingPath) {
      if (method === "PUT") bound = true;
      return json({ session_id: "A", project_id: bound ? "project-two" : null, revision: bound ? 1 : 0, session_revision: bound ? 1 : 0, workspace_id: "local" });
    }
    if (path === base + "/A/turns" && method === "POST") { accepted = turn(JSON.parse(String(options.body))); return json(accepted, 202); }
    if (path === base + "/A/turns?offset=0&limit=50") return json(accepted ? [accepted] : []);
    return undefined;
  };
  await act(async () => root.render(<StrictMode><App/></StrictMode>));
  await until(() => expect(document.querySelector("[aria-label='在 项目一 新建会话']")).toBeTruthy());
  await act(async () => (document.querySelector("[aria-label='在 项目一 新建会话']") as HTMLButtonElement).click());
  // 组内旧组被选择覆盖：打开选择器另选项目二。
  await act(async () => (document.querySelector('.empty-setup-card[data-kind="project"]') as HTMLButtonElement).click());
  await until(() => expect(document.querySelector('input[name="dev-project"][value="project-two"]')).toBeTruthy());
  await act(async () => (document.querySelector('input[name="dev-project"][value="project-two"]') as HTMLInputElement).click());
  await act(async () => [...document.querySelectorAll<HTMLButtonElement>('[aria-label="选择新会话项目"] button')].find(item => item.textContent?.trim() === "使用项目")!.click());
  await type("chat-prompt", "改选项目二的首条任务");
  await act(async () => button("发送").click());
  await until(() => expect(accepted).not.toBeNull());
  expect((calls.find(call => call.method === "POST" && call.path === base)!.body as { project_id?: string }).project_id).toBe("project-two");
  expect(calls.filter(call => call.path === bindingPath && call.method === "PUT")).toHaveLength(1);
  expect(calls.filter(call => call.method === "POST" && call.path.endsWith("/prepare"))).toHaveLength(1);
});

test("已绑定会话发送下一条消息时项目未就绪先准备环境，就绪后提交", async () => {
  const base = "/v2/workspaces/local/sessions", bindingPath = "/v2/me/sandbox/sessions/A/project";
  let accepted: ReturnType<typeof turn> | null = null;
  const project = { project_id: "project-one", environment_id: "env-one", principal_id: "local", workspace_id: "local", title: "开发项目一", generation: 1, status: "ready", created_at: 1, updated_at: 1 };
  const environment = (state: string) => ({ owner_id: "local", project_id: "project-one", environment_id: "env-one", generation: 1, state });
  const developmentSession = () => ({ ...session(), target_key: "target-development", revision: 0 });
  override = (path, options) => {
    const method = options.method ?? "GET";
    if (path === "/v2/me") return json({ principal_id: "local", generation: 1, legacy: true, target_keys: ["target-development"], workspaces: [{ workspace_id: "local", role: "admin", approve: true }] });
    if (path === base + "?limit=50") return json([developmentSession()]);
    if (path === base + "/A") return json(developmentSession());
    if (path === base + "/A/turns" && method === "POST") { accepted = turn(JSON.parse(String(options.body))); return json(accepted, 202); }
    if (path === base + "/A/turns?offset=0&limit=50") return json(accepted ? [accepted] : []);
    if (path.includes("/events?") || path.endsWith("/approvals")) return json([]);
    if (path.endsWith("/result")) return json({ run: { id: "run-A1" }, tools: [] });
    if (path === bindingPath) return json({ session_id: "A", project_id: "project-one", revision: 1, session_revision: 0, workspace_id: "local" });
    if (path === "/v2/me/sandbox/projects/project-one") return json(project);
    if (path === "/v2/me/development/projects/project-one/environment") return json(environment("failed"));
    if (path === "/v2/me/development/projects/project-one/prepare" && method === "POST") return json(environment("ready"));
    return undefined;
  };
  history.replaceState({}, "", "/ui/?view=chat&workspace=local&session=A");
  await act(async () => root.render(<StrictMode><App /></StrictMode>));
  await until(() => expect((document.getElementById("chat-prompt") as HTMLTextAreaElement).disabled).toBe(false));
  await type("chat-prompt", "环境未就绪的后续消息");
  await act(async () => button("发送").click());
  await until(() => expect(calls.filter(call => call.method === "POST" && call.path.endsWith("/prepare"))).toHaveLength(1));
  await until(() => expect(accepted).not.toBeNull());
  expect(accepted!.text).toBe("环境未就绪的后续消息");
  expect(calls.filter(call => call.path === bindingPath && call.method === "PUT")).toHaveLength(0);
  expect(calls.filter(call => call.method === "POST" && call.path === base + "/A/turns")).toHaveLength(1);
});

test("准备失败后再次发送按原键找回，不重复创建环境请求", async () => {
  const base = "/v2/workspaces/local/sessions", bindingPath = "/v2/me/sandbox/sessions/A/project";
  let accepted: ReturnType<typeof turn> | null = null, prepared = false, preparePosts = 0, prepareKeys: string[] = [];
  const project = { project_id: "project-one", environment_id: "env-one", principal_id: "local", workspace_id: "local", title: "开发项目一", generation: 1, status: "ready", created_at: 1, updated_at: 1 };
  const environment = (state: string) => ({ owner_id: "local", project_id: "project-one", environment_id: "env-one", generation: 1, state });
  const developmentSession = () => ({ ...session(), target_key: "target-development", revision: 0 });
  const notFound = () => json({ error: { code: "not_found" } }, 404);
  override = (path, options) => {
    const method = options.method ?? "GET";
    if (path === "/v2/me") return json({ principal_id: "local", generation: 1, legacy: true, target_keys: ["target-development"], workspaces: [{ workspace_id: "local", role: "admin", approve: true }] });
    if (path === base + "?limit=50") return json([developmentSession()]);
    if (path === base + "/A") return json(developmentSession());
    if (path === base + "/A/turns" && method === "POST") { accepted = turn(JSON.parse(String(options.body))); return json(accepted, 202); }
    if (path === base + "/A/turns?offset=0&limit=50") return json(accepted ? [accepted] : []);
    if (path.includes("/events?") || path.endsWith("/approvals")) return json([]);
    if (path.endsWith("/result")) return json({ run: { id: "run-A1" }, tools: [] });
    if (path === bindingPath) return json({ session_id: "A", project_id: "project-one", revision: 1, session_revision: 0, workspace_id: "local" });
    if (path === "/v2/me/sandbox/projects/project-one") return json(project);
    if (path === "/v2/me/development/projects/project-one/environment") return prepared ? json(environment("ready")) : notFound();
    if (path.startsWith("/v2/me/sandbox/operations?")) return notFound();
    if (path === "/v2/me/development/projects/project-one/prepare" && method === "POST") {
      preparePosts++; prepareKeys.push(JSON.parse(String(options.body)).request_key);
      if (preparePosts === 1) return json({ error: { code: "sandbox_backend_unavailable" } }, 503);
      prepared = true;
      return json(environment("ready"));
    }
    return undefined;
  };
  history.replaceState({}, "", "/ui/?view=chat&workspace=local&session=A");
  await act(async () => root.render(<StrictMode><App /></StrictMode>));
  await until(() => expect((document.getElementById("chat-prompt") as HTMLTextAreaElement).disabled).toBe(false));
  await type("chat-prompt", "首次准备失败的消息");
  await act(async () => button("发送").click());
  await until(() => expect(container.textContent).toContain("首条消息已保留"));
  expect(preparePosts).toBe(1);
  expect(calls.filter(call => call.method === "POST" && call.path === base + "/A/turns")).toHaveLength(0);
  await act(async () => button("发送").click());
  await until(() => expect(accepted).not.toBeNull());
  expect(accepted!.text).toBe("首次准备失败的消息");
  expect(preparePosts).toBe(2);
  expect(new Set(prepareKeys).size).toBe(1);
  expect(calls.filter(call => call.method === "POST" && call.path === base + "/A/turns")).toHaveLength(1);
});

test("准备回执读取失败时保留草稿解除占用且不盲发原键", async () => {
  const base = "/v2/workspaces/local/sessions", bindingPath = "/v2/me/sandbox/sessions/A/project";
  let accepted: ReturnType<typeof turn> | null = null, preparePosts = 0;
  const project = { project_id: "project-one", environment_id: "env-one", principal_id: "local", workspace_id: "local", title: "开发项目一", generation: 1, status: "ready", created_at: 1, updated_at: 1 };
  const developmentSession = () => ({ ...session(), target_key: "target-development", revision: 0 });
  const networkLost = () => Promise.reject(new TypeError("env read lost"));
  override = (path, options) => {
    const method = options.method ?? "GET";
    if (path === "/v2/me") return json({ principal_id: "local", generation: 1, legacy: true, target_keys: ["target-development"], workspaces: [{ workspace_id: "local", role: "admin", approve: true }] });
    if (path === base + "?limit=50") return json([developmentSession()]);
    if (path === base + "/A") return json(developmentSession());
    if (path === base + "/A/turns" && method === "POST") { accepted = turn(JSON.parse(String(options.body))); return json(accepted, 202); }
    if (path === base + "/A/turns?offset=0&limit=50") return json(accepted ? [accepted] : []);
    if (path.includes("/events?") || path.endsWith("/approvals")) return json([]);
    if (path.endsWith("/result")) return json({ run: { id: "run-A1" }, tools: [] });
    if (path === bindingPath) return json({ session_id: "A", project_id: "project-one", revision: 1, session_revision: 0, workspace_id: "local" });
    if (path === "/v2/me/sandbox/projects/project-one") return json(project);
    if (path === "/v2/me/development/projects/project-one/environment") return networkLost();
    if (path === "/v2/me/development/projects/project-one/prepare" && method === "POST") { preparePosts++; return networkLost(); }
    return undefined;
  };
  history.replaceState({}, "", "/ui/?view=chat&workspace=local&session=A");
  await act(async () => root.render(<StrictMode><App /></StrictMode>));
  await until(() => expect((document.getElementById("chat-prompt") as HTMLTextAreaElement).disabled).toBe(false));
  await type("chat-prompt", "读取失败也要保留的消息");
  await act(async () => button("发送").click());
  await until(() => expect(container.textContent).toContain("首条消息已保留"));
  expect(preparePosts).toBe(1);
  await act(async () => button("发送").click());
  await until(() => expect((document.getElementById("chat-prompt") as HTMLTextAreaElement).disabled).toBe(false));
  expect(preparePosts).toBe(1);
  expect(calls.filter(call => call.method === "POST" && call.path === base + "/A/turns")).toHaveLength(0);
  expect((document.getElementById("chat-prompt") as HTMLTextAreaElement).value).toBe("读取失败也要保留的消息");
});

async function type(id: string, value: string) {
  await act(async () => {
    const input = document.getElementById(id) as HTMLInputElement | HTMLTextAreaElement;
    expect(input, id).toBeTruthy();
    Object.getOwnPropertyDescriptor(input.tagName === "TEXTAREA" ? HTMLTextAreaElement.prototype : HTMLInputElement.prototype, "value")!.set!.call(input, value);
    input.dispatchEvent(new Event("input", { bubbles: true }));
  });
}
function deferred() { let release!: () => void; const promise = new Promise<void>(r => { release = r; }); releases.push(release); return { promise, release }; }
function turn(body: { text: string; request_key: string; expected_revision: number }, status: "queued" | "running" | "completed" = "completed") {
  return { id: "A1", session_id: "A", workspace_id: "local", owner_id: "local", ordinal: 1, request_key: body.request_key, text: body.text, accepted_revision: body.expected_revision, status, run_id: "run-A1", context_fingerprint: "1".repeat(64), transcript: [{ role: "user", content: body.text, call_id: null, tool_calls: [] }, { role: "assistant", content: "已完成", call_id: null, tool_calls: [] }], code: null, created_at: 1, started_at: 1, finished_at: 2 };
}
function historyTurn(id: string, ordinal: number, status: "queued" | "running" | "completed" = "completed") {
  return { ...turn({ text: id, request_key: "key-" + id, expected_revision: 0 }, status), id, ordinal, run_id: "run-" + id };
}
function server(barrier: "post" | "get" | "none", hold = deferred()) {
  const base = "/v2/workspaces/local/sessions"; let accepted: ReturnType<typeof turn> | null = null, findCount = 0, rejectFirst: { status: number; code: string } | null = null;
  override = (path, options) => {
    if (path === "/v2/me" && (options.headers as Record<string, string> | undefined)?.Authorization === "Bearer corrected-synthetic") return json({ principal_id: "local", generation: 2, legacy: true, workspaces: [{ workspace_id: "local", role: "admin", approve: true }] });
    if (path === base + "?limit=50") return json([ { ...session("A"), title: "会话 A", revision: accepted ? 1 : 0 }, { ...session("B"), title: "会话 B" } ]);
    if (path === base + "/A/turns" && options.method === "POST") {
      if (rejectFirst) { const value = rejectFirst; rejectFirst = null; return json({ error: { code: value.code } }, value.status); }
      accepted = turn(JSON.parse(String(options.body)) as Parameters<typeof turn>[0]);
      if (barrier === "post") return hold.promise.then(() => json(accepted, 202));
      if (barrier === "get") return Promise.reject(new TypeError("accepted response lost"));
      return json(accepted, 202);
    }
    if (path.startsWith(base + "/A/turns/by-key/")) { findCount++; if (barrier === "get" && findCount === 1) return hold.promise.then(() => json(accepted)); return json(accepted); }
    if (path.startsWith(base + "/A/turns?")) return json(accepted ? [accepted] : []);
    if (path.startsWith(base + "/B/turns?")) return json([]);
    if (path === base + "/A") return json({ ...session("A"), title: "会话 A", revision: accepted ? 1 : 0 });
    if (path === base + "/B") return json({ ...session("B"), title: "会话 B" });
    return undefined;
  };
  return { hold, get accepted() { return accepted; }, get findCount() { return findCount; }, reject(value: { status: number; code: string }) { rejectFirst = value; } };
}
async function mountExisting() {
  history.replaceState({}, "", "/ui/?view=chat&workspace=local&session=A");
  await act(async () => root.render(<StrictMode><App /></StrictMode>));
  await until(() => expect((document.getElementById("chat-prompt") as HTMLTextAreaElement).disabled).toBe(false));
}
test("超过32KiB的普通聊天草稿完整提交，输入框保留单行配置", async () => {
  const fixture = server("none");
  await mountExisting();
  const large = "长正文".repeat(12000);
  expect(large.length).toBeGreaterThan(32768);
  expect(new TextEncoder().encode(large).length).toBeGreaterThan(32768);
  const prompt = document.getElementById("chat-prompt") as HTMLTextAreaElement;
  expect(prompt.hasAttribute("maxlength")).toBe(false);
  expect(prompt.rows).toBe(1);
  await type("chat-prompt", large);
  expect(prompt.value).toBe(large);
  await act(async () => button("发送").click());
  await until(() => expect(fixture.accepted?.text).toBe(large));
  await until(() => expect((document.getElementById("chat-prompt") as HTMLTextAreaElement).value).toBe(""));
  const posts = calls.filter(call => call.method === "POST" && call.path.endsWith("/A/turns"));
  expect(posts).toHaveLength(1);
  expect((posts[0]!.body as { text: string }).text).toBe(large);
  expect(container.textContent).not.toContain("输入超出容量");
});

test("超长消息由模型实际容量拒绝时显示模型错误且不重新提交", async () => {
  const fixture = server("none");
  const fallback = override!;
  override = (path, options) => {
    if (path === "/v2/workspaces/local/sessions/A/turns?offset=0&limit=50" && fixture.accepted) {
      return json([{ ...fixture.accepted, status: "failed", code: "provider_request_limit", transcript: null }]);
    }
    return fallback(path, options);
  };
  await mountExisting();
  const large = "内容".repeat(20000);
  await type("chat-prompt", large);
  await act(async () => button("发送").click());
  await until(() => expect(container.querySelector(".chat-turn-notice")?.textContent).toContain("模型请求过长"));
  expect(container.querySelector(".chat-turn-notice")?.textContent).toContain("provider_request_limit");
  expect(fixture.accepted?.text).toBe(large);
  expect(calls.filter(call => call.method === "POST" && call.path.endsWith("/A/turns"))).toHaveLength(1);
  expect(readIntents(localStorage)).toEqual([]);
});

test("长历史轮询只重读活动页，并合并终态后的新Turn", async () => {
  const base = "/v2/workspaces/local/sessions", prefix = Array.from({ length: 50 }, (_, index) => historyTurn("old-" + index, index + 1));
  const active = historyTurn("active-50", 51, "running"), added = historyTurn("new-51", 52, "queued");
  const offsets: number[] = []; let activePageReads = 0;
  vi.useFakeTimers({ toFake: ["setTimeout", "clearTimeout"] });
  override = path => {
    if (path === base + "?limit=50") return json([{ ...session("A"), title: "长历史" }]);
    if (path === base + "/A") return json({ ...session("A"), title: "长历史" });
    if (path.startsWith(base + "/A/turns?offset=")) {
      const offset = Number(new URL("http://local" + path).searchParams.get("offset")); offsets.push(offset);
      if (offset === 0) return json(prefix);
      if (offset === 50) {
        activePageReads++;
        if (activePageReads === 1) return json([active]);
        if (activePageReads === 2) return json([{ ...active, status: "completed" }, added]);
        return json([{ ...active, status: "completed" }, { ...added, status: "completed" }]);
      }
    }
    if (path.includes("/events?") || path.endsWith("/approvals")) return json([]);
    if (path.endsWith("/result")) return json({ run: { id: "run-active-50" }, tools: [] });
    return undefined;
  };
  history.replaceState({}, "", "/ui/?view=chat&workspace=local&session=A");
  try {
    await act(async () => root.render(<App />));
    expect(activePageReads).toBe(1);
    await act(async () => { await vi.advanceTimersByTimeAsync(300); });
    expect(activePageReads).toBe(2);
    expect(document.querySelector('[data-turn-id="new-51"]')).toBeTruthy();
    await act(async () => { await vi.advanceTimersByTimeAsync(300); });
    expect(document.querySelector('[data-turn-id="new-51"]')?.textContent).toContain("已完成");
    expect(offsets).toEqual([0, 50, 50, 50]);
  } finally { vi.useRealTimers(); }
});

test("会话切换时丢弃迟到的历史页响应", async () => {
  server("none"); const fallback = override!, base = "/v2/workspaces/local/sessions";
  const prefix = Array.from({ length: 50 }, (_, index) => historyTurn("old-" + index, index + 1));
  let release!: (response: Response) => void, started = 0;
  const delayed = new Promise<Response>(resolve => { release = resolve; });
  override = (path, options) => {
    if (path === base + "?limit=50") return json([{ ...session("A"), title: "会话 A" }, { ...session("B"), title: "会话 B" }]);
    if (path === base + "/A") return json({ ...session("A"), title: "会话 A" });
    if (path === base + "/B") return json({ ...session("B"), title: "会话 B" });
    if (path === base + "/A/turns?offset=0&limit=50") return json(prefix);
    if (path === base + "/A/turns?offset=50&limit=50") { started++; return delayed; }
    if (path.startsWith(base + "/B/turns?")) return json([]);
    return fallback(path, options);
  };
  history.replaceState({}, "", "/ui/?view=chat&workspace=local&session=A");
  await act(async () => root.render(<App />));
  await until(() => expect(started).toBe(1));
  await until(() => expect(button("会话 B")).toBeTruthy());
  await act(async () => button("会话 B").click());
  await until(() => expect(new URL(location.href).searchParams.get("session")).toBe("B"));
  await until(() => expect((document.getElementById("chat-prompt") as HTMLTextAreaElement).disabled).toBe(false));
  await act(async () => { release(json([historyTurn("late-A", 51, "running")])); await new Promise(resolve => setTimeout(resolve, 0)); });
  expect(new URL(location.href).searchParams.get("session")).toBe("B");
  expect(document.querySelector('[data-turn-id="late-A"]')).toBeNull();
  expect(document.querySelector('[data-turn-id="old-0"]')).toBeNull();
});
function controlServer(action: "close" | "cancel", first: "conflict" | "unknown" = "conflict") {
  server("none");
  const fallback = override!, base = "/v2/workspaces/local/sessions";
  const target = action === "close" ? base + "/A/close" : base + "/A/turns/A1/cancel";
  const posts: { request_key: string; expected_revision: number }[] = [];
  const activeTurn = turn({ text: "正在执行", request_key: "running-turn", expected_revision: 0 }, "running");
  let revision = 0, firstPost = true, closed = false, freshRevisionReads = 0;
  override = (path, options) => {
    const method = options.method ?? "GET";
    if (path === base + "/A" && method === "GET") {
      if (revision === 1) freshRevisionReads++;
      return json({ ...session("A"), revision, status: closed ? "closed" : "open" });
    }
    if (action === "cancel" && path.startsWith(base + "/A/turns?")) return json([activeTurn]);
    if (action === "cancel" && (path.includes("/events?") || path.endsWith("/approvals"))) return json([]);
    if (path === target && method === "POST") {
      const body = JSON.parse(String(options.body)) as { request_key: string; expected_revision: number };
      posts.push(body);
      if (firstPost) {
        firstPost = false;
        if (first === "conflict") { revision = 1; return json({ error: { code: "revision_conflict" } }, 409); }
        return Promise.reject(new TypeError("accepted response lost"));
      }
      if (action === "close") closed = true;
      return json({ session_id: "A", request_key: body.request_key, status: "completed" });
    }
    if (path.startsWith(base + "/A/controls/by-key/")) return json({ error: { code: "not_found" } }, 404);
    return fallback(path, options);
  };
  return { posts, get freshRevisionReads() { return freshRevisionReads; }, target };
}
function controlLedger() { return JSON.parse(localStorage.getItem(CONTROLS) ?? "{}") as Record<string, { body: { request_key: string } }> }

for (const action of ["close", "cancel"] as const) {
  test(`首次${action}遇明确revision_conflict后刷新并显式新操作`, async () => {
    const fixture = controlServer(action); await mountExisting();
    const label = action === "close" ? "关闭对话" : "停止";
    // 「关闭对话」改为顶栏更多操作菜单项（会话已载入时渲染）；「停止」仍是发送区常驻按钮。
    async function trigger() {
      if (action === "close") { await openMorePopover(); await act(async () => menuItem(label).click()); }
      else { await until(() => expect(button(label)).toBeTruthy()); await act(async () => button(label).click()); }
    }
    await trigger();
    await until(() => expect(container.textContent).toContain("请刷新检查状态后重新操作"));
    expect(fixture.posts).toHaveLength(1); expect(controlLedger()).toEqual({});
    expect([...document.querySelectorAll("button")].some(item => item.textContent?.trim() === "查找操作结果")).toBe(false);

    await openMorePopover();
    await act(async () => menuItem("刷新对话").click());
    await until(() => expect(fixture.freshRevisionReads).toBeGreaterThan(0));
    expect(fixture.posts).toHaveLength(1);
    await trigger();
    await until(() => expect(fixture.posts).toHaveLength(2));
    expect(fixture.posts.map(item => item.expected_revision)).toEqual([0, 1]);
    expect(fixture.posts[1]!.request_key).not.toBe(fixture.posts[0]!.request_key);
    await until(() => expect(controlLedger()).toEqual({}));
    expect(calls.filter(item => item.method === "POST" && item.path === fixture.target)).toHaveLength(2);
  });
}

test("未知控制POST只GET查询原key，404仍保留待确认账本", async () => {
  const fixture = controlServer("close", "unknown"); await mountExisting();
  await openMorePopover();
  await act(async () => menuItem("关闭对话").click());
  await until(() => expect(button("查找操作结果")).toBeTruthy());
  const original = controlLedger(), key = Object.values(original)[0]!.body.request_key;
  await act(async () => button("查找操作结果").click());
  await until(() => expect(calls.filter(item => item.path.includes("/controls/by-key/")).length).toBe(1));
  await until(() => expect(container.textContent).toContain("未找到记录"));
  expect(calls.find(item => item.path.includes("/controls/by-key/"))!.path).toContain("/controls/by-key/" + encodeURIComponent(key));
  expect(fixture.posts).toHaveLength(1); expect(controlLedger()).toEqual(original);
});

for (const barrier of ["post", "get"] as const) for (const steering of ["tab", "other", "key", "refresh", "remount"] as const) {
  test(`${barrier}成功回程遇${steering}保留完整intent，显式GET找回且仅一POST`, async () => {
    const fixture = server(barrier); await mountExisting(); await type("chat-prompt", "原始消息不许替换");
    await act(async () => button("发送").click());
    await until(() => expect(fixture.accepted).not.toBeNull());
    const original = JSON.parse(JSON.stringify(readIntents(localStorage)[0])) as unknown;
    if (barrier === "get") { await act(async () => button("查找原请求").click()); await until(() => expect(fixture.findCount).toBe(1)); }
    if (steering === "tab") { await act(async () => [...container.querySelectorAll<HTMLButtonElement>(".sidebar-code-action")].find(button => button.textContent === "更多")!.click()); await act(async () => button("导航到运行记录").click()); }
    if (steering === "other") await act(async () => button("会话 B").click());
    if (steering === "key") { await openAccountMenu(); await act(async () => menuItem("切换账号").click()); await type("api-key", "corrected-synthetic"); await act(async () => document.getElementById("connect-save")!.click()); }
    if (steering === "refresh") { await openMorePopover(); await act(async () => menuItem("刷新对话").click()); }
    if (steering === "remount") { await act(async () => root.unmount()); root = createRoot(container); await act(async () => root.render(<StrictMode><App /></StrictMode>)); }
    await act(async () => { fixture.hold.release(); await new Promise(r => setTimeout(r, 5)); });
    expect(readIntents(localStorage)).toEqual([original]);
    expect(localStorage.getItem(KNOWN)).toBeNull();
    if (steering === "other") expect(new URL(location.href).searchParams.get("session")).toBe("B");
    expect(calls.filter(c => c.method === "POST")).toHaveLength(1);
    if (steering === "tab") await act(async () => button("导航到对话").click());
    await until(() => expect(button("查找原请求")).toBeTruthy());
    await act(async () => button("查找原请求").click());
    await until(() => expect(readIntents(localStorage)).toEqual([]));
    expect(new URL(location.href).searchParams.get("session")).toBe("A");
    expect(new URL(location.href).searchParams.get("turn")).toBe("A1");
    expect(calls.filter(c => c.method === "POST")).toHaveLength(1);
    expect(JSON.stringify(JSON.parse(localStorage.getItem(KNOWN)!))).toContain("A1");
  });
}

for (const rejection of [{ status: 401, code: "unauthorized" }, { status: 429, code: "capacity" }, { status: 422, code: "input_limit" }]) {
  test(`首次${rejection.status}拒绝保留草稿，纠正后显式提交恰一效果`, async () => {
    const fixture = server("none"); fixture.reject(rejection); await mountExisting(); await type("chat-prompt", "保留草稿");
    await act(async () => button("发送").click());
    await until(() => expect(readIntents(localStorage)).toEqual([]));
    expect(fixture.accepted).toBeNull(); expect((document.getElementById("chat-prompt") as HTMLTextAreaElement).value).toBe("保留草稿");
    await act(async () => button("发送").click());
    await until(() => expect(new URL(location.href).searchParams.get("turn")).toBe("A1"));
    expect(calls.filter(c => c.method === "POST")).toHaveLength(2); expect(fixture.accepted!.text).toBe("保留草稿");
  });
}

test("双击固定原键，GET404不解除未知intent", async () => {
  const fixture = server("get"); await mountExisting(); await type("chat-prompt", "一次效果");
  const send = button("发送"); await act(async () => { send.click(); send.click(); });
  await until(() => expect(readIntents(localStorage)).toHaveLength(1));
  const stored = localStorage.getItem(INTENTS)!;
  const prior = override; let reject = true;
  override = (path, options) => path.includes("/turns/by-key/") && reject ? json({ error: { code: "not_found" } }, 404) : prior?.(path, options);
  await act(async () => button("查找原请求").click());
  await until(() => expect(container.textContent).toContain("未找到记录"));
  expect(localStorage.getItem(INTENTS)).toBe(stored); expect(calls.filter(c => c.method === "POST")).toHaveLength(1);
  reject = false; fixture.hold.release();
  await act(async () => button("查找原请求").click()); await until(() => expect(readIntents(localStorage)).toEqual([]));
});

test("冷启动 Trace 返回所选会话，不被本地上次选择覆盖", async () => {
  server("none"); const previous = override!;
  const observation = navigationObservation("B", "B1", "run-B1", "会话 B");
  override = (path, options) => path.startsWith("/v2/workspaces/local/observations?") ? json(navigationObservationPage("local", [observation.item])) : path === "/v2/workspaces/local/sessions/B/turns/B1/observations" ? json(observation.detail) : previous(path, options);
  localStorage.setItem(CURRENT, JSON.stringify({ principal_id: "local", generation: 1, workspace_id: "local", session_id: "A", turn_id: null }));
  history.replaceState({}, "", "/ui/?view=trace&workspace=local&obs=runs&obs_session=B&obs_turn=B1");
  await act(async () => root.render(<StrictMode><App/></StrictMode>));
  await until(() => expect(document.querySelector(".obs-return-bar button")).toBeTruthy());
  await act(async () => document.querySelector<HTMLButtonElement>(".obs-return-bar button")!.click());
  await until(() => expect(document.querySelector(".chat-toolbar h1")?.textContent).toBe("会话 B"));
  expect(new URL(location.href).searchParams.get("session")).toBe("B");
  expect(new URL(location.href).searchParams.get("turn")).toBe("B1");
  expect(calls.some(call => call.path === "/v2/workspaces/local/sessions/B")).toBe(true);
  expect(calls.every(call => call.method === "GET")).toBe(true);
});

test("消息更多操作提供可导航Trace路由且保持只读", async () => {
  server("none");
  const fallback = override!, base = "/v2/workspaces/local/sessions";
  override = (path, options) => {
    if (path === base + "/A/turns?offset=0&limit=50") return json([historyTurn("A1", 1)]);
    const observation = navigationObservation("A", "A1", "run-A1", "会话 A");
    if (path.startsWith("/v2/workspaces/local/observations?")) return json(navigationObservationPage("local", [observation.item]));
    if (path === base + "/A/turns/A1/observations") return json(observation.detail);
    return fallback(path, options);
  };
  await mountExisting();
  await type("chat-prompt", "保留这条未发送草稿");
  // 消息级「更多操作」与顶栏同名按钮重名，限定到回答区操作条；展开后「查看 Trace」入口不变。
  const messageMore = () => document.querySelector<HTMLButtonElement>('.chat-answer-actions [aria-label="更多操作"]');
  await until(() => expect(messageMore()).toBeTruthy());
  await act(async () => messageMore()!.click());
  await until(() => expect(button("查看 Trace")).toBeTruthy());
  await act(async () => button("查看 Trace").click());
  await until(() => expect(container.querySelector('section[aria-label="Trace 页面"]')?.hasAttribute("hidden")).toBe(false));
  const url = new URL(location.href);
  expect(url.searchParams.get("view")).toBe("trace");
  expect(url.searchParams.get("workspace")).toBe("local");
  expect(url.searchParams.get("obs_session")).toBe("A");
  expect(url.searchParams.get("obs_turn")).toBe("A1");
  expect(url.searchParams.has("session")).toBe(false);
  expect(url.searchParams.has("turn")).toBe(false);
  expect(calls.every(item => item.method === "GET")).toBe(true);
  await until(() => expect(button("返回对话")).toBeTruthy());
  await act(async () => button("返回对话").click());
  await until(() => expect(new URL(location.href).searchParams.get("view")).toBe("chat"));
  expect(new URL(location.href).searchParams.get("session")).toBe("A");
  expect(new URL(location.href).searchParams.get("turn")).toBe("A1");
  expect((document.getElementById("chat-prompt") as HTMLTextAreaElement).value).toBe("保留这条未发送草稿");
  expect(calls.every(item => item.method === "GET")).toBe(true);
});
