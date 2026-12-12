import { act } from "react";
import { createRoot, type Root } from "react-dom/client";
import { afterEach, beforeEach, expect, test, vi } from "vitest";
import { ComposerApprovalMenu } from "../../components/ComposerApprovalMenu";
import { BUILTIN_COMMANDS } from "../../lib/commands";
import { WORKSPACE_MODES, type PeerFileChange } from "../../lib/peer-workspace-contracts";
import Configuration from "./Configuration";
import { computeChangeStats, DiffCodeBlock } from "./PeerWorkspaceReview";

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
