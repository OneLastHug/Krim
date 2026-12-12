// peer workspace 读合同：按后端 collaboration/execution/workspace_review.py、
// execution/workspace_contracts.py 与 subagents/workspace.py 的返回精确解析。
// 字段保持 snake_case，nullable 与后端一致（exclude_if 为 null/空的字段缺席）；
// 不替服务端捏造事实（含 mode、权限与 blocked 原因），身份字段缺失或不匹配一律抛错。

function fail(message = "peer workspace 响应无效"): never { throw new Error(message); }
const object_ = (value: unknown): Record<string, unknown> => {
  if (typeof value !== "object" || value === null || Array.isArray(value)) fail();
  return value as Record<string, unknown>;
};
const bounded = (value: unknown, max: number): string => {
  if (typeof value !== "string" || !value || value.length > max || /[\u0000-\u001f]/.test(value)) fail();
  return value;
};
const nullable = (value: unknown, max: number): string | null => value === null ? null : bounded(value, max);
const text = (value: unknown, max: number): string => {
  if (typeof value !== "string" || value.length > max) fail();
  return value;
};
const nullableText = (value: unknown, max: number): string | null => value === null ? null : text(value, max);
const integer = (value: unknown, min = 0): number => {
  if (typeof value !== "number" || !Number.isSafeInteger(value) || value < min) fail();
  return value;
};
const momentNumber = (value: unknown): number => {
  if (typeof value !== "number" || !Number.isFinite(value) || value < 0) fail();
  return value;
};
const boolean_ = (value: unknown): boolean => {
  if (typeof value !== "boolean") fail();
  return value;
};
const literal = <T extends string>(value: unknown, allowed: readonly T[], message: string): T => {
  if (!allowed.includes(value as T)) fail(message);
  return value as T;
};
const fingerprint = (value: unknown): string => {
  if (typeof value !== "string" || !/^[0-9a-f]{64}$/.test(value)) fail();
  return value;
};
const stringArray = (value: unknown, maxItems: number): string[] => {
  if (!Array.isArray(value) || value.length > maxItems) fail();
  return value.map(item => bounded(item, 512));
};
const opaque = (value: unknown): Record<string, unknown> => {
  if (typeof value !== "object" || value === null || Array.isArray(value)) fail();
  return value as Record<string, unknown>;
};
const nullableOpaque = (value: unknown): Record<string, unknown> | null => value === null ? null : opaque(value);
const required = (value: Record<string, unknown>, keys: readonly string[]): void => {
  for (const key of keys) if (!(key in value)) fail();
};

export const WORKSPACE_MODES = ["adaptive", "auto", "shared", "isolated"] as const;
export const SUGGESTED_MODES = ["shared", "isolated"] as const;
export const BASELINE_SOURCES = ["git_head", "working_tree"] as const;
export const SELECTION_SOURCES = ["user", "stored", "agent", "default"] as const;
export const ACCESS_LEVELS = ["read", "write"] as const;
export const PREPARATION_PHASES = ["pending", "ready", "failed", "unknown", "retired"] as const;
export const ACTION_KINDS = ["integrate", "discard"] as const;
export const ACTION_STATES = ["accepted", "completed", "failed", "unknown"] as const;
export const RECOVERY_KINDS = ["remaining", "review_current"] as const;
export const PATCH_CHANGE_KINDS = ["modified", "added", "removed"] as const;
export const INTEGRATION_STATES = ["integrated", "baseline_changed", "artifact_changed", "failed"] as const;
export const FILE_SIDES = ["source", "copy"] as const;
export const EXECUTION_ROLES = ["consumer", "planning", "writer"] as const;
export type PeerFileSide = (typeof FILE_SIDES)[number];

export interface PeerWorkspaceSelectionRequest {
  request_key: string;
  expected_revision: number;
  mode: (typeof WORKSPACE_MODES)[number];
  suggested_mode: (typeof SUGGESTED_MODES)[number];
  stable_input: boolean;
  access: (typeof ACCESS_LEVELS)[number];
  reason: string;
  baseline_source?: (typeof BASELINE_SOURCES)[number];
  source_message_id?: string;
  selection_source?: (typeof SELECTION_SOURCES)[number];
}

export interface PeerWorkspaceSelection {
  id: string;
  authority_key: string;
  conversation_id: string;
  agent_id: string;
  revision: number;
  request: PeerWorkspaceSelectionRequest;
}

