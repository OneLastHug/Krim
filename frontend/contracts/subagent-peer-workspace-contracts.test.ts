// peer workspace 合同测试：覆盖 review/artifact/action/file 解析的身份校验、
// patch/outcome 结构解析、nullable 骨架与客户端真实 HTTP 路径、请求体透传与本地拒绝。
import { beforeEach, describe, expect, it, vi } from "vitest";
import {
  parsePeerWorkspaceAction,
  parsePeerWorkspaceArtifactDetail,
  parsePeerWorkspaceFilePage,
  parsePeerWorkspaceReview,
} from "../src/lib/peer-workspace-contracts";
import {
  readPeerWorkspaceReview,
  readPeerWorkspaceFile,
  requestPeerWorkspaceAction,
  selectPeerWorkspace,
} from "../src/lib/peer-workspace-client";

const requestMock = vi.hoisted(() => vi.fn());
vi.mock("../src/api", async (importOriginal) => ({
  ...(await importOriginal<typeof import("../src/api")>()),
  request: requestMock,
}));

const HEX = "ab".repeat(32);

beforeEach(() => requestMock.mockReset());

function patchFixture(): Record<string, unknown> {
  return {
    mode: "isolated_write",
    source_project_id: "project-1",
    workspace_project_id: "project-1",
    directory: "peer/subagent-workspaces/agent-1",
    input_version: 3,
    baseline_fingerprint: HEX,
    changes: [{
      path: "src/main.py", kind: "modified", base_sha256: null, result_sha256: HEX,
      size: 4, binary: false, diff: null, diff_truncated: false, content: "hi\n",
    }],
    truncated: false,
    created_at: 1767000000,
    fingerprint: HEX,
  };
}

function artifactSummary(): Record<string, unknown> {
  return {
    id: "artifact-1", source_run_id: "run-1", write_revision: 7,
    patch_fingerprint: HEX, recovery_kind: null, recovery_from_action_id: null,
  };
}

function actionFixture(): Record<string, unknown> {
  return {
    id: "action-1", preparation_id: "prep-1",
    request: {
      request_key: "rk-action", artifact_id: "artifact-1", kind: "integrate",
      expected_patch_fingerprint: HEX, expected_write_revision: 7,
    },
    state: "accepted", operation_session_id: null, operation_turn_id: null,
    operation_run_id: null, outcome: null, removed_files: null,
  };
}

function reviewFixture(overrides: Record<string, unknown> = {}): Record<string, unknown> {
  return {
    selection: {
      id: "sel-1", authority_key: HEX, conversation_id: "conv-1", agent_id: "agent-1", revision: 3,
      request: {
        request_key: "rk-1", expected_revision: 2, mode: "auto", suggested_mode: "shared",
        stable_input: false, access: "write", reason: "协作写回", selection_source: "user",
      },
    },
    preparation: {
      id: "prep-1", segment_id: "seg-1", phase: "ready", revision: 5, run_id: null, binding: null,
      directory: "peer/subagent-workspaces/agent-1", write_revision: 7, dirty: false,
      baseline_source: "git_head", access: "write", active_action_id: null,
      artifacts: [artifactSummary()],
    },
    delivery_id: "delivery-1",
    source_message_id: "message-1",
    execution: {
      current_phase: "writer",
      phases: [{
        phase: "writer", phase_index: 2, session_id: "session-1", segment_id: "seg-1",
        turn_id: "turn-1", run_id: "run-1", status: "completed", is_current: true,
        mode: "isolated_write", access: "write", baseline_source: "git_head",
      }],
      source_run_id: "run-1",
    },
    capabilities: {
      can_approve: true, can_select: true, can_collect: true, can_integrate: true,
      can_discard: false, blocked_reasons: { can_discard: "workspace_unavailable" },
    },
    project_access: "write",
    user_preference: {
      source_message_id: "message-1", mode: "auto", baseline_source: null, working_tree_allowed: false,
    },
    artifacts: [artifactSummary()],
    actions: [actionFixture()],
    ...overrides,
  };
}

function filePageFixture(): Record<string, unknown> {
  return {
    artifact_id: "artifact-1", path: "src/main.py", side: "source",
    write_revision: 7, patch_fingerprint: HEX,
    file: {
      path: "src/main.py", offset: 0, size: 4, eof: true, sha256: HEX,
      data: "AAEC", project_id: "project-1", generation: 1, may_change: false,
    },
  };
}

