import { act } from "react";
import { createRoot, type Root } from "react-dom/client";
import { afterEach, beforeEach, expect, test, vi } from "vitest";
import { DependencySettingsPanel } from "../src/components/DependencySettingsPanel";

let root: Root, host: HTMLDivElement;
let settings: Record<string, unknown>, failWrite: boolean;
const writes: { path: string; body: Record<string, unknown> }[] = [];
const reply = (value: unknown, status = 200) => new Response(JSON.stringify(value), { status, headers: { "Content-Type": "application/json" } });
beforeEach(() => {
  Object.assign(globalThis, { IS_REACT_ACT_ENVIRONMENT: true });
  localStorage.clear(); writes.length = 0; failWrite = false;
      settings = {
        project_id: "project", revision: 0, mode: "unconfigured", status: "unconfigured",
        hosts: [], standard_hosts: ["registry.npmjs.org", "pypi.org", "files.pythonhosted.org"],
        expires_at: null, actor_id: "owner", actor_generation: 1, can_manage: true,
        can_write: true,
      };
  host = document.createElement("div"); document.body.append(host); root = createRoot(host);
  vi.stubGlobal("fetch", vi.fn(async (input: string | URL | Request, options: RequestInit = {}) => {
    const path = String(input);
    if (options.method === "PUT") {
      const body = JSON.parse(String(options.body)); writes.push({ path, body });
      if (failWrite) throw new TypeError("response lost");
      settings = { ...settings, mode: body.mode, revision: 1, status: body.mode === "offline" ? "offline" : "ready" };
      return reply(settings);
    }
    if (options.method === "POST") {
      const body = JSON.parse(String(options.body)); writes.push({ path, body });
      return reply({ workspace_id: "workspace", session_id: "session", turn_id: "turn", state: "queued" });
    }
    if (path.endsWith("/dependency-settings")) return reply(settings);
    if (path.endsWith("/dependency-preparations")) return reply([]);
    if (path.endsWith("/approvals")) return reply([]);
    if (path.includes("/turns/turn")) return reply({ status: "running", code: null });
    return reply({ error: { code: "not_found" } }, 404);
  }));
});
afterEach(async () => { await act(async () => root.unmount()); host.remove(); vi.unstubAllGlobals(); });
async function flush() { await act(async () => { await new Promise(resolve => setTimeout(resolve, 0)); }); }
async function mount(project = "project", canWrite = true) {
  await act(async () => root.render(<DependencySettingsPanel projectId={project} apiKey="key" canWrite={canWrite} runtimeReady />));
  await flush();
}
function button(text: string) { return [...host.querySelectorAll("button")].find(item => item.textContent?.trim() === text)!; }

test("existing projects display unconfigured without silently enabling downloads", async () => {
  await mount();
  expect(host.textContent).toContain("尚未配置");
  expect(host.textContent).toContain("registry.npmjs.org");
  expect(writes).toHaveLength(0);
  expect(host.querySelector(".krim-select-trigger")).toBeTruthy();
});
test("standard download selection records explicit configuration and version", async () => {
  await mount(); await act(async () => button("保存下载配置").click()); await flush();
  expect(writes).toHaveLength(1);
  expect(writes[0]!.body).toMatchObject({ expected_revision: 0, mode: "standard", hosts: [], duration_days: 7 });
  expect(host.textContent).toContain("下载配置已保存");
});
test("unknown settings save keeps and reuses the original request key", async () => {
  failWrite = true; await mount();
  await act(async () => button("保存下载配置").click()); await flush();
  expect(host.textContent).toContain("核实原请求");
  expect(button("保存下载配置").disabled).toBe(true);
  const original = writes[0]!.body;
  failWrite = false;
  await act(async () => button("核实原请求").click()); await flush();
  expect(writes[1]!.body).toEqual(original);
  expect(localStorage.getItem("krim:dependencies:owner:1:project")).toBeNull();
});
test("preparation uses its project endpoint and retains recovery identity", async () => {
  await mount(); await act(async () => button("准备依赖").click()); await flush();
  expect(writes[0]!.path).toBe("/v2/me/development/projects/project/dependency-preparations");
  expect(writes[0]!.body).toMatchObject({ cwd: ".", manager: "auto" });
  expect(localStorage.getItem("krim:dependencies:owner:1:project:active")).toContain("turn");
});
test("read-only identity cannot configure downloads or start preparation", async () => {
  settings.can_manage = false; settings.can_write = false;
  await mount("project", false);
  expect(button("保存下载配置")).toBeUndefined();
  expect(button("准备依赖").disabled).toBe(true);
  expect(writes).toHaveLength(0);
});
