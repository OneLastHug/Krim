import { act } from "react";
import { createRoot, type Root } from "react-dom/client";
import { afterEach, beforeEach, expect, test, vi } from "vitest";
import { Dialog, DialogContent, DialogHeader, DialogTitle } from "../src/components/ui/dialog";
import { PeerWorkspaceReview } from "../src/features/collaboration/PeerWorkspaceReview";
import { projectWorkspacePhases } from "../src/lib/peer-workspace-presentation";
import type { PeerWorkspaceArtifact, PeerWorkspacePhaseView, PeerWorkspaceReview as PeerWorkspaceReviewData } from "../src/lib/peer-workspace-contracts";
import type { PeerWorkspaceState } from "../src/hooks/use-peer-workspace";

const FP = "a".repeat(64);
const stage = { session_id: "sess-1", turn_id: "t" };
const phases: PeerWorkspacePhaseView[] = [
  { phase: "planning", phase_index: 0, segment_id: "seg-0", ...stage, run_id: null, status: "finished", is_current: false, mode: null, access: null, baseline_source: null },
  { phase: "writer", phase_index: 1, segment_id: "seg-1", ...stage, run_id: "run-w", status: "finished", is_current: false, mode: "isolated", access: "write", baseline_source: "git_head" },
  { phase: "consumer", phase_index: 2, segment_id: "seg-2", ...stage, run_id: "run-c", status: "running", is_current: true, mode: "isolated", access: "read", baseline_source: null },
];
function summary(recovery: "remaining" | null) {
  return { id: "art-1", source_run_id: "run-w", write_revision: 7, patch_fingerprint: FP, recovery_kind: recovery, recovery_from_action_id: recovery ? "act-0" : null };
}
function reviewFixture(opts: { workingTreeAllowed?: boolean; actions?: PeerWorkspaceState["action"][]; recovery?: "remaining" | null } = {}): PeerWorkspaceReviewData {
  const recovery = opts.recovery ?? null;
  return {
    selection: { id: "sel-1", authority_key: FP, conversation_id: "conv-1", agent_id: "child-1", revision: 3,
      request: { request_key: "rk", expected_revision: 1, mode: "isolated", suggested_mode: "isolated", stable_input: false, access: "write", reason: "需要隔离写入", baseline_source: "git_head", selection_source: "user" } },
    preparation: { id: "prep-1", segment_id: "seg-1", phase: "ready", revision: 2, run_id: "run-w", binding: null, directory: "/workspace", write_revision: 7, dirty: false, baseline_source: "git_head", access: "write", active_action_id: null, artifacts: [summary(recovery)] },
    delivery_id: "d-1", source_message_id: "msg-1",
    execution: { current_phase: "consumer", source_run_id: "run-w", phases },
    capabilities: { can_approve: true, can_select: true, can_collect: true, can_integrate: true, can_discard: true, blocked_reasons: {} },
    project_access: "write",
    user_preference: { source_message_id: "msg-1", mode: "isolated", baseline_source: "git_head", working_tree_allowed: opts.workingTreeAllowed ?? false },
    artifacts: [summary(recovery)],
    actions: (opts.actions ?? []) as PeerWorkspaceReviewData["actions"],
  };
}
function artifactFixture(recovery: "remaining" | null = null): PeerWorkspaceArtifact {
  const artifact: PeerWorkspaceArtifact = { id: "art-1", preparation_id: "prep-1", segment_id: "seg-1", source_run_id: "run-w", write_revision: 7,
    patch: { mode: "isolated", source_project_id: "p-1", workspace_project_id: "p-2", directory: "/workspace", input_version: 1, baseline_fingerprint: FP,
      changes: [{ path: "a.txt", kind: "modified", base_sha256: FP, result_sha256: FP, size: 3, binary: false, diff: "-a\n+b", diff_truncated: false, content: "b" }],
      truncated: false, created_at: 1, fingerprint: FP } };
  if (recovery) { artifact.recovery_kind = recovery; artifact.recovery_from_action_id = "act-0"; }
  return artifact;
}
function actionFixture(state: "unknown" | "accepted" | "completed", outcome: { code: string; conflicts?: string[] } | null): PeerWorkspaceState["action"] {
  return { id: "act-1", preparation_id: "prep-1",
    request: { request_key: "rk", artifact_id: "art-1", kind: "integrate", expected_patch_fingerprint: FP, expected_write_revision: 7 },
    state,
    operation_session_id: state === "unknown" ? null : "sess-7",
    operation_turn_id: state === "unknown" ? null : "turn-9",
    operation_run_id: state === "unknown" ? null : "run-3",
    outcome: outcome === null ? null : { state: "failed", patch_fingerprint: FP, applied: ["a.txt"], skipped: [], pending: ["b.txt"], code: outcome.code, ...(outcome.conflicts ? { conflicts: outcome.conflicts } : {}) },
    removed_files: null };
}
function stateFixture(review: PeerWorkspaceReviewData, artifact: PeerWorkspaceArtifact | null, overrides: Record<string, unknown> = {}): PeerWorkspaceState {
  return {
    identity: "ident", review, artifact, loading: false, error: "", approvals: [], approvalAction: null,
    phase: projectWorkspacePhases(review.execution), action: review.actions[0] ?? null,
    quiet: review.actions.length === 0 && review.preparation?.active_action_id === null, busy: false, receipt: "",
    files: { identity: "", path: "", source: null, copy: null, loading: false, error: "" },
    reload: vi.fn(), selectMode: vi.fn(async () => false), collect: vi.fn(async () => false),
    requestAction: vi.fn(async (_kind: string, _artifact: PeerWorkspaceArtifact) => false),
    observe: vi.fn(async () => undefined), readFile: vi.fn(async () => undefined),
    loadApprovals: vi.fn(async () => undefined), approve: vi.fn(async () => false), chooseArtifact: vi.fn(),
    ...overrides,
  } as PeerWorkspaceState;
}
let host: HTMLDivElement, root: Root;
async function render(state: PeerWorkspaceState, canWrite = true, canApprove = true) {
  await act(async () => root.render(<PeerWorkspaceReview state={state} canWrite={canWrite} canApprove={canApprove} />));
}
function button(label: string): HTMLButtonElement {
  const found = [...document.querySelectorAll<HTMLButtonElement>("button")].find(item => item.textContent?.trim() === label);
  expect(found, label).toBeTruthy();
  return found!;
}
function optionByValue(value: string): HTMLOptionElement {
  const found = [...document.querySelectorAll<HTMLOptionElement>("option")].find(item => item.value === value);
  expect(found, value).toBeTruthy();
  return found!;
}
beforeEach(() => { host = document.createElement("div"); document.body.append(host); root = createRoot(host); (globalThis as typeof globalThis & { IS_REACT_ACT_ENVIRONMENT: boolean }).IS_REACT_ACT_ENVIRONMENT = true; });
afterEach(async () => { await act(async () => root.unmount()); host.remove(); vi.restoreAllMocks(); });