const REVIEW_EXPECTED = { conversationId: "conv-1", agentId: "agent-1", deliveryId: "delivery-1" };

describe("peer workspace 合同", () => {
  it.each([
    "00000000-0000-4000-8000-000000000001",
    "agent-00000000-0000-4000-8000-000000000001",
    "role-00000000-0000-4000-8000-000000000001",
    "a".repeat(128),
  ])("工作区读取和模式选择接受合法角色标识 %s", async agentId => {
    const fixture = reviewFixture();
    const selection = fixture.selection as Record<string, unknown>;
    selection.agent_id = agentId;
    requestMock.mockResolvedValueOnce(fixture);
    await readPeerWorkspaceReview("key-1", "ws-1", "conv-1", agentId, "delivery-1");
    expect(requestMock).toHaveBeenLastCalledWith(
      `/v2/workspaces/ws-1/collaboration/conversations/conv-1/agents/${agentId}/workspace-review?delivery_id=delivery-1`,
      "key-1", undefined, undefined,
    );
    const body = { request_key: "rk-select", expected_revision: 2, mode: "auto" as const, reason: "核对角色标识" };
    requestMock.mockResolvedValueOnce(selection);
    await selectPeerWorkspace("key-1", "ws-1", "conv-1", agentId, body);
    expect(requestMock).toHaveBeenLastCalledWith(
      `/v2/workspaces/ws-1/collaboration/conversations/conv-1/agents/${agentId}/workspace`,
      "key-1", body, undefined, "PUT",
    );
  });

  it("角色标识超过后端长度上限时不发送工作区请求", async () => {
    const agentId = "a".repeat(129);
    await expect(readPeerWorkspaceReview("key-1", "ws-1", "conv-1", agentId)).rejects.toThrow();
    await expect(selectPeerWorkspace("key-1", "ws-1", "conv-1", agentId, {
      request_key: "rk-select", expected_revision: 0, mode: "auto", reason: "核对上限",
    })).rejects.toThrow();
    expect(requestMock).not.toHaveBeenCalled();
  });

  it("review 解析保留能力、preparation 与 action 绑定", () => {
    const review = parsePeerWorkspaceReview(reviewFixture(), REVIEW_EXPECTED);
    expect(review.delivery_id).toBe("delivery-1");
    expect(review.selection?.conversation_id).toBe("conv-1");
    expect(review.capabilities.can_integrate).toBe(true);
    expect(review.capabilities.blocked_reasons.can_discard).toBe("workspace_unavailable");
    expect(review.preparation?.artifacts[0]!.patch_fingerprint).toBe(HEX);
    expect(review.actions[0]!.preparation_id).toBe("prep-1");
    expect(review.actions[0]!.request.artifact_id).toBe("artifact-1");
    expect(review.project_access).toBe("write");
    expect(review.user_preference.working_tree_allowed).toBe(false);
    expect(review.read_only_reason).toBeNull();
  });

  it("review 保留历史只读原因并拒绝无效字段", () => {
    const fixture = reviewFixture();
    const historical = { ...fixture, read_only_reason: "environment_binding_changed" };
    expect(parsePeerWorkspaceReview(historical, REVIEW_EXPECTED).read_only_reason).toBe("environment_binding_changed");
    expect(() => parsePeerWorkspaceReview({ ...fixture, read_only_reason: true }, REVIEW_EXPECTED)).toThrow();
  });

  it("review 身份不匹配（selection/delivery/project_access/action归属）抛错", () => {
    expect(() => parsePeerWorkspaceReview(reviewFixture(), { ...REVIEW_EXPECTED, agentId: "agent-2" })).toThrow();
    expect(() => parsePeerWorkspaceReview(reviewFixture(), { ...REVIEW_EXPECTED, deliveryId: "delivery-2" })).toThrow();
    expect(() => parsePeerWorkspaceReview(reviewFixture(), { ...REVIEW_EXPECTED, deliveryId: null })).toThrow();
    const foreign = reviewFixture();
    (foreign.selection as Record<string, unknown>).conversation_id = "conv-9";
    expect(() => parsePeerWorkspaceReview(foreign, REVIEW_EXPECTED)).toThrow();
    const stray = reviewFixture({ preparation: null });
    expect(() => parsePeerWorkspaceReview(stray, REVIEW_EXPECTED)).toThrow();
    const badAccess = reviewFixture();
    badAccess.project_access = "admin";
    expect(() => parsePeerWorkspaceReview(badAccess, REVIEW_EXPECTED)).toThrow();
  });

  it("未选择工作区时允许全 null 骨架", () => {
    const review = parsePeerWorkspaceReview(reviewFixture({
      selection: null, preparation: null, delivery_id: null, source_message_id: null,
      artifacts: [], actions: [],
      execution: { current_phase: null, phases: [], source_run_id: null },
      capabilities: {
        can_approve: false, can_select: false, can_collect: false,
        can_integrate: false, can_discard: false, blocked_reasons: {},
      },
      project_access: null,
      user_preference: { source_message_id: null, mode: null, baseline_source: null, working_tree_allowed: false },
    }), { conversationId: "conv-1", agentId: "agent-1", deliveryId: null });
    expect(review.selection).toBeNull();
    expect(review.preparation).toBeNull();
    expect(review.artifacts).toEqual([]);
    expect(review.execution.current_phase).toBeNull();
  });

  it("artifact detail 保留 patch.changes 且子工作区字段成对出现", () => {
    const detail = parsePeerWorkspaceArtifactDetail({
      id: "artifact-1", preparation_id: "prep-1", segment_id: "seg-1", source_run_id: "run-1",
      write_revision: 7, patch: patchFixture(),
    });
    expect(detail.patch.fingerprint).toBe(HEX);
    expect(detail.patch.input_version).toBe(3);
    expect(detail.patch.changes[0]!.path).toBe("src/main.py");
    expect(detail.patch.changes[0]!.content).toBe("hi\n");
    expect(detail.recovery_kind).toBeUndefined();
    const brokenPatch = patchFixture() as Record<string, unknown>;
    delete brokenPatch.fingerprint;
    expect(() => parsePeerWorkspaceArtifactDetail({
      id: "artifact-1", preparation_id: "prep-1", segment_id: "seg-1", source_run_id: "run-1",
      write_revision: 7, patch: brokenPatch,
    })).toThrow();
    expect(() => parsePeerWorkspaceArtifactDetail({
      id: "artifact-1", preparation_id: "prep-1", segment_id: "seg-1", source_run_id: "run-1",
      write_revision: 7, patch: patchFixture(), child_workspace: { assignment: {} },
    })).toThrow();
  });

  it("action 解析校验状态、kind、artifact 绑定与 outcome 结构", () => {
    const parsed = parsePeerWorkspaceAction(actionFixture(), { artifactId: "artifact-1" });
    expect(parsed.state).toBe("accepted");
    expect(parsed.outcome).toBeNull();
    expect(() => parsePeerWorkspaceAction(actionFixture(), { artifactId: "artifact-2" })).toThrow();
    const broken = actionFixture();
    (broken.request as Record<string, unknown>).kind = "merge";
    expect(() => parsePeerWorkspaceAction(broken)).toThrow();
    expect(() => parsePeerWorkspaceAction({ ...actionFixture(), removed_files: -1 })).toThrow();
    const outcome = {
      state: "integrated", patch_fingerprint: HEX, applied: ["src/main.py"], skipped: [], pending: [],
      code: null, post_fingerprint: HEX,
    };
    const withOutcome = parsePeerWorkspaceAction({ ...actionFixture(), outcome });
    expect(withOutcome.outcome?.state).toBe("integrated");
    expect(withOutcome.outcome?.applied).toEqual(["src/main.py"]);
    expect(withOutcome.outcome?.conflicts).toBeUndefined();
    const missingPost = { ...outcome } as Record<string, unknown>;
    delete missingPost.post_fingerprint;
    expect(parsePeerWorkspaceAction({ ...actionFixture(), outcome: missingPost }).outcome?.post_fingerprint).toBeUndefined();
  });

  it("public file page omits stat_token and strictly validates its public fields", () => {
    const page = parsePeerWorkspaceFilePage(filePageFixture(), {
      artifactId: "artifact-1", path: "src/main.py", side: "source",
    });
    expect(page.file?.eof).toBe(true);
    expect(page.file?.may_change).toBe(false);
    expect(page.file?.stat_token).toBeUndefined();
    expect(page.file?.project_id).toBe("project-1");
    expect(page.file?.generation).toBe(1);
    const expected = { artifactId: "artifact-1", path: "src/main.py", side: "source" as const };
    for (const changes of [{ sha256: "a".repeat(63) }, { may_change: "false" }, { generation: undefined }, { data: "A" }]) {
      const raw = filePageFixture(); raw.file = { ...(raw.file as Record<string, unknown>), ...changes };
      expect(() => parsePeerWorkspaceFilePage(raw, expected)).toThrow();
    }
    const empty = filePageFixture(); empty.file = { ...(empty.file as Record<string, unknown>), data: "", size: 0 };
    expect(parsePeerWorkspaceFilePage(empty, expected).file?.data).toBe("");
    const optional = filePageFixture(); optional.file = { ...(optional.file as Record<string, unknown>), stat_token: [1, 2, 3, 1700000000000000000, 1700000000000000001] };
    expect(parsePeerWorkspaceFilePage(optional, expected).file?.stat_token).toHaveLength(5);
    expect(() => parsePeerWorkspaceFilePage(filePageFixture(), {
      artifactId: "artifact-2", path: "src/main.py", side: "source",
    })).toThrow();
    expect(() => parsePeerWorkspaceFilePage({ ...filePageFixture(), side: "copy" }, {
      artifactId: "artifact-1", path: "src/main.py", side: "source",
    })).toThrow();
  });

  it("客户端走真实 HTTP 路径（PUT workspace）并本地拒绝非法请求体", async () => {
    requestMock.mockResolvedValueOnce({ ...filePageFixture(), side: "copy" });
    const controller = new AbortController();
    const page = await readPeerWorkspaceFile(
      "key-1", "ws-1", "conv-1", "delivery-1", "artifact-1", "src/main.py", "copy", 128, controller.signal,
    );
    expect(requestMock).toHaveBeenCalledWith(
      "/v2/workspaces/ws-1/collaboration/conversations/conv-1/executions/delivery-1"
        + "/workspace/artifacts/artifact-1/file?path=src%2Fmain.py&side=copy&offset=128",
      "key-1", undefined, controller.signal,
    );
    expect(page.file).not.toBeNull();
    const selectionFixture = {
      id: "sel-1", authority_key: HEX, conversation_id: "conv-1", agent_id: "agent-1", revision: 3,
      request: {
        request_key: "rk-select", expected_revision: 2, mode: "auto", suggested_mode: "shared",
        stable_input: false, access: "write", reason: "协作写回",
      },
    };
    requestMock.mockResolvedValueOnce(selectionFixture);
    const body = { request_key: "rk-select", expected_revision: 2, mode: "auto" as const, reason: "协作写回" };
    await selectPeerWorkspace("key-1", "ws-1", "conv-1", "agent-1", body);
    expect(requestMock).toHaveBeenLastCalledWith(
      "/v2/workspaces/ws-1/collaboration/conversations/conv-1/agents/agent-1/workspace",
      "key-1", body, undefined, "PUT",
    );
    requestMock.mockResolvedValueOnce(actionFixture());
    const actionBody = {
      request_key: "rk-action", artifact_id: "artifact-1",
      expected_patch_fingerprint: HEX, expected_write_revision: 7,
    };
    const action = await requestPeerWorkspaceAction("key-1", "ws-1", "conv-1", "delivery-1", "integrate", actionBody);
    expect(action.state).toBe("accepted");
    expect(requestMock).toHaveBeenLastCalledWith(
      "/v2/workspaces/ws-1/collaboration/conversations/conv-1/executions/delivery-1/workspace/integrate",
      "key-1", actionBody,
    );
    await expect(selectPeerWorkspace("key-1", "ws-1", "conv-1", "agent-1", {
      request_key: "bad key!", expected_revision: 2, mode: "auto", reason: "x",
    })).rejects.toThrow();
    await expect(requestPeerWorkspaceAction("key-1", "ws-1", "conv-1", "delivery-1", "discard", {
      ...actionBody, expected_patch_fingerprint: "zz",
    })).rejects.toThrow();
    expect(requestMock).toHaveBeenCalledTimes(3);
  });
});