export interface SelectionExpectation { conversationId: string; agentId: string }

export function parsePeerWorkspaceSelection(raw: unknown, expected: SelectionExpectation): PeerWorkspaceSelection {
  const value = object_(raw);
  required(value, ["id", "authority_key", "conversation_id", "agent_id", "revision", "request"]);
  const requestValue = object_(value.request);
  required(requestValue, ["request_key", "expected_revision", "mode", "suggested_mode", "stable_input", "access", "reason"]);
  const request: PeerWorkspaceSelectionRequest = {
    request_key: bounded(requestValue.request_key, 128),
    expected_revision: integer(requestValue.expected_revision),
    mode: literal(requestValue.mode, WORKSPACE_MODES, "peer workspace 选择 mode 无效"),
    suggested_mode: literal(requestValue.suggested_mode, SUGGESTED_MODES, "peer workspace 选择 mode 无效"),
    stable_input: boolean_(requestValue.stable_input),
    access: literal(requestValue.access, ACCESS_LEVELS, "peer workspace 选择 access 无效"),
    reason: bounded(requestValue.reason, 2048),
  };
  if (requestValue.baseline_source !== undefined && requestValue.baseline_source !== null) {
    request.baseline_source = literal(requestValue.baseline_source, BASELINE_SOURCES, "peer workspace 基线来源无效");
  }
  if (requestValue.source_message_id !== undefined && requestValue.source_message_id !== null) {
    request.source_message_id = bounded(requestValue.source_message_id, 256);
  }
  if (requestValue.selection_source !== undefined && requestValue.selection_source !== null) {
    request.selection_source = literal(requestValue.selection_source, SELECTION_SOURCES, "peer workspace 选择来源无效");
  }
  const selection: PeerWorkspaceSelection = {
    id: bounded(value.id, 256),
    authority_key: fingerprint(value.authority_key),
    conversation_id: bounded(value.conversation_id, 256),
    agent_id: bounded(value.agent_id, 256),
    revision: integer(value.revision, 1),
    request,
  };
  if (selection.conversation_id !== expected.conversationId || selection.agent_id !== expected.agentId) {
    fail("peer workspace selection 身份不匹配");
  }
  return selection;
}

/** PUT workspace 请求体：与后端 api PeerWorkspaceSelectionBody 完全同形。 */
export interface PeerWorkspaceSelectionBody {
  request_key: string;
  expected_revision: number;
  mode: (typeof WORKSPACE_MODES)[number];
  suggested_mode?: (typeof SUGGESTED_MODES)[number];
  stable_input?: boolean;
  access?: (typeof ACCESS_LEVELS)[number];
  reason: string;
  baseline_source?: (typeof BASELINE_SOURCES)[number] | null;
  source_message_id?: string | null;
}

export interface PeerWorkspaceCollectBody { request_key: string; expected_preparation_revision: number }

export interface PeerWorkspaceActionBody {
  request_key: string;
  artifact_id: string;
  expected_patch_fingerprint: string;
  expected_write_revision: number;
}

export interface PeerWorkspacePhaseView {
  phase: (typeof EXECUTION_ROLES)[number];
  phase_index: number;
  session_id: string;
  segment_id: string;
  turn_id: string;
  run_id: string | null;
  status: string;
  is_current: boolean;
  mode: string | null;
  access: string | null;
  baseline_source: string | null;
}

export interface PeerWorkspaceExecutionView {
  current_phase: (typeof EXECUTION_ROLES)[number] | null;
  phases: PeerWorkspacePhaseView[];
  source_run_id: string | null;
}

export interface PeerWorkspaceCapabilities {
  can_approve: boolean;
  can_select: boolean;
  can_collect: boolean;
  can_integrate: boolean;
  can_discard: boolean;
  blocked_reasons: Record<string, string>;
}

export interface PeerWorkspaceUserPreference {
  source_message_id: string | null;
  mode: string | null;
  baseline_source: string | null;
  working_tree_allowed: boolean;
}

export interface PeerWorkspaceArtifactSummary {
  id: string;
  source_run_id: string;
  write_revision: number;
  patch_fingerprint: string;
  recovery_kind: (typeof RECOVERY_KINDS)[number] | null;
  recovery_from_action_id: string | null;
}

