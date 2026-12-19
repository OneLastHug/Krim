import { act } from "react";
import { createRoot, type Root } from "react-dom/client";
import { afterEach, beforeEach, expect, test, vi } from "vitest";
import { ComposerApprovalMenu } from "../../components/ComposerApprovalMenu";
import { BUILTIN_COMMANDS } from "../../lib/commands";
import { WORKSPACE_MODES, type PeerFileChange } from "../../lib/peer-workspace-contracts";
import Configuration from "./Configuration";
import { CollaborationComposer } from "./CollaborationComposer";
import { computeChangeStats, DiffCodeBlock } from "./PeerWorkspaceReview";
import type { RoomApprovalQueueItem } from "./use-room-approvals";

let host: HTMLDivElement;
let root: Root;

const reply = (body: unknown, status = 200) => new Response(JSON.stringify(body), {
  status,
  headers: { "Content-Type": "application/json" },
});

beforeEach(() => {
  Object.assign(globalThis, { IS_REACT_ACT_ENVIRONMENT: true });
  host = document.createElement("div");
  document.body.append(host);
  root = createRoot(host);
});

afterEach(async () => {
  await act(async () => root.unmount());
  host.remove();
  vi.unstubAllGlobals();
  vi.restoreAllMocks();
});

async function flush() {
  await act(async () => { await new Promise(resolve => setTimeout(resolve, 0)); });
}

test("WORKSPACE_MODES accepts adaptive and BUILTIN_COMMANDS exposes /subagents", () => {
  expect(WORKSPACE_MODES).toContain("adaptive");
  expect(BUILTIN_COMMANDS.some(item => item.id === "panel:subagents" && item.cmd === "/subagents")).toBe(true);
});

test("computeChangeStats and DiffCodeBlock render hunk/add/del lines and content fallback", async () => {
  const diffChange: PeerFileChange = {
    path: "src/audio.js",
    kind: "modified",
    base_sha256: null,
    result_sha256: null,
    size: 40,
    binary: false,
    diff: "--- a/src/audio.js\n+++ b/src/audio.js\n@@ -1,2 +1,3 @@\n const a = 1;\n-const b = 2;\n+const b = 3;\n+export default b;",
    diff_truncated: false,
    content: null,
  };
  expect(computeChangeStats(diffChange)).toEqual({ added: 2, removed: 1 });

  await act(async () => root.render(<DiffCodeBlock change={diffChange} />));
  expect(host.querySelectorAll(".peer-diff-line")).toHaveLength(5);
  expect(host.querySelectorAll(".peer-diff-line.is-hunk")).toHaveLength(1);
  expect(host.querySelectorAll(".peer-diff-line.is-add")).toHaveLength(2);
  expect(host.querySelectorAll(".peer-diff-line.is-del")).toHaveLength(1);

  const addedFile: PeerFileChange = {
    ...diffChange,
    path: "src/new.js",
    kind: "added",
    diff: null,
    content: "line1\nline2",
  };
  expect(computeChangeStats(addedFile)).toEqual({ added: 2, removed: 0 });
  await act(async () => root.render(<DiffCodeBlock change={addedFile} />));
  expect(host.querySelectorAll(".peer-diff-line.is-add")).toHaveLength(2);
});

test("ComposerApprovalMenu renders multi-agent source badge and queue pager", async () => {
  const navigate = vi.fn();
  const onDecision = vi.fn();
  await act(async () => root.render(
    <ComposerApprovalMenu
      toolApproval={{
        turnId: "turn-1",
        record: { request_id: "req-1", call_id: "call-1" },
        name: "sandbox_shell",
        arguments: { command: "npm test" },
        canAllowSession: true,
        busy: false,
        pending: false,
      }}
      planConfirmation={null}
      userQuestion={null}
      sourceLabel="工程师"
      queueIndex={0}
      queueTotal={3}
      onQueueNavigate={navigate}
      canApprove
      canRespond
      canSwitchExecutionMode={false}
      onToolDecision={onDecision}
      onPlanConfirm={async () => {}}
      onPlanReject={async () => {}}
      onQuestionAnswer={async () => {}}
      onCancelInteraction={async () => {}}
    />,
  ));

  expect(host.querySelector(".cam-source-badge")?.textContent).toContain("工程师");
  expect(host.querySelector(".cam-pager")?.textContent).toContain("1 / 3");

  const nextBtn = host.querySelector<HTMLButtonElement>('button[aria-label="下一条待确认"]');
  expect(nextBtn).toBeTruthy();
  await act(async () => nextBtn!.click());
  expect(navigate).toHaveBeenCalledWith(1);
});

