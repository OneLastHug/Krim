// @vitest-environment jsdom
import { act } from "react";
import { createRoot, type Root } from "react-dom/client";
import { afterEach, describe, expect, it, vi } from "vitest";
import { TaskPlan } from "../src/components/TaskPlan";
import { ComposerApprovalMenu, type PendingToolApproval } from "../src/components/ComposerApprovalMenu";
import { ChatComposer } from "../src/components/ChatComposer";
import { MessageMarkdown } from "../src/components/messages/MessageMarkdown";
import { buildCommandCatalog } from "../src/lib/commands";
import type { PlanSnapshot } from "../src/lib/planning-contracts";
import type { PlanConfirmationRequest, UserInputRequest } from "../src/lib/interaction-contracts";
import type { SessionState } from "../src/hooks/use-session";

(globalThis as { IS_REACT_ACT_ENVIRONMENT?: boolean }).IS_REACT_ACT_ENVIRONMENT = true;

let host: HTMLDivElement | null = null;
let root: Root | null = null;

async function mount(node: React.ReactNode) {
  if (!host) {
    host = document.createElement("div");
    document.body.appendChild(host);
    root = createRoot(host);
  }
  await act(async () => {
    root!.render(node);
  });
  return host;
}

function setInputValue(input: HTMLInputElement | HTMLTextAreaElement, value: string) {
  const proto = input instanceof HTMLTextAreaElement ? HTMLTextAreaElement.prototype : HTMLInputElement.prototype;
  const setter = Object.getOwnPropertyDescriptor(proto, "value")?.set;
  setter?.call(input, value);
  input.dispatchEvent(new Event("input", { bubbles: true }));
}

afterEach(async () => {
  if (root) {
    await act(async () => {
      root!.unmount();
    });
    root = null;
  }
  host?.remove();
  host = null;
});

function makePlan(overrides: Partial<PlanSnapshot> = {}): PlanSnapshot {
  return {
    version: "planning/1",
    session_id: "s-1",
    revision: 2,
    content_hash: "a".repeat(64),
    updated_at: 100,
    counts: { pending: 1, in_progress: 1, completed: 1, blocked: 0 },
    total: 3,
    matched_total: 3,
    steps: [
      { id: "1", text: "拆出 audio.js", status: "completed" },
      { id: "2", text: "拆出 levels.js", status: "in_progress" },
      { id: "3", text: "实现 editor.js", status: "pending" },
    ],
    offset: 0,
    limit: 50,
    next_offset: null,
    ...overrides,
  };
}

function makeChatStub(draft = ""): SessionState {
  return {
    ready: true,
    id: "s-1",
    workspace: "ws-1",
    actor: { principal_id: "u-1", generation: 1, workspaces: [], target_keys: ["target-development"] },
    session: { id: "s-1", workspace_id: "ws-1", owner_id: "u-1", title: "测试", status: "open", revision: 1, target_key: "target-development", created_at: 1, updated_at: 1, dispatch_paused: false, archived_at: null, deleted_at: null },
    list: [],
    history: [],
    currentTurn: null,
    events: [],
    turnEvents: {},
    turnFacts: {},
    details: {},
    approvals: [],
    pending: [],
    otherPending: [],
    pendingControls: [],
    newPending: null,
    turnPending: null,
    draft,
    notice: null,
    creating: false,
    sending: false,
    reading: false,
    controlling: false,
    canWrite: true,
    canApprove: true,
    edit: vi.fn(),
    submit: vi.fn(async () => {}),
    control: vi.fn(async () => {}),
    refresh: vi.fn(),
    select: vi.fn(),
  } as unknown as SessionState;
}

