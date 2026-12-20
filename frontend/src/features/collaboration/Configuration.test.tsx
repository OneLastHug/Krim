import { act } from "react";
import { createRoot, type Root } from "react-dom/client";
import { afterEach, beforeEach, expect, test, vi } from "vitest";
import Configuration from "./Configuration";

let root: Root, host: HTMLDivElement;
let room: { id: string; kind: string; title: string; revision: number; project_id: string | null };
let failure: "unknown" | "busy" | null;
let environmentReady: boolean;
let projectsUnavailable: boolean;
const writes: { path: string; body: Record<string, unknown> }[] = [];
const changed = vi.fn();
const reply = (body: unknown, status = 200) => new Response(JSON.stringify(body), {
  status, headers: { "Content-Type": "application/json" },
});
const project = { project_id: "project", environment_id: "environment", principal_id: "owner", workspace_id: "workspace", title: "图床项目", generation: 0, status: "unprovisioned", created_at: 1, updated_at: 1 };

beforeEach(() => {
  Object.assign(globalThis, { IS_REACT_ACT_ENVIRONMENT: true });
  room = { id: "room", kind: "group", title: "Team", revision: 1, project_id: null };
  failure = null; environmentReady = false; projectsUnavailable = false; writes.length = 0; changed.mockReset();
  host = document.createElement("div"); document.body.append(host); root = createRoot(host);
  vi.stubGlobal("fetch", vi.fn(async (input: string | URL | Request, options: RequestInit = {}) => {
    const path = String(input);
    if (options.method === "PUT" && path.endsWith("/room/project")) {
      const body = JSON.parse(String(options.body)); writes.push({ path, body });
      if (failure === "unknown") throw new TypeError("response lost");
      if (failure === "busy") return reply({ error: { code: "workspace_busy" } }, 409);
      room = { ...room, project_id: String(body.project_id), revision: 2 }; return reply(room);
    }
    if (options.method === "POST") { writes.push({ path, body: JSON.parse(String(options.body)) }); environmentReady = true; return reply({ state: "ready" }); }
    if (path.endsWith("/conversations/room")) return reply(room);
    if (path.startsWith("/v2/me/sandbox/projects?")) {
      if (projectsUnavailable) return reply({ error: { code: "sandbox_management_unavailable" } }, 409);
      return reply({ items: [project], total: 1, offset: 0, limit: 100 });
    }
    if (path.endsWith("/execution-environment")) return reply({ project_id: "project", mode: "sandbox", revision: 0, resolved: environmentReady ? { kind: "sandbox", mode: "sandbox", selection_source: "project", reason: "脚本沙箱" } : null, unavailable_reason: environmentReady ? null : "environment_project_not_ready" });
    return reply({ error: { code: "not_found" } }, 404);
  }));
});
afterEach(async () => { await act(async () => root.unmount()); host.remove(); vi.unstubAllGlobals(); });
async function flush() { await act(async () => { await new Promise(resolve => setTimeout(resolve, 0)); }); }
async function mount() {
  await act(async () => root.render(<Configuration apiKey="" workspace="workspace" roomId="room" canWrite mode="project" onClose={() => {}} onChanged={changed}/>));
  await flush();
}
function button(label: string) { return [...document.querySelectorAll("button")].find(item => item.textContent?.trim() === label)!; }
async function chooseProject() {
  const select = document.querySelector<HTMLSelectElement>("#collaboration-project-binding")!;
  await act(async () => { select.value = "project"; select.dispatchEvent(new Event("change", { bubbles: true })); });
}

test("已有未绑定群聊可绑定真实项目，成功后提供准备入口", async () => {
  await mount(); await chooseProject();
  await act(async () => button("绑定项目").click()); await flush();
  expect(writes[0]!.body).toMatchObject({ project_id: "project", expected_revision: 1 });
  expect(changed).toHaveBeenCalledWith("room");
  expect(document.body.textContent).toContain("图床项目");
  expect(button("准备项目环境")).toBeTruthy();
});

test("项目变更响应未知时重试沿用原请求键，繁忙原因可见", async () => {
  failure = "unknown"; await mount(); await chooseProject();
  await act(async () => button("绑定项目").click()); await flush();
  failure = "busy";
  await act(async () => button("绑定项目").click()); await flush();
  expect(writes).toHaveLength(2);
  expect(writes[1]!.body).toEqual(writes[0]!.body);
  expect(document.body.textContent).toContain("请结束任务后再切换项目");
  expect(changed).not.toHaveBeenCalled();
});

test("环境准备使用原有项目接口，不创建 Code 会话", async () => {
  room.project_id = "project"; await mount();
  await act(async () => button("准备项目环境").click()); await flush();
  expect(writes).toHaveLength(1);
  expect(writes[0]!.path).toBe("/v2/me/sandbox/projects/project/provision");
  expect(writes.some(write => write.path.endsWith("/sessions"))).toBe(false);
  expect(changed).toHaveBeenCalledWith();
  expect(document.body.textContent).toContain("项目执行环境已就绪");
  expect(document.body.textContent).toContain("当前群聊已绑定此项目");
});

test("项目管理服务未启用时仍能打开配置并说明可用范围", async () => {
  projectsUnavailable = true;
  await mount();
  expect(document.body.textContent).toContain("项目管理服务未启用");
  expect(document.body.textContent).toContain("当前群聊仍可讨论");
  expect(document.querySelector("#collaboration-project-binding")).toBeNull();
});