export interface PeerWorkspacePreparationView {
  id: string;
  segment_id: string;
  phase: (typeof PREPARATION_PHASES)[number];
  revision: number;
  run_id: string | null;
  binding: Record<string, unknown> | null;
  directory: string;
  write_revision: number;
  dirty: boolean;
  baseline_source: string | null;
  access: (typeof ACCESS_LEVELS)[number];
  active_action_id: string | null;
  artifacts: PeerWorkspaceArtifactSummary[];
}

export interface PeerWorkspaceActionRequestBody {
  request_key: string;
  artifact_id: string;
  kind: (typeof ACTION_KINDS)[number];
  expected_patch_fingerprint: string;
  expected_write_revision: number;
}

export interface PeerWorkspaceAction {
  id: string;
  preparation_id: string;
  request: PeerWorkspaceActionRequestBody;
  state: (typeof ACTION_STATES)[number];
  operation_session_id: string | null;
  operation_turn_id: string | null;
  operation_run_id: string | null;
  outcome: PeerIntegrationOutcome | null;
  removed_files: number | null;
}

export interface PeerWorkspaceReview {
  read_only_reason?: string | null;
  selection: PeerWorkspaceSelection | null;
  preparation: PeerWorkspacePreparationView | null;
  delivery_id: string | null;
  source_message_id: string | null;
  execution: PeerWorkspaceExecutionView;
  capabilities: PeerWorkspaceCapabilities;
  project_access: "read" | "write" | null;
  user_preference: PeerWorkspaceUserPreference;
  artifacts: PeerWorkspaceArtifactSummary[];
  actions: PeerWorkspaceAction[];
}

function parseArtifactSummary(raw: unknown): PeerWorkspaceArtifactSummary {
  const value = object_(raw);
  required(value, ["id", "source_run_id", "write_revision", "patch_fingerprint", "recovery_kind", "recovery_from_action_id"]);
  return {
    id: bounded(value.id, 256),
    source_run_id: bounded(value.source_run_id, 256),
    write_revision: integer(value.write_revision),
    patch_fingerprint: fingerprint(value.patch_fingerprint),
    recovery_kind: value.recovery_kind === null
      ? null
      : literal(value.recovery_kind, RECOVERY_KINDS, "peer workspace artifact 恢复类别无效"),
    recovery_from_action_id: nullable(value.recovery_from_action_id, 256),
  };
}

export interface ReviewExpectation { conversationId: string; agentId: string; deliveryId: string | null }