test("current consumer run 与来源 writer run 分别显示", async () => {
  await render(stateFixture(reviewFixture(), artifactFixture(null)));
  expect(document.querySelector("[data-current-workspace-run]")!.textContent).toBe("run-c");
  expect(document.querySelector("[data-source-writer-run]")!.textContent).toBe("run-w");
});

test("环境切换后保留冻结工作区与差异入口，禁用历史操作", async () => {
  const review = { ...reviewFixture(), read_only_reason: "environment_binding_changed" };
  const state = stateFixture(review, artifactFixture(null));
  await render(state);
  expect(document.body.textContent).toContain("项目环境已切换，此处展示原执行的冻结工作区记录");
  expect(document.body.textContent).toContain("/workspace");
  for (const label of ["工作模式", "收集产物", "请求整合", "请求丢弃"]) expect(button(label).disabled).toBe(true);
  expect(button("查看差异").disabled).toBe(false);
  expect(document.body.textContent).not.toContain("重试读取");
});

test("working_tree 基线在宿主未允许时禁用，允许后可选", async () => {
  await render(stateFixture(reviewFixture({ workingTreeAllowed: false }), artifactFixture(null)));
  await act(async () => button("工作模式").click());
  expect(optionByValue("working_tree").disabled).toBe(true);
  await act(async () => root.unmount()); host.remove();
  host = document.createElement("div"); document.body.append(host); root = createRoot(host);
  await render(stateFixture(reviewFixture({ workingTreeAllowed: true }), artifactFixture(null)));
  await act(async () => button("工作模式").click());
  expect(optionByValue("working_tree").disabled).toBe(false);
});

test("保存工作模式不强制填写备注，也不再显示提交审批式文案", async () => {
  const state = stateFixture(reviewFixture(), artifactFixture(null));
  await render(state);
  await act(async () => button("工作模式").click());
  const reason = document.querySelector<HTMLTextAreaElement>("textarea")!;
  expect(reason.required).toBe(false);
  expect(button("保存工作模式").disabled).toBe(false);
  expect(document.body.textContent).not.toContain("提交模式请求");
  expect(document.body.textContent).toContain("操作是否需要确认，由执行策略决定");
});

test("模型上次选过共享不改变用户的自动配置", async () => {
  const review = reviewFixture();
  review.selection!.request.mode = "shared";
  review.selection!.request.selection_source = "agent";
  await render(stateFixture(review, artifactFixture(null)));
  await act(async () => button("工作模式").click());
  expect(optionByValue("auto").selected).toBe(true);
});

test("请求整合先出独立确认并回传原 artifact", async () => {
  const state = stateFixture(reviewFixture(), artifactFixture(null));
  await render(state);
  await act(async () => button("请求整合").click());
  expect(state.requestAction).not.toHaveBeenCalled();
  expect(document.body.textContent).toContain("请求整合此产物？");
  expect(document.body.textContent).toContain("art-1");
  await act(async () => button("建立整合请求").click());
  expect(state.requestAction).toHaveBeenCalledOnce();
  const call = vi.mocked(state.requestAction).mock.calls[0]!;
  expect(call[0]).toBe("integrate");
  expect(call[1]).toBe(state.artifact);
});

