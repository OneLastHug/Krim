import { object, RequestError } from "../api";

export type GatewayProtocol = "chat_completions" | "responses" | "anthropic";
export type GatewayThinking = "omit" | "enabled" | "disabled";
export type SubagentModelMode = "host" | "follow_parent" | "custom";
export interface Gateway { id: string; name: string; baseUrl: string; protocol: GatewayProtocol; keySet: boolean; apiKeyEnv?: string | null }
export interface GatewayModelLevel { id: string; label: string; effort: string; thinking: GatewayThinking }
export interface GatewayModel {
  id: string;
  gatewayId: string;
  modelId: string;
  displayName: string;
  levels: GatewayModelLevel[];
  vision?: boolean;
  maxOutputTokens?: number | null;
  contextWindowTokens?: number | null;
  compactionTriggerTokens?: number | null;
}
export interface GatewayDiscoveryDraft { gatewayId?: string; baseUrl: string; protocol: GatewayProtocol; apiKeyEnv?: string | null; keyDraft?: string | null }
export interface GatewayTestDraft extends GatewayDiscoveryDraft { modelId?: string | null }
export interface GatewayTestResult { ok: boolean; protocol: GatewayProtocol; model_id: string | null; models_count: number | null; latency_ms: number }
export interface GatewaySelection { modelId: string | null; levelId: string | null }
export interface WireSelection { gateway_id: string; model_id: string; reasoning_level: string | null }
export interface GatewayDocument { revision: number; gateways: Gateway[]; models: GatewayModel[]; selection: GatewaySelection; subagentMode: SubagentModelMode; subagentSelection: GatewaySelection }
export interface SessionModelSelection { session_id: string; revision: number; model_selection: WireSelection | null; configuration_revision: number | null; model: string | null; reasoning_effort: string | null; thinking: string | null }
export const modelKey = (gatewayId: string, modelId: string) => `${gatewayId}/${modelId}`;
export const EMPTY_SELECTION: GatewaySelection = { modelId: null, levelId: null };
const string = (value: unknown): string => { if (typeof value !== "string") throw new Error("模型配置响应无效"); return value; };
const nullableString = (value: unknown): string | null => value === null || value === undefined ? null : string(value);
const revision = (value: unknown): number => { if (typeof value !== "number" || !Number.isSafeInteger(value) || value < 0) throw new Error("模型配置版本无效"); return value; };
export function parseWireSelection(value: unknown): WireSelection | null {
  if (value === null || value === undefined) return null;
  const v = object(value);
  return { gateway_id: string(v.gateway_id), model_id: string(v.model_id), reasoning_level: nullableString(v.reasoning_level) };
}
export function toWireSelection(selection: GatewaySelection, models: readonly GatewayModel[]): WireSelection | null {
  if (!selection.modelId) return null;
  const model = models.find(m => m.id === selection.modelId);
  if (!model) throw new Error("所选模型已移除，请重新选择。");
  if (selection.levelId && !model.levels.some(l => l.id === selection.levelId)) throw new Error("所选推理档位已移除，请重新选择。");
  return { gateway_id: model.gatewayId, model_id: model.modelId, reasoning_level: selection.levelId };
}
export function parseGatewayDocument(raw: unknown): GatewayDocument {
  const v = object(raw);
  if (!Array.isArray(v.gateways)) throw new Error("模型配置响应无效");
  const models: GatewayModel[] = [];
  const gateways = v.gateways.map(rawGateway => {
    const g = object(rawGateway);
    if (!["chat_completions", "responses", "anthropic"].includes(String(g.wire_api)) || typeof g.api_key_set !== "boolean" || !Array.isArray(g.models)) throw new Error("供应商响应无效");
    const id = string(g.gateway_id);
    for (const rawModel of g.models) {
      const m = object(rawModel), wireId = string(m.id);
      const levels = Object.entries(object(m.reasoning_levels ?? {})).map(([levelId, rawLevel]) => {
        const l = object(rawLevel);
        if (l.thinking !== null && l.thinking !== undefined && l.thinking !== "enabled" && l.thinking !== "disabled") throw new Error("推理配置响应无效");
        return { id: levelId, label: nullableString(l.display_name) || levelId, effort: nullableString(l.effort) || "", thinking: l.thinking == null ? "omit" as const : l.thinking };
      });
      if (
        typeof m.allow_images !== "boolean"
        || m.max_output_tokens != null && (typeof m.max_output_tokens !== "number" || !Number.isSafeInteger(m.max_output_tokens) || m.max_output_tokens < 1)
        || m.context_window_tokens != null && (typeof m.context_window_tokens !== "number" || !Number.isSafeInteger(m.context_window_tokens) || m.context_window_tokens < 1024)
        || m.compaction_trigger_tokens != null && (typeof m.compaction_trigger_tokens !== "number" || !Number.isSafeInteger(m.compaction_trigger_tokens) || m.compaction_trigger_tokens < 512)
      ) throw new Error("模型能力响应无效");
      models.push({
        id: modelKey(id, wireId),
        gatewayId: id,
        modelId: wireId,
        displayName: string(m.display_name),
        levels,
        vision: m.allow_images,
        maxOutputTokens: m.max_output_tokens ?? null,
        contextWindowTokens: (m.context_window_tokens as number | null | undefined) ?? null,
        compactionTriggerTokens: (m.compaction_trigger_tokens as number | null | undefined) ?? null,
      } as GatewayModel);
    }
    return { id, name: string(g.name), baseUrl: string(g.base_url), protocol: g.wire_api as GatewayProtocol, keySet: g.api_key_set, apiKeyEnv: nullableString(g.api_key_env) };
  });
  const wire = parseWireSelection(v.default_selection);
  const selection = wire ? { modelId: modelKey(wire.gateway_id, wire.model_id), levelId: wire.reasoning_level } : { ...EMPTY_SELECTION };
  toWireSelection(selection, models);
  const rawSubagentMode = v.subagent_mode === undefined || v.subagent_mode === null ? "host" : String(v.subagent_mode);
  if (rawSubagentMode !== "host" && rawSubagentMode !== "follow_parent" && rawSubagentMode !== "custom") throw new Error("子代理模型模式响应无效");
  const subagentWire = parseWireSelection(v.subagent_selection);
  const subagentSelection = subagentWire ? { modelId: modelKey(subagentWire.gateway_id, subagentWire.model_id), levelId: subagentWire.reasoning_level } : { ...EMPTY_SELECTION };
  if (rawSubagentMode === "custom") {
    if (!subagentSelection.modelId) throw new Error("子代理模型配置响应无效");
    toWireSelection(subagentSelection, models);
  }
  return { revision: revision(v.revision), gateways, models, selection, subagentMode: rawSubagentMode, subagentSelection: rawSubagentMode === "custom" ? subagentSelection : { ...EMPTY_SELECTION } };
}
export function parseDiscoveredModels(raw: unknown): GatewayModel[] {
  const value = object(raw);
  if (!Array.isArray(value.models) || value.models.length > 2000) throw new Error("端点模型列表响应无效。");
  // Reuse the saved-model contract; discovery never changes the current document.
  const parsed = parseGatewayDocument({ revision: 0, gateways: [{ gateway_id: "discovery", name: "discovery", base_url: "", wire_api: "chat_completions", api_key_set: false, models: value.models }], default_selection: null });
  const seen = new Set<string>();
  return parsed.models.filter(model => {
    if (!/^[A-Za-z0-9][A-Za-z0-9._:/-]{0,127}$/.test(model.modelId) || !model.displayName || model.displayName.length > 128) throw new Error("端点模型列表响应无效。");
    if (seen.has(model.modelId)) return false;
    seen.add(model.modelId);
    return true;
  });
}
export function gatewayDiscoveryBody(draft: GatewayDiscoveryDraft, expectedRevision: number) {
  return {
    base_url: draft.baseUrl.trim(), wire_api: draft.protocol, expected_revision: expectedRevision,
    ...(draft.gatewayId ? { gateway_id: draft.gatewayId } : {}),
    api_key_env: draft.keyDraft !== undefined ? null : draft.apiKeyEnv ?? null,
    ...(typeof draft.keyDraft === "string" && draft.keyDraft ? { api_key: draft.keyDraft } : {}),
    ...(draft.keyDraft === null ? { clear_api_key: true } : {}),
  };
}
export function gatewayTestBody(draft: GatewayTestDraft, expectedRevision: number) {
  const modelId = draft.modelId?.trim();
  return {
    ...gatewayDiscoveryBody(draft, expectedRevision),
    ...(modelId ? { model_id: modelId } : {}),
  };
}
export function parseGatewayTestResult(raw: unknown): GatewayTestResult {
  const v = object(raw);
  if (typeof v.ok !== "boolean" || !["chat_completions", "responses", "anthropic"].includes(String(v.protocol)) || typeof v.latency_ms !== "number") {
    throw new Error("连接测试响应无效。");
  }
  return {
    ok: v.ok,
    protocol: v.protocol as GatewayProtocol,
    model_id: nullableString(v.model_id),
    models_count: typeof v.models_count === "number" ? v.models_count : null,
    latency_ms: v.latency_ms,
  };
}
export function gatewayTestError(error: unknown): string {
  if (error instanceof RequestError) {
    const messages: Record<string, string> = {
      provider_auth: "鉴权失败，请检查 API Key 是否正确或已过期。",
      provider_auth_error: "鉴权失败，请检查 API Key 是否正确或已过期。",
      provider_model_not_found: "测试模型不存在或当前端点不支持该模型 ID。",
      provider_rate_limited: "端点触发速率限制（HTTP 429），请稍后重试。",
      provider_quota_exceeded: "账户余额或配额不足（HTTP 402）。",
      provider_invalid_request: "端点拒绝了请求参数，请检查所选协议与模型 ID。",
      provider_upstream_unavailable: "上游模型服务暂时不可用（5xx），请稍后重试。",
      provider_models_unsupported: "端点未开放 /models，请先添加一个模型 ID 再测试连接。",
      provider_timeout: "连接超时，请检查 API 地址和网络连通性。",
      provider_network: "无法连接到端点，请检查 API 地址和服务器网络。",
      provider_redirect: "端点返回重定向，请填写最终 API 基础地址。",
    };
    return messages[error.code] ?? gatewayDiscoveryError(error);
  }
  return error instanceof Error ? error.message : "连接测试失败，请检查网络后重试。";
}
export function gatewayDiscoveryError(error: unknown): string {
  if (error instanceof RequestError) {
    const messages: Record<string, string> = {
      provider_auth: "端点拒绝了密钥，请检查 API Key 或服务器环境变量。",
      provider_models_unsupported: "此端点未开放模型列表（/models），请手动添加模型 ID。",
      provider_http_error: "端点获取模型失败，请检查 API 地址与服务状态后重试。",
      provider_timeout: "获取模型超时，请检查端点连接后重试。",
      provider_network: "无法连接模型端点，请检查 API 地址和服务器网络。",
      provider_protocol: "端点返回的模型列表格式无效，可手动添加模型。",
      provider_response_limit: "端点模型列表超过大小限制，请手动添加所需模型。",
      provider_config: "接入配置不可用，请检查地址、密钥或环境变量引用。",
      secret_vault_unconfigured: "服务端未配置密钥保险库，无法安全保存或使用 API Key。请联系管理员启用后重试。",
      secret_vault_unavailable: "服务端密钥保险库不可用，无法加密或解密 API Key。请联系管理员检查主密钥和加密组件。",
      not_found: "供应商已被移除，请重新读取配置。",
      invalid_input: "请检查 API 基础地址、协议和密钥设置。",
    };
    return messages[error.code] ?? (error.status >= 500 ? "获取模型失败，请稍后重试或手动添加。" : gatewayError(error));
  }
  const localMessages = ["请等待配置读取完成。", "上次保存结果尚未确认，请重新读取配置后核对。", "账号已切换，请重新获取模型。", "当前账号没有获取端点模型的权限。"];
  return error instanceof Error && (localMessages.includes(error.message) || /模型列表响应无效/.test(error.message)) ? error.message : "无法获取模型，请检查网络后重试。";
}
export function parseSessionModelSelection(raw: unknown): SessionModelSelection {
  const v = object(raw);
  return { session_id: string(v.session_id), revision: revision(v.revision), model_selection: parseWireSelection(v.model_selection), configuration_revision: v.configuration_revision == null ? null : revision(v.configuration_revision), model: nullableString(v.model), reasoning_effort: nullableString(v.reasoning_effort), thinking: nullableString(v.thinking) };
}
export function gatewayUpdate(document: GatewayDocument, requestKey: string, credential?: { id: string; value?: string | null }) {
  return {
    expected_revision: document.revision, request_key: requestKey,
    gateways: document.gateways.map(g => ({
      gateway_id: g.id, name: g.name, base_url: g.baseUrl, wire_api: g.protocol,
      api_key_env: credential?.id === g.id && credential.value !== undefined ? null : g.apiKeyEnv ?? null,
      ...(credential?.id === g.id && typeof credential.value === "string" && credential.value ? { api_key: credential.value } : {}),
      ...(credential?.id === g.id && credential.value === null ? { clear_api_key: true } : {}),
      models: document.models.filter(m => m.gatewayId === g.id).map(m => ({
        id: m.modelId,
        display_name: m.displayName,
        allow_images: m.vision ?? false,
        max_output_tokens: m.maxOutputTokens ?? null,
        ...(m.contextWindowTokens != null ? { context_window_tokens: m.contextWindowTokens } : {}),
        ...(m.compactionTriggerTokens != null ? { compaction_trigger_tokens: m.compactionTriggerTokens } : {}),
        reasoning_levels: Object.fromEntries(m.levels.map(l => [l.id, { display_name: l.label, effort: l.effort || null, thinking: l.thinking === "omit" ? null : l.thinking }])),
      })),
    })),
    default_selection: toWireSelection(document.selection, document.models),
    subagent_mode: document.subagentMode,
    subagent_selection: document.subagentMode === "custom" ? toWireSelection(document.subagentSelection, document.models) : null,
  };
}
export function gatewayError(error: unknown): string {
  if (!(error instanceof RequestError)) return error instanceof Error && !/fetch|network|load|json/i.test(error.message) ? error.message : "无法确认保存结果，请重新读取配置后核对。";
  const copy: Record<string, string> = {
    revision_conflict: "配置已被其他操作更新，请重新读取后再保存。", session_busy: "会话仍在运行或排队，完成后才能切换模型。", session_closed: "会话已关闭，无法切换模型。", permission_denied: "当前账号没有修改权限。", unauthorized: "登录已失效，请重新登录。", provider_config: "模型接入配置不可用。请检查 API 地址、协议、密钥或服务器环境变量引用。", provider_not_configured: "尚未配置可用模型，请先添加供应商与模型。", target_binding_changed: "会话运行配置已变化，请重新读取会话。", invalid_input: "配置无效，请检查地址、模型 ID 和推理参数。", key_conflict: "请求标识冲突，请重新读取配置。", facts_corrupt: "保存的模型配置无法读取，请检查服务端数据。",
    secret_vault_unconfigured: "服务端未配置密钥保险库，无法安全保存或使用 API Key。请联系管理员启用后重试。",
    secret_vault_unavailable: "服务端密钥保险库不可用，无法加密或解密 API Key。请联系管理员检查主密钥和加密组件。",
  };
  return copy[error.code] ?? (error.status >= 500 ? "服务暂不可用，无法确认保存结果，请重新读取后核对。" : "操作未完成，请重新读取配置后重试。");
}