export function parsePeerWorkspaceReview(raw: unknown, expected: ReviewExpectation): PeerWorkspaceReview {
  const value = object_(raw);
  required(value, ["selection", "preparation", "delivery_id", "source_message_id", "execution",
    "capabilities", "project_access", "user_preference", "artifacts", "actions"]);
  const deliveryId = nullable(value.delivery_id, 256);
  if (deliveryId !== expected.deliveryId) fail("peer workspace review delivery 不匹配");
  const selection = value.selection === null ? null : parsePeerWorkspaceSelection(value.selection, expected);
  const capabilitiesValue = object_(value.capabilities);
  required(capabilitiesValue, ["can_approve", "can_select", "can_collect", "can_integrate", "can_discard", "blocked_reasons"]);
  const blocked = object_(capabilitiesValue.blocked_reasons);
  const capabilities: PeerWorkspaceCapabilities = {
    can_approve: boolean_(capabilitiesValue.can_approve),
    can_select: boolean_(capabilitiesValue.can_select),
    can_collect: boolean_(capabilitiesValue.can_collect),
    can_integrate: boolean_(capabilitiesValue.can_integrate),
    can_discard: boolean_(capabilitiesValue.can_discard),
    blocked_reasons: Object.fromEntries(
      Object.entries(blocked).map(([key, reason]) => [key, bounded(reason, 128)]),
    ),
  };
  const executionValue = object_(value.execution);
  required(executionValue, ["current_phase", "phases", "source_run_id"]);
  if (!Array.isArray(executionValue.phases)) fail();
  const execution: PeerWorkspaceExecutionView = {
    current_phase: executionValue.current_phase === null
      ? null
      : literal(executionValue.current_phase, EXECUTION_ROLES, "peer workspace 阶段无效"),
    phases: executionValue.phases.map(item => {
      const node = object_(item);
      required(node, ["phase", "phase_index", "session_id", "segment_id", "turn_id", "run_id",
        "status", "is_current", "mode", "access", "baseline_source"]);
      return {
        phase: literal(node.phase, EXECUTION_ROLES, "peer workspace 阶段无效"),
        phase_index: integer(node.phase_index),
        session_id: bounded(node.session_id, 256),
        segment_id: bounded(node.segment_id, 256),
        turn_id: bounded(node.turn_id, 256),
        run_id: nullable(node.run_id, 256),
        status: bounded(node.status, 64),
        is_current: boolean_(node.is_current),
        mode: nullable(node.mode, 64),
        access: nullable(node.access, 64),
        baseline_source: nullable(node.baseline_source, 64),
      };
    }),
    source_run_id: nullable(executionValue.source_run_id, 256),
  };
  const preferenceValue = object_(value.user_preference);
  required(preferenceValue, ["source_message_id", "mode", "baseline_source", "working_tree_allowed"]);
  if (!Array.isArray(value.artifacts) || !Array.isArray(value.actions)) fail();
  const artifacts = value.artifacts.map(parseArtifactSummary);
  const actions = value.actions.map(item => parsePeerWorkspaceAction(item));
  let preparation: PeerWorkspacePreparationView | null = null;
  if (value.preparation !== null) {
    const node = object_(value.preparation);
    required(node, ["id", "segment_id", "phase", "revision", "run_id", "binding", "directory",
      "write_revision", "dirty", "baseline_source", "access", "active_action_id", "artifacts"]);
    if (!Array.isArray(node.artifacts)) fail();
    preparation = {
      id: bounded(node.id, 256),
      segment_id: bounded(node.segment_id, 256),
      phase: literal(node.phase, PREPARATION_PHASES, "peer workspace preparation 阶段无效"),
      revision: integer(node.revision, 1),
      run_id: nullable(node.run_id, 256),
      binding: nullableOpaque(node.binding),
      directory: bounded(node.directory, 512),
      write_revision: integer(node.write_revision),
      dirty: boolean_(node.dirty),
      baseline_source: nullable(node.baseline_source, 64),
      access: literal(node.access, ACCESS_LEVELS, "peer workspace preparation access 无效"),
      active_action_id: nullable(node.active_action_id, 256),
      artifacts: node.artifacts.map(parseArtifactSummary),
    };
    for (const action of actions) {
      if (action.preparation_id !== preparation.id) fail("peer workspace action 归属 preparation 不匹配");
    }
  } else if (actions.length) {
    fail("peer workspace review 无 preparation 时不应有 action");
  }
  return {
    selection,
    read_only_reason: value.read_only_reason === undefined ? null : nullable(value.read_only_reason, 128),
    preparation,
    delivery_id: deliveryId,
    source_message_id: nullable(value.source_message_id, 256),
    execution,
    capabilities,
    project_access: value.project_access === null
      ? null
      : literal(value.project_access, ACCESS_LEVELS, "peer workspace 项目访问级无效"),
    user_preference: {
      source_message_id: nullable(preferenceValue.source_message_id, 256),
      mode: nullable(preferenceValue.mode, 64),
      baseline_source: nullable(preferenceValue.baseline_source, 64),
      working_tree_allowed: boolean_(preferenceValue.working_tree_allowed),
    },
    artifacts,
    actions,
  };
}

/** 后端 subagents/workspace.py 的 FileChange：diff/content 为多行文本。 */
export interface PeerFileChange {
  path: string;
  kind: (typeof PATCH_CHANGE_KINDS)[number];
  base_sha256: string | null;
  result_sha256: string | null;
  size: number;
  binary: boolean;
  diff: string | null;
  diff_truncated: boolean;
  content: string | null;
}

function parseFileChange(raw: unknown): PeerFileChange {
  const value = object_(raw);
  required(value, ["path", "kind", "base_sha256", "result_sha256", "size", "binary", "diff", "diff_truncated", "content"]);
  return {
    path: bounded(value.path, 512),
    kind: literal(value.kind, PATCH_CHANGE_KINDS, "peer workspace 变更类别无效"),
    base_sha256: value.base_sha256 === null ? null : fingerprint(value.base_sha256),
    result_sha256: value.result_sha256 === null ? null : fingerprint(value.result_sha256),
    size: integer(value.size),
    binary: boolean_(value.binary),
    diff: nullableText(value.diff, 1048576),
    diff_truncated: boolean_(value.diff_truncated),
    content: nullableText(value.content, 4194304),
  };
}

