// peer workspace 控制面请求：路径与DTO严格对齐后端 api/collaboration.py 的
// workspace 路由（前缀 /v2/workspaces/{workspace_id}/collaboration）。全部经
// 统一 request 入口；写操作发送前本地校验（fail closed），权限判定完全交给
// 服务端（403 原样冒泡），客户端不自造 mode、权限或来源。
import { request } from "../api";
import {
  ACCESS_LEVELS,
  ACTION_KINDS,
  BASELINE_SOURCES,
  FILE_SIDES,
  SUGGESTED_MODES,
  WORKSPACE_MODES,
  parsePeerWorkspaceAction,
  parsePeerWorkspaceArtifactDetail,
  parsePeerWorkspaceFilePage,
  parsePeerWorkspaceReview,
  parsePeerWorkspaceSelection,
  type PeerFileSide,
  type PeerWorkspaceAction,
  type PeerWorkspaceActionBody,
  type PeerWorkspaceArtifact,
  type PeerWorkspaceCollectBody,
  type PeerWorkspaceFilePage,
  type PeerWorkspaceReview,
  type PeerWorkspaceSelection,
  type PeerWorkspaceSelectionBody,
} from "./peer-workspace-contracts";

const KEY_PATTERN = /^[A-Za-z0-9_.:-]+$/;
const FINGERPRINT_PATTERN = /^[0-9a-f]{64}$/;

function invalid(message = "peer workspace 请求无效"): never { throw new Error(message); }

function pathId(value: string, max: number): string {
  if (typeof value !== "string" || !value || value.length > max) invalid();
  return encodeURIComponent(value);
}

function collaborationBase(workspaceId: string, conversationId: string): string {
  if (!workspaceId) invalid();
  return "/v2/workspaces/" + pathId(workspaceId, 64)
    + "/collaboration/conversations/" + pathId(conversationId, 64);
}

function requestKey(value: string): string {
  if (typeof value !== "string" || !KEY_PATTERN.test(value) || value.length > 128) {
    invalid("peer workspace request_key 无效");
  }
  return value;
}

function revision(value: number, min: number): number {
  if (typeof value !== "number" || !Number.isSafeInteger(value) || value < min) {
    invalid("peer workspace 期望版本无效");
  }
  return value;
}

export async function readPeerWorkspaceReview(
  apiKey: string,
  workspaceId: string,
  conversationId: string,
  agentId: string,
  deliveryId?: string,
  signal?: AbortSignal,
): Promise<PeerWorkspaceReview> {
  const path = collaborationBase(workspaceId, conversationId)
    + "/agents/" + pathId(agentId, 128) + "/workspace-review";
  const suffix = deliveryId === undefined ? "" : "?delivery_id=" + pathId(deliveryId, 256);
  return parsePeerWorkspaceReview(await request(path + suffix, apiKey, undefined, signal), {
    conversationId, agentId, deliveryId: deliveryId ?? null,
  });
}

export async function readPeerWorkspaceArtifact(
  apiKey: string,
  workspaceId: string,
  conversationId: string,
  deliveryId: string,
  artifactId: string,
  signal?: AbortSignal,
): Promise<PeerWorkspaceArtifact> {
  const path = collaborationBase(workspaceId, conversationId) + "/executions/" + pathId(deliveryId, 256)
    + "/workspace/artifacts/" + pathId(artifactId, 256);
  return parsePeerWorkspaceArtifactDetail(await request(path, apiKey, undefined, signal));
}

export async function readPeerWorkspaceFile(
  apiKey: string,
  workspaceId: string,
  conversationId: string,
  deliveryId: string,
  artifactId: string,
  path: string,
  side: PeerFileSide,
  offset = 0,
  signal?: AbortSignal,
): Promise<PeerWorkspaceFilePage> {
  if (!FILE_SIDES.includes(side)) invalid("peer workspace 文件侧别无效");
  if (typeof path !== "string" || !path || path.length > 512) invalid("peer workspace 文件路径无效");
  revision(offset, 0);
  const target = collaborationBase(workspaceId, conversationId) + "/executions/" + pathId(deliveryId, 256)
    + "/workspace/artifacts/" + pathId(artifactId, 256)
    + "/file?path=" + encodeURIComponent(path) + "&side=" + side + "&offset=" + String(offset);
  return parsePeerWorkspaceFilePage(await request(target, apiKey, undefined, signal), {
    artifactId, path, side,
  });
}

