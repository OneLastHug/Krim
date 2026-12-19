import { act } from "react";
import { createRoot, type Root } from "react-dom/client";
import { afterEach, beforeEach, expect, test, vi } from "vitest";
import { useRoomApprovals } from "./use-room-approvals";
import type { Delivery } from "./contracts";

let root: Root;
let host: HTMLDivElement;

const reply = (body: unknown, status = 200) => new Response(JSON.stringify(body), {
  status,
  headers: { "Content-Type": "application/json" },
});

const delivery: Delivery = {
  id: "delivery-1",
  message_id: "message-1",
  target: { agent_id: "agent-1" },
  status: "waiting_input",
  reply_message_id: null,
  launch: { session_id: "session-1", turn_id: "turn-1", run_id: "run-1" },
};

const capability = {
  schema_version: "execution-capabilities/1",
  session_id: "session-1",
  run_id: "run-1",
  tools: [],
  pending_approvals: [{
    request_id: "approval-1",
    call_id: "call-1",
    name: "sandbox_shell",
    arguments: { command: "pwd" },
    arguments_hash: "a".repeat(64),
    tool_hash: "b".repeat(64),
  }],
  environment_tools: [],
};

const interactions = {
  mode: "plan",
  revision: 2,
  pending: [{
    id: "plan-1",
    kind: "plan_confirmation",
    status: "pending",
    revision: 3,
    workspace_id: "workspace-1",
    owner_id: "owner-1",
    session_id: "session-1",
    run_id: "run-1",
    turn_id: "turn-1",
    request_key: "request-1",
    mode_revision: 2,
    payload: { plan: "第一步：检查项目" },
    response: null,
    created_at: 1,
    updated_at: 2,
  }],
};

function Probe() {
  const state = useRoomApprovals({
    apiKey: "key",
    workspace: "workspace-1",
    deliveries: [delivery],
    roleName: () => "工程师",
    onMutated: () => undefined,
  });
  return <div>{state.items.map(item => (
    <div
      key={item.key}
      data-kind={item.kind}
      data-session-scope={item.toolApproval?.canAllowSession ? "true" : "false"}
    >
      {item.planConfirmation?.payload.plan ?? item.toolApproval?.name}
    </div>
  ))}</div>;
}

beforeEach(() => {
  Object.assign(globalThis, { IS_REACT_ACT_ENVIRONMENT: true });
  host = document.createElement("div");
  document.body.append(host);
  root = createRoot(host);
  vi.stubGlobal("fetch", vi.fn(async (input: string | URL | Request) => {
    const path = String(input);
    if (path.includes("/execution-environment")) return reply(capability);
    if (path.includes("/interactions")) return reply(interactions);
    if (path.includes("/execution-policy")) {
      return reply({
        session_id: "session-1", mode: "manual", revision: 1, updated_at: 1, updated_by: "owner-1",
        project_id: "project-1", project_access: "read", project_access_revision: 1,
      });
    }
    return reply({ error: { code: "not_found" } }, 404);
  }));
});

afterEach(async () => {
  await act(async () => root.unmount());
  host.remove();
  vi.unstubAllGlobals();
});

test("room approval queue includes plan confirmations and hides session scope without write access", async () => {
  await act(async () => {
    root.render(<Probe />);
    await new Promise(resolve => setTimeout(resolve, 0));
  });

  const plan = host.querySelector('[data-kind="plan"]');
  const tool = host.querySelector('[data-kind="tool"]');
  expect(plan?.textContent).toContain("第一步：检查项目");
  expect(tool?.getAttribute("data-session-scope")).toBe("false");
});