describe("TaskPlan pure read-only step box", () => {
  it("renders a minimal read-only step box without visible header chrome or action buttons", async () => {
    const container = await mount(<TaskPlan snapshot={makePlan()} />);
    expect(container.querySelector(".task-plan-box")).not.toBeNull();
    expect(container.querySelector("summary")).toBeNull();
    expect(container.querySelectorAll("button")).toHaveLength(0);
    expect(container.querySelector('[data-status="completed"]')).not.toBeNull();
    expect(container.querySelector('[data-status="in_progress"]')).not.toBeNull();
    expect(container.querySelector('[data-status="pending"]')).not.toBeNull();
  });

  it("marks box settled when all steps are completed or abandoned", async () => {
    const container = await mount(<TaskPlan snapshot={makePlan()} abandoned />);
    expect(container.querySelector(".task-plan-box.is-settled")).not.toBeNull();
    expect(container.querySelectorAll('[data-status="abandoned"]')).toHaveLength(2);

    await mount(
      <TaskPlan
        snapshot={makePlan({
          counts: { pending: 0, in_progress: 0, completed: 3, blocked: 0 },
          steps: [
            { id: "1", text: "s1", status: "completed" },
            { id: "2", text: "s2", status: "completed" },
            { id: "3", text: "s3", status: "completed" },
          ],
        })}
      />,
    );
    expect(container.querySelector(".task-plan-box.is-settled")).not.toBeNull();
  });
});

describe("ComposerApprovalMenu unified overlay", () => {
  it("handles tool approval denial with custom feedback", async () => {
    const onToolDecision = vi.fn(async () => {});
    const item: PendingToolApproval = {
      turnId: "t-1",
      record: { request_id: "req-1", call_id: "c-1", arguments_hash: "a", tool_hash: "b" },
      name: "shell",
      arguments: { command: "pytest -q" },
      canAllowSession: true,
      busy: false,
      pending: false,
    };
    const container = await mount(
      <ComposerApprovalMenu
        toolApproval={item}
        planConfirmation={null}
        userQuestion={null}
        canApprove
        canRespond
        canSwitchExecutionMode
        onToolDecision={onToolDecision}
        onPlanConfirm={vi.fn(async () => {})}
        onPlanReject={vi.fn(async () => {})}
        onQuestionAnswer={vi.fn(async () => {})}
        onCancelInteraction={vi.fn(async () => {})}
      />,
    );

    expect(container.textContent).toContain("允许运行");
    expect(container.textContent).toContain("pytest");

    const input = container.querySelector<HTMLInputElement>("input.cam-other-input")!;
    await act(async () => {
      input.focus();
      setInputValue(input, "只跑单元测试");
    });
    const submitBtn = container.querySelector<HTMLButtonElement>("button.cam-submit-btn")!;
    await act(async () => {
      submitBtn.click();
    });
    expect(onToolDecision).toHaveBeenCalledWith(item, false, "once", "只跑单元测试");
  });

  it("handles plan confirmation auto-mode switch and rejection feedback", async () => {
    const onPlanConfirm = vi.fn(async () => {});
    const onPlanReject = vi.fn(async () => {});
    const planReq: PlanConfirmationRequest = {
      id: "int-1",
      kind: "plan_confirmation",
      status: "pending",
      revision: 1,
      workspace_id: "ws-1",
      owner_id: "u-1",
      session_id: "s-1",
      run_id: "run-1",
      turn_id: "t-1",
      request_key: "rk-1",
      mode_revision: 1,
      payload: { plan: "1. split audio" },
      response: null,
      created_at: 1,
      updated_at: 1,
    };

    const container = await mount(
      <ComposerApprovalMenu
        toolApproval={null}
        planConfirmation={planReq}
        userQuestion={null}
        canApprove
        canRespond
        canSwitchExecutionMode
        onToolDecision={vi.fn()}
        onPlanConfirm={onPlanConfirm}
        onPlanReject={onPlanReject}
        onQuestionAnswer={vi.fn(async () => {})}
        onCancelInteraction={vi.fn(async () => {})}
      />,
    );

    await act(async () => {
      container.querySelector<HTMLButtonElement>("button.cam-submit-btn")!.click();
    });
    expect(onPlanConfirm).toHaveBeenCalledWith(planReq, expect.objectContaining({ confirmed: true }), true);

    await mount(
      <ComposerApprovalMenu
        toolApproval={null}
        planConfirmation={{ ...planReq, id: "int-2", revision: 2 }}
        userQuestion={null}
        canApprove
        canRespond
        canSwitchExecutionMode
        onToolDecision={vi.fn()}
        onPlanConfirm={onPlanConfirm}
        onPlanReject={onPlanReject}
        onQuestionAnswer={vi.fn(async () => {})}
        onCancelInteraction={vi.fn(async () => {})}
      />,
    );

    const input = container.querySelector<HTMLInputElement>("input.cam-other-input")!;
    await act(async () => {
      input.focus();
      setInputValue(input, "保留单文件结构");
    });
    await act(async () => {
      input.dispatchEvent(new KeyboardEvent("keydown", { key: "Enter", bubbles: true }));
    });
    expect(onPlanReject).toHaveBeenCalledWith(
      expect.objectContaining({ id: "int-2" }),
      expect.objectContaining({ confirmed: false, feedback: "保留单文件结构" }),
    );
  });

  it("handles AskUser single-choice submission", async () => {
    const onQuestionAnswer = vi.fn(async () => {});
    const req: UserInputRequest = {
      id: "q-req-1",
      kind: "user_input",
      status: "pending",
      revision: 1,
      workspace_id: "ws-1",
      owner_id: "u-1",
      session_id: "s-1",
      run_id: "run-1",
      turn_id: "t-1",
      request_key: "rk-q",
      mode_revision: 0,
      payload: {
        questions: [{
          id: "storage",
          prompt: "关卡如何保存？",
          mode: "single",
          allow_text: true,
          options: [
            { id: "local", label: "localStorage", description: "" },
            { id: "file", label: "项目文件", description: "" },
          ],
        }],
      },
      response: null,
      created_at: 1,
      updated_at: 1,
    };

    const container = await mount(
      <ComposerApprovalMenu
        toolApproval={null}
        planConfirmation={null}
        userQuestion={req}
        canApprove
        canRespond
        canSwitchExecutionMode
        onToolDecision={vi.fn()}
        onPlanConfirm={vi.fn(async () => {})}
        onPlanReject={vi.fn(async () => {})}
        onQuestionAnswer={onQuestionAnswer}
        onCancelInteraction={vi.fn(async () => {})}
      />,
    );

    const optionButtons = [...container.querySelectorAll<HTMLButtonElement>("button.cam-opt")];
    await act(async () => {
      optionButtons[1]!.click();
    });
    await act(async () => {
      container.querySelector<HTMLButtonElement>("button.cam-submit-btn")!.click();
    });
    expect(onQuestionAnswer).toHaveBeenCalledWith(
      req,
      expect.objectContaining({
        answers: [{ question_id: "storage", option_ids: ["file"], text: null }],
        confirmed: null,
      }),
    );
  });
});