export async function selectPeerWorkspace(
  apiKey: string,
  workspaceId: string,
  conversationId: string,
  agentId: string,
  body: PeerWorkspaceSelectionBody,
): Promise<PeerWorkspaceSelection> {
  if (typeof body !== "object" || body === null) invalid("peer workspace 选择请求体无效");
  requestKey(body.request_key);
  revision(body.expected_revision, 0);
  if (!WORKSPACE_MODES.includes(body.mode)) invalid("peer workspace 选择 mode 无效");
  if (body.suggested_mode !== undefined && !SUGGESTED_MODES.includes(body.suggested_mode)) {
    invalid("peer workspace 选择 suggested_mode 无效");
  }
  if (body.stable_input !== undefined && typeof body.stable_input !== "boolean") {
    invalid("peer workspace 选择 stable_input 无效");
  }
  if (body.access !== undefined && !ACCESS_LEVELS.includes(body.access)) {
    invalid("peer workspace 选择 access 无效");
  }
  if (typeof body.reason !== "string" || !body.reason || body.reason.length > 2048) {
    invalid("peer workspace 选择理由无效");
  }
  if (body.baseline_source !== undefined && body.baseline_source !== null
    && !BASELINE_SOURCES.includes(body.baseline_source)) {
    invalid("peer workspace 基线来源无效");
  }
  if (body.source_message_id !== undefined && body.source_message_id !== null
    && (typeof body.source_message_id !== "string" || !body.source_message_id
      || body.source_message_id.length > 256)) {
    invalid("peer workspace 来源消息无效");
  }
  const path = collaborationBase(workspaceId, conversationId)
    + "/agents/" + pathId(agentId, 128) + "/workspace";
  return parsePeerWorkspaceSelection(await request(path, apiKey, body, undefined, "PUT"), { conversationId, agentId });
}

export async function collectPeerWorkspace(
  apiKey: string,
  workspaceId: string,
  conversationId: string,
  deliveryId: string,
  body: PeerWorkspaceCollectBody,
): Promise<PeerWorkspaceArtifact> {
  if (typeof body !== "object" || body === null) invalid("peer workspace collect 请求体无效");
  requestKey(body.request_key);
  revision(body.expected_preparation_revision, 1);
  const path = collaborationBase(workspaceId, conversationId) + "/executions/" + pathId(deliveryId, 256)
    + "/workspace/collect";
  return parsePeerWorkspaceArtifactDetail(await request(path, apiKey, body));
}

export async function requestPeerWorkspaceAction(
  apiKey: string,
  workspaceId: string,
  conversationId: string,
  deliveryId: string,
  kind: (typeof ACTION_KINDS)[number],
  body: PeerWorkspaceActionBody,
): Promise<PeerWorkspaceAction> {
  if (!ACTION_KINDS.includes(kind)) invalid("peer workspace action 类别无效");
  if (typeof body !== "object" || body === null) invalid("peer workspace action 请求体无效");
  requestKey(body.request_key);
  if (typeof body.artifact_id !== "string" || !body.artifact_id || body.artifact_id.length > 256) {
    invalid("peer workspace action artifact 无效");
  }
  if (typeof body.expected_patch_fingerprint !== "string"
    || !FINGERPRINT_PATTERN.test(body.expected_patch_fingerprint)) {
    invalid("peer workspace patch 指纹无效");
  }
  revision(body.expected_write_revision, 0);
  const path = collaborationBase(workspaceId, conversationId) + "/executions/" + pathId(deliveryId, 256)
    + "/workspace/" + kind;
  return parsePeerWorkspaceAction(await request(path, apiKey, body), { artifactId: body.artifact_id });
}

export async function readPeerWorkspaceAction(
  apiKey: string,
  workspaceId: string,
  conversationId: string,
  actionId: string,
  signal?: AbortSignal,
): Promise<PeerWorkspaceAction> {
  const path = collaborationBase(workspaceId, conversationId)
    + "/workspace-actions/" + pathId(actionId, 256);
  return parsePeerWorkspaceAction(await request(path, apiKey, undefined, signal));
}