/** 后端 WorkspacePatch：交付 diff 与其精确基线。 */
export interface PeerWorkspacePatch {
  mode: string;
  source_project_id: string;
  workspace_project_id: string;
  directory: string;
  input_version: number;
  baseline_fingerprint: string;
  changes: PeerFileChange[];
  truncated: boolean;
  created_at: number;
  fingerprint: string;
}

export function parsePeerWorkspacePatch(raw: unknown): PeerWorkspacePatch {
  const value = object_(raw);
  required(value, ["mode", "source_project_id", "workspace_project_id", "directory", "input_version",
    "baseline_fingerprint", "changes", "truncated", "created_at", "fingerprint"]);
  if (!Array.isArray(value.changes)) fail();
  return {
    mode: bounded(value.mode, 64),
    source_project_id: bounded(value.source_project_id, 36),
    workspace_project_id: bounded(value.workspace_project_id, 36),
    directory: bounded(value.directory, 512),
    input_version: integer(value.input_version, 1),
    baseline_fingerprint: fingerprint(value.baseline_fingerprint),
    changes: value.changes.map(parseFileChange),
    truncated: boolean_(value.truncated),
    created_at: momentNumber(value.created_at),
    fingerprint: fingerprint(value.fingerprint),
  };
}

/** 后端 IntegrationOutcome：conflicts 为空时后端 exclude_if 缺席。 */
export interface PeerIntegrationOutcome {
  state: (typeof INTEGRATION_STATES)[number];
  patch_fingerprint: string;
  applied: string[];
  skipped: string[];
  pending: string[];
  conflicts?: string[];
  code: string | null;
  post_fingerprint?: string;
}

export function parseIntegrationOutcome(raw: unknown): PeerIntegrationOutcome {
  const value = object_(raw);
  required(value, ["state", "patch_fingerprint", "applied", "skipped", "pending", "code"]);
  const outcome: PeerIntegrationOutcome = {
    state: literal(value.state, INTEGRATION_STATES, "peer workspace 集成结果状态无效"),
    patch_fingerprint: fingerprint(value.patch_fingerprint),
    applied: stringArray(value.applied, 4096),
    skipped: stringArray(value.skipped, 4096),
    pending: stringArray(value.pending, 4096),
    code: value.code === null ? null : bounded(value.code, 128),
  };
  if (value.post_fingerprint !== undefined && value.post_fingerprint !== null) outcome.post_fingerprint = fingerprint(value.post_fingerprint);
  if (value.conflicts !== undefined) outcome.conflicts = stringArray(value.conflicts, 4096);
  return outcome;
}

/** artifact 详情返回完整 PeerWorkspaceArtifact；exclude_if 的可空字段缺席。 */
export interface PeerWorkspaceArtifact {
  id: string;
  preparation_id: string;
  segment_id: string;
  source_run_id: string;
  write_revision: number;
  patch: PeerWorkspacePatch;
  recovery_baseline?: Record<string, unknown>;
  recovery_from_action_id?: string;
  recovery_kind?: (typeof RECOVERY_KINDS)[number];
  child_workspace?: Record<string, unknown>;
  child_task_id?: string;
}

export function parsePeerWorkspaceArtifactDetail(raw: unknown): PeerWorkspaceArtifact {
  const value = object_(raw);
  required(value, ["id", "preparation_id", "segment_id", "source_run_id", "write_revision", "patch"]);
  const artifact: PeerWorkspaceArtifact = {
    id: bounded(value.id, 256),
    preparation_id: bounded(value.preparation_id, 256),
    segment_id: bounded(value.segment_id, 256),
    source_run_id: bounded(value.source_run_id, 256),
    write_revision: integer(value.write_revision),
    patch: parsePeerWorkspacePatch(value.patch),
  };
  if (value.recovery_baseline !== undefined) artifact.recovery_baseline = opaque(value.recovery_baseline);
  if (value.recovery_from_action_id !== undefined) {
    artifact.recovery_from_action_id = bounded(value.recovery_from_action_id, 256);
  }
  if (value.recovery_kind !== undefined) {
    artifact.recovery_kind = literal(value.recovery_kind, RECOVERY_KINDS, "peer workspace artifact 恢复类别无效");
  }
  if (value.child_workspace !== undefined) artifact.child_workspace = opaque(value.child_workspace);
  if (value.child_task_id !== undefined) artifact.child_task_id = bounded(value.child_task_id, 256);
  if ((artifact.child_workspace === undefined) !== (artifact.child_task_id === undefined)) {
    fail("peer workspace artifact 子工作区绑定无效");
  }
  return artifact;
}