describe("ChatComposer slash commands, skills, and Codex mode pill", () => {
  it("shows mode pill only when active, closes on ×, and lists builtin + skill slash commands", async () => {
    const onModeChange = vi.fn();
    const onRunCommand = vi.fn();
    const catalog = buildCommandCatalog([{ id: "sk-1", name: "code-review", description: "审查代码" }]);

    const container = await mount(
      <ChatComposer
        chat={makeChatStub("/")}
        mode="default"
        onModeChange={onModeChange}
        commands={catalog}
        onRunCommand={onRunCommand}
      />,
    );

    expect(container.querySelector(".composer-mode-pill")).toBeNull();
    expect(container.querySelector('[role="listbox"][aria-label="快捷命令"]')).not.toBeNull();
    expect(container.textContent).toContain("/plan");
    expect(container.textContent).toContain("/code-review");

    await mount(
      <ChatComposer
        chat={makeChatStub("")}
        mode="plan"
        onModeChange={onModeChange}
        commands={catalog}
        onRunCommand={onRunCommand}
      />,
    );

    expect(container.querySelector(".composer-mode-pill")).not.toBeNull();
    await act(async () => {
      container.querySelector<HTMLButtonElement>("button.composer-mode-close")!.click();
    });
    expect(onModeChange).toHaveBeenCalledWith("default");
  });
});

describe("MessageMarkdown project file links", () => {
  it("opens relative project markdown paths via onOpenFile instead of navigating away", async () => {
    const onOpenFile = vi.fn();
    const container = await mount(
      <MessageMarkdown
        text="查看方案：[.krim/plans/refactor.md](.krim/plans/refactor.md)"
        onCopy={vi.fn(async () => true)}
        onOpenFile={onOpenFile}
      />,
    );
    const link = container.querySelector<HTMLAnchorElement>("a.message-file-link")!;
    expect(link).not.toBeNull();
    await act(async () => {
      link.click();
    });
    expect(onOpenFile).toHaveBeenCalledWith(".krim/plans/refactor.md");
  });
});
