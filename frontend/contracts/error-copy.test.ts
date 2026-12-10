import { expect, test } from "vitest";
import { RequestError } from "../src/api";
import { chatReason, reason, runReason } from "../src/lib/copy";

for (const [code, text] of [
  ["provider_protocol", "模型响应无效"],
  ["provider_incomplete_stream", "模型响应未完成"],
  ["provider_tool_arguments", "工具参数无效"],
  ["tool_error", "工具执行失败"],
  ["invalid_output", "工具返回的结果格式无效"],
  ["tool_limit", "工具调用次数达到本轮上限"],
  ["step_limit", "模型步骤达到本轮上限"],
] as const) {
  test(`${code} 在聊天终态、请求错误和运行结果中使用相同原因`, () => {
    expect(chatReason({ code })).toBe(text);
    expect(chatReason(new RequestError(502, code))).toBe(text);
    expect(runReason(code)).toBe(text);
  });
}

test("细粒度模型与环境错误码提供明确分类提示", () => {
  expect(reason(new RequestError(401, "provider_auth_error"))).toContain("401/403");
  expect(reason(new RequestError(429, "provider_rate_limited"))).toContain("限流");
  expect(reason(new RequestError(402, "provider_quota_exceeded"))).toContain("余额");
  expect(reason(new RequestError(400, "provider_context_length"))).toContain("上下文");
  expect(reason(new RequestError(404, "provider_model_not_found"))).toContain("404");
  expect(reason(new RequestError(503, "provider_upstream_unavailable"))).toContain("5xx");
  expect(reason(new RequestError(400, "provider_invalid_request"))).toContain("400");
  expect(runReason("execution_error")).toContain("内部执行异常");
  expect(runReason("self_wait")).toContain("资源锁");
  expect(chatReason(new RequestError(409, "environment_project_required"))).toContain("绑定一个项目");
  expect(chatReason(new RequestError(409, "environment_project_not_ready"))).toContain("准备环境");
  expect(chatReason(new RequestError(410, "preview_inactive"))).toContain("预览已停止");
});

test("真实读取故障与未知代码附带明确诊断码", () => {
  expect(chatReason(new Error("network failure"))).toBe("读取失败，请刷新");
  expect(chatReason({ code: "unrecognized_failure" })).toBe("读取失败，请刷新（错误码：unrecognized_failure）");
  expect(runReason("unrecognized_failure")).toBe("执行未完成（错误码：unrecognized_failure）");
  expect(reason(new RequestError(409, "future_code", { detail: "自定义后端说明" }))).toBe("自定义后端说明");
  expect(chatReason({ code: "storage_unavailable" })).toBe("暂时无法读取记录，请刷新");
  expect(chatReason({ code: "provider_http_error" })).toBe("模型请求失败，可查看详情");
});