export interface ActionExpectation { artifactId?: string }

export function parsePeerWorkspaceAction(raw: unknown, expected: ActionExpectation = {}): PeerWorkspaceAction {
  const value = object_(raw);
  required(value, ["id", "preparation_id", "request", "state", "operation_session_id", "operation_turn_id",
    "operation_run_id", "outcome", "removed_files"]);
  const requestValue = object_(value.request);
  required(requestValue, ["request_key", "artifact_id", "kind", "expected_patch_fingerprint", "expected_write_revision"]);
  const action: PeerWorkspaceAction = {
    id: bounded(value.id, 256),
    preparation_id: bounded(value.preparation_id, 256),
    request: {
      request_key: bounded(requestValue.request_key, 128),
      artifact_id: bounded(requestValue.artifact_id, 256),
      kind: literal(requestValue.kind, ACTION_KINDS, "peer workspace action 类别无效"),
      expected_patch_fingerprint: fingerprint(requestValue.expected_patch_fingerprint),
      expected_write_revision: integer(requestValue.expected_write_revision),
    },
    state: literal(value.state, ACTION_STATES, "peer workspace action 状态无效"),
    operation_session_id: nullable(value.operation_session_id, 256),
    operation_turn_id: nullable(value.operation_turn_id, 256),
    operation_run_id: nullable(value.operation_run_id, 256),
    outcome: value.outcome === null ? null : parseIntegrationOutcome(value.outcome),
    removed_files: value.removed_files === null ? null : integer(value.removed_files),
  };
  if (expected.artifactId !== undefined && action.request.artifact_id !== expected.artifactId) {
    fail("peer workspace action 绑定 artifact 不匹配");
  }
  return action;
}

export interface PeerPublicFile {
  path: string;
  offset: number;
  size: number;
  eof: boolean;
  sha256: string;
  data: string;
  project_id: string;
  generation: number;
  may_change: boolean;
  stat_token?: number[];
}

function parsePeerPublicFile(raw: unknown): PeerPublicFile {
  const value = object_(raw);
  required(value, ["path", "offset", "size", "eof", "sha256", "data", "project_id", "generation", "may_change"]);
  if (typeof value.data !== "string" || !/^(?:[A-Za-z0-9+/]{4})*(?:[A-Za-z0-9+/]{2}==|[A-Za-z0-9+/]{3}=)?$/.test(value.data)) fail("peer workspace 文件编码无效");
  const file: PeerPublicFile = {
    path: bounded(value.path, 4096), offset: integer(value.offset), size: integer(value.size),
    eof: boolean_(value.eof), sha256: fingerprint(value.sha256), data: value.data,
    project_id: bounded(value.project_id, 256), generation: integer(value.generation),
    may_change: boolean_(value.may_change),
  };
  if (value.stat_token !== undefined) {
    if (!Array.isArray(value.stat_token) || value.stat_token.length !== 5
      || value.stat_token.some((item, index) => typeof item !== "number" || !Number.isFinite(item) || !Number.isInteger(item) || index < 3 && item < 0)) fail("peer workspace 文件状态无效");
    file.stat_token = [...value.stat_token] as number[];
  }
  return file;
}

/** Public artifact file pages omit the host's optional stat token. */
export interface PeerWorkspaceFilePage {
  artifact_id: string;
  path: string;
  side: PeerFileSide;
  write_revision: number;
  patch_fingerprint: string;
  file: PeerPublicFile | null;
}

export interface FilePageExpectation { artifactId: string; path: string; side: PeerFileSide }

export function parsePeerWorkspaceFilePage(raw: unknown, expected: FilePageExpectation): PeerWorkspaceFilePage {
  const value = object_(raw);
  required(value, ["artifact_id", "path", "side", "write_revision", "patch_fingerprint", "file"]);
  const page: PeerWorkspaceFilePage = {
    artifact_id: bounded(value.artifact_id, 256),
    path: bounded(value.path, 512),
    side: literal(value.side, FILE_SIDES, "peer workspace 文件侧别无效"),
    write_revision: integer(value.write_revision),
    patch_fingerprint: fingerprint(value.patch_fingerprint),
    file: value.file === null ? null : parsePeerPublicFile(value.file),
  };
  if (page.artifact_id !== expected.artifactId || page.path !== expected.path || page.side !== expected.side) {
    fail("peer workspace 文件页身份不匹配");
  }
  return page;
}
