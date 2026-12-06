import { expect, test } from "vitest";
import { RequestError } from "../src/api";
import { gatewayDiscoveryError, gatewayError } from "../src/lib/model-gateways";
import { chatReason, runReason } from "../src/lib/copy";

test.each([
  ["secret_vault_unconfigured", "未配置密钥保险库"],
  ["secret_vault_unavailable", "密钥保险库不可用"],
])("%s 明确说明服务端原因和管理员处理方式", (code, explanation) => {
  const error = new RequestError(503, code);
  for (const message of [gatewayError(error), gatewayDiscoveryError(error)]) {
    expect(message).toContain("服务端");
    expect(message).toContain(explanation);
    expect(message).toContain("管理员");
    expect(message).not.toContain("检查 API 地址");
  }
  expect(chatReason(error)).toContain(explanation);
  expect(runReason(code)).toContain(explanation);
});

test("普通供应商配置错误不再混入保险库提示", () => {
  const message = gatewayError(new RequestError(422, "provider_config"));
  expect(message).toContain("API 地址");
  expect(message).not.toContain("保险库");
});