test("CollaborationComposer sends a plan confirmation through the room queue", async () => {
  const answer = vi.fn(async () => undefined);
  const plan = {
    id: "plan-1", kind: "plan_confirmation" as const, status: "pending" as const, revision: 2,
    workspace_id: "ws-a", owner_id: "owner", session_id: "session-1", run_id: "run-1",
    turn_id: "turn-1", request_key: "request-1", mode_revision: 1,
    payload: { plan: "先检查项目结构，再执行修改。" }, response: null, created_at: 1, updated_at: 1,
  };
  const item: RoomApprovalQueueItem = {
    key: "plan:plan-1:2", kind: "plan", agentId: "agent-1", agentName: "工程师",
    deliveryId: "delivery-1", sessionId: "session-1", turnId: "turn-1", runId: "run-1",
    toolApproval: null, userQuestion: null, planConfirmation: plan,
  };
  await act(async () => root.render(
    <CollaborationComposer
      apiKey="key" workspace="ws-a" roomId="room-1" roomKind="group" projectId={null}
      canWrite canApprove agents={[]} choices={[]} roleName={() => ""} roomError="" externalError=""
      approvals={[item]} approvalBusyKey="" onDecideTool={async () => {}}
      onAnswerQuestion={answer} onCancelInteraction={async () => {}} onSent={() => {}}
    />,
  ));
  expect(document.body.textContent).toContain("允许按计划开始执行？");
  expect(document.querySelector("[data-plan-preview]")?.textContent).toContain("先检查项目结构，再执行修改。");
  const confirm = [...document.querySelectorAll<HTMLButtonElement>("button")]
    .find(button => button.textContent?.includes("按计划执行"));
  expect(confirm).toBeTruthy();
  await act(async () => confirm!.dispatchEvent(new MouseEvent("dblclick", { bubbles: true })));
  expect(answer).toHaveBeenCalledWith(item, expect.objectContaining({ confirmed: true }));
});

test("Configuration create dialog filters projects by workspace and renders 6 role templates", async () => {
  const projects = [
    { project_id: "p-local", environment_id: "e1", principal_id: "u", workspace_id: "ws-a", title: "当前工作区项目", generation: 0, status: "ready", created_at: 1, updated_at: 1 },
    { project_id: "p-other", environment_id: "e2", principal_id: "u", workspace_id: "ws-b", title: "其他工作区项目", generation: 0, status: "ready", created_at: 1, updated_at: 1 },
  ];
  vi.stubGlobal("fetch", vi.fn(async (input: string | URL | Request) => {
    const path = String(input);
    if (path.includes("/agents?")) return reply([]);
    if (path.startsWith("/v2/me/sandbox/projects")) return reply({ items: projects, total: 2, offset: 0, limit: 100 });
    return reply({ error: { code: "not_found" } }, 404);
  }));

  await act(async () => root.render(
    <Configuration apiKey="" workspace="ws-a" roomId="" canWrite mode="create" onClose={() => {}} onChanged={() => {}} />,
  ));
  await flush();

  const templateButtons = document.querySelectorAll(".collab-tpl-chip");
  expect(templateButtons).toHaveLength(6);
  expect(document.body.textContent).toContain("架构师");
  expect(document.body.textContent).toContain("工程师");

  const options = [...document.querySelectorAll<HTMLOptionElement>("#collaboration-project option")].map(o => o.textContent);
  expect(options).toContain("当前工作区项目");
  expect(options).not.toContain("其他工作区项目");
});