test("unknown 动作只保留观察入口，无审批也不建新动作", async () => {
  const state = stateFixture(reviewFixture({ actions: [actionFixture("unknown", null)] }), artifactFixture(null));
  await render(state);
  const section = document.querySelector('[data-action-state="unknown"]')!;
  expect(section.textContent).toContain("结果未知");
  expect(section.textContent).toContain("保留原动作，读取状态确认结果。");
  const labels = [...section.querySelectorAll("button")].map(item => item.textContent);
  expect(labels).toContain("读取原动作结果");
  expect(labels).not.toContain("查看动作审批");
  expect(button("请求整合").disabled).toBe(true);
});

test("workspace_conflict 与 remaining 产物保留双方读取入口", async () => {
  const review = reviewFixture({ actions: [actionFixture("completed", { code: "workspace_conflict", conflicts: ["plan.md", "note.md"] })], recovery: "remaining" });
  await render(stateFixture(review, artifactFixture("remaining")));
  const section = document.querySelector('[data-action-state="completed"]')!;
  expect(section.textContent).toContain("workspace_conflict");
  expect(section.textContent).toContain("冲突（保留双方）：plan.md、note.md");
  expect(document.body.textContent).toContain("部分整合后生成的剩余产物。");
  expect(optionByValue("art-1").textContent).toContain("剩余补丁");
  await act(async () => button("查看差异").click());
  expect(button("读取项目与副本内容")).toBeTruthy();
});

test("canApprove 无 canWrite 时写控件禁用而审批入口保留", async () => {
  const review = reviewFixture({ actions: [actionFixture("accepted", null)] });
  await render(stateFixture(review, artifactFixture(null)), false, true);
  for (const label of ["工作模式", "收集产物", "请求整合", "请求丢弃"]) expect(button(label).disabled).toBe(true);
  expect(button("查看动作审批").disabled).toBe(false);
});

test("嵌套父弹层下 mode/diff/confirm 用局部背景与层级且互斥，取消不关闭父层", async () => {
  const state = stateFixture(reviewFixture(), artifactFixture(null));
  await act(async () => root.render(
    <Dialog open>
      <DialogContent>
        <DialogHeader><DialogTitle>成员详情</DialogTitle></DialogHeader>
        <PeerWorkspaceReview state={state} canWrite canApprove/>
      </DialogContent>
    </Dialog>
  ));
  const parentPopup = () => document.querySelector('[data-slot="dialog-content"]:not(.peer-ws-child-popup)');
  const childPopup = () => document.querySelector('[data-slot="dialog-content"].peer-ws-child-popup');
  const childBackdrop = () => document.querySelector(".peer-ws-child-backdrop");
  expect(parentPopup()!.textContent).toContain("成员详情");
  await act(async () => button("工作模式").click());
  expect(childBackdrop()!.matches('[data-slot="dialog-overlay"]')).toBe(true);
  expect(childPopup()!.classList.contains("peer-ws-child-popup")).toBe(true);
  expect(childPopup()!.classList.contains("dev-dialog")).toBe(true);
  expect(childPopup()!.textContent).toContain("工作模式与基线");
  await act(async () => button("取消").click());
  expect(childBackdrop()).toBeNull();
  expect(childPopup()).toBeNull();
  expect(parentPopup()!.textContent).toContain("成员详情");
  await act(async () => button("查看差异").click());
  expect(childPopup()!.textContent).toContain("工作区产物差异");
  await act(async () => button("请求整合").click());
  expect(document.querySelectorAll(".peer-ws-child-backdrop")).toHaveLength(1);
  expect(document.body.textContent).not.toContain("工作区产物差异");
  expect(document.body.textContent).toContain("请求整合此产物？");
  await act(async () => button("取消").click());
  expect(childBackdrop()).toBeNull();
  expect(parentPopup()!.textContent).toContain("成员详情");
});


test("mounted member Dialog transfers focus into each child and restores its exact trigger", async () => {
  const parentClose = vi.fn();
  await act(async () => root.render(<Dialog open onOpenChange={parentClose}><DialogContent><DialogHeader><DialogTitle>成员详情</DialogTitle></DialogHeader><PeerWorkspaceReview state={stateFixture(reviewFixture(), artifactFixture())} canWrite canApprove/></DialogContent></Dialog>));
  for (const [label, heading, close] of [["工作模式", "工作模式与基线", "取消"], ["查看差异", "工作区产物差异", "返回产物"], ["请求整合", "请求整合此产物？", "取消"], ["请求丢弃", "请求丢弃此产物？", "取消"]]) {
    const trigger = button(label!); trigger.focus();
    await act(async () => trigger.click());
    const popup = document.querySelector<HTMLElement>(".peer-ws-child-popup")!;
    expect(popup.contains(document.activeElement)).toBe(true);
    expect(document.activeElement?.textContent).toBe(heading);
    const closeButton = [...popup.querySelectorAll<HTMLButtonElement>("button")].find(value => value.textContent?.trim() === close)!;
    closeButton.focus(); await act(async () => closeButton.click());
    expect(document.activeElement).toBe(trigger);
    expect(parentClose).not.toHaveBeenCalled();
  }
});
