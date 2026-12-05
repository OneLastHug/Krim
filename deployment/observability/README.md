# Krim × Langfuse v3 本地可观测性接入指南

本目录提供与 Krim OTLP/HTTP 导出器配套的 **Langfuse v3** 本地自托管部署样例。

## 1. 启动本地 Langfuse v3

```bash
docker compose -f deployment/observability/docker-compose.langfuse-v3.yml up -d
```

启动后访问 `http://127.0.0.1:3000`，创建账号与项目，在 **Project Settings → API Keys** 中生成一对 `Public Key`（`pk-lf-...`）与 `Secret Key`（`sk-lf-...`），同时记录浏览器 URL 中的 `project_id`。

## 2. 配置 `krim.yaml`

在 `krim.yaml` 中加入 `observability` 配置（密钥必须通过显式 `{env: ...}` 引用）：

```yaml
observability:
  pricing:
    version: "local-2026-12"
    models:
      "claude-sonnet-*":
        input_per_1m: 3.0
        cached_input_per_1m: 0.3
        output_per_1m: 15.0
      "gpt-5*":
        input_per_1m: 2.5
        cached_input_per_1m: 0.25
        output_per_1m: 10.0
  langfuse:
    enabled: true
    endpoint: "http://127.0.0.1:3000/api/public/otel/v1/traces"
    public_key:
      env: "KRIM_LANGFUSE_PUBLIC_KEY"
    secret_key:
      env: "KRIM_LANGFUSE_SECRET_KEY"
    project_id: "your-langfuse-project-id"
    redaction_level: "metadata_only"   # metadata_only | redacted_io | full_debug
```

导出环境变量并启动 Krim：

```bash
export KRIM_LANGFUSE_PUBLIC_KEY="pk-lf-..."
export KRIM_LANGFUSE_SECRET_KEY="sk-lf-..."
uv run --frozen python -m krim_agent serve --config krim.yaml
```

## 3. 查看 4 层 Trace 树、聚合指标与导出

- **单会话 4 层因果 Trace 树（含 Goal 续跑与多 Agent 子树）**：
  `GET /v2/workspaces/{workspace_id}/sessions/{session_id}/trace-tree`
- **一键将整棵会话 Trace 树导出到 Langfuse v3**：
  `POST /v2/workspaces/{workspace_id}/sessions/{session_id}/trace-tree/export`
- **工作区诊断与按模型成本/成功率聚合**：
  `GET /v2/workspaces/{workspace_id}/observations/analytics?limit=50`