test("Configuration invite dialog defaults share_history=true and respects unchecked state", async () => {
  const calls: { path: string; method: string; body: Record<string, unknown> }[] = [];
  let rev = 1;
  vi.stubGlobal("fetch", vi.fn(async (input: string | URL | Request, options: RequestInit = {}) => {
    const path = String(input);
    if (options.method === "PUT" && path.endsWith("/members")) {
      calls.push({ path, method: "PUT", body: JSON.parse(String(options.body)) });
      rev += 1;
      return reply({ id: "room", kind: "group", title: "Team", revision: rev, project_id: null });
    }
    if (path.includes("/agents?")) {
      return reply([{
        configuration: {
          agent: { agent_id: "ag-1", version: 1 },
          name: "测试工程师",
          role_prompt: "测试",
          tools: null,
          may_delegate: false,
        },
        status: "active",
      }]);
    }
    if (path.endsWith("/members")) return reply([]);
    if (path.endsWith("/profiles")) return reply({ items: [] });
    if (path.endsWith("/conversations/room")) return reply({ id: "room", kind: "group", title: "Team", revision: rev, project_id: null });
    return reply({ error: { code: "not_found" } }, 404);
  }));

  await act(async () => root.render(
    <Configuration apiKey="" workspace="ws-a" roomId="room" canWrite mode="invite" onClose={() => {}} onChanged={() => {}} />,
  ));
  await flush();

  const candidateCheckbox = document.querySelector<HTMLInputElement>(".collab-list-row input[type='checkbox']")!;
  expect(candidateCheckbox).toBeTruthy();
  await act(async () => { candidateCheckbox.click(); });

  const shareCheckbox = document.querySelector<HTMLInputElement>(".collab-share-history-row input[type='checkbox']")!;
  expect(shareCheckbox).toBeTruthy();
  expect(shareCheckbox.checked).toBe(true);

  const submitBtn = () => [...document.querySelectorAll<HTMLButtonElement>("button")].find(b => b.textContent?.trim() === "邀请所选成员")!;
  await act(async () => submitBtn().click());
  await flush();
  expect(calls[0]!.body).toMatchObject({ share_history: true });

  await act(async () => { shareCheckbox.click(); });
  expect(shareCheckbox.checked).toBe(false);
  await act(async () => submitBtn().click());
  await flush();
  expect(calls[1]!.body).toMatchObject({ share_history: false });
});

test("Configuration archives template agents when conversation creation is rejected", async () => {
  const calls: { path: string; method: string; body?: unknown }[] = [];
  vi.stubGlobal("fetch", vi.fn(async (input: string | URL | Request, options: RequestInit = {}) => {
    const path = String(input);
    const method = options.method ?? "GET";
    calls.push({ path, method, body: options.body ? JSON.parse(String(options.body)) : undefined });
    if (path.includes("/agents?")) return reply([]);
    if (path.startsWith("/v2/me/sandbox/projects")) {
      return reply({ items: [], total: 0, offset: 0, limit: 100 });
    }
    if (method === "POST" && path.endsWith("/agents")) {
      return reply({
        configuration: {
          agent: { agent_id: "created-agent", version: 1 },
          name: "工程师",
          role_prompt: "负责实现功能",
          tools: null,
          may_delegate: false,
        },
        status: "active",
      });
    }
    if (method === "POST" && path.endsWith("/conversations")) {
      return reply({ error: { code: "invalid_input" } }, 422);
    }
    if (method === "DELETE" && path.endsWith("/agents/created-agent")) {
      return reply({ status: "archived" });
    }
    return reply({ error: { code: "not_found" } }, 404);
  }));

  await act(async () => root.render(
    <Configuration apiKey="" workspace="ws-a" roomId="" canWrite mode="create" onClose={() => {}} onChanged={() => {}} />,
  ));
  await flush();

  const title = document.querySelector<HTMLInputElement>("#collaboration-title")!;
  await act(async () => {
    Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, "value")!.set!.call(title, "失败后清理");
    title.dispatchEvent(new Event("input", { bubbles: true }));
  });
  const template = [...document.querySelectorAll<HTMLButtonElement>(".collab-tpl-chip")]
    .find(button => button.textContent?.includes("工程师"));
  expect(template).toBeTruthy();
  await act(async () => template!.click());
  const create = [...document.querySelectorAll<HTMLButtonElement>("button")]
    .find(button => button.textContent?.trim() === "创建会话");
  expect(create).toBeTruthy();
  await act(async () => { create!.click(); await new Promise(resolve => setTimeout(resolve, 0)); });

  expect(calls.some(call => call.method === "DELETE" && call.path.endsWith("/agents/created-agent"))).toBe(true);
});
