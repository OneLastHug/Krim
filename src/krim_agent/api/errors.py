"""Unified, sanitized API error catalog and response formatters.

Maps every stable ``ServiceError`` code in ``krim_agent.contracts.ERROR_CODES`` to a
structured category, retryability flag, human-readable Chinese message, and actionable
hint — without ever leaking secrets, raw upstream bodies, or user input values.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any, Literal

from fastapi.exceptions import RequestValidationError
from pydantic import JsonValue

from krim_agent.contracts import ERROR_CODES, ServiceError

ErrorCategory = Literal["auth", "model", "environment", "tool", "input", "system"]

_SAFE_FIELD_SEGMENT = re.compile(r"^[A-Za-z0-9_.-]{1,64}$")
_SAFE_ERR_TYPE = re.compile(r"^[A-Za-z0-9_.-]{1,64}$")


@dataclass(frozen=True)
class ErrorDescriptor:
    category: ErrorCategory
    retryable: bool
    message: str
    hint: str


_DEFAULT_DESCRIPTOR = ErrorDescriptor(
    category="system",
    retryable=False,
    message="内部执行异常，本次操作未能完成",
    hint="请稍后重试；若反复出现，请查看服务端日志或错误码定位原因",
)

# Every code in krim_agent.contracts.ERROR_CODES must have an explicit entry here.
ERROR_CATALOG: dict[str, ErrorDescriptor] = {
    # --- auth: 认证、账号与权限 ---
    "unauthorized": ErrorDescriptor(
        "auth", False, "未提供有效访问密钥或密钥已失效", "请重新连接有效的访问密钥"
    ),
    "permission_denied": ErrorDescriptor(
        "auth", False, "当前账号无权执行此操作", "请确认工作区/项目权限或联系管理员授权"
    ),
    "origin_denied": ErrorDescriptor(
        "auth", False, "请求来源（Origin）未被允许", "请通过受信任的控制面域名访问"
    ),
    "local_only": ErrorDescriptor(
        "auth", False, "此接口仅允许本机回环地址访问", "请在本机环境中调用该接口"
    ),
    "access_policy_invalid": ErrorDescriptor(
        "auth", False, "访问策略配置无效", "请检查服务端的访问控制策略配置"
    ),
    "account_management_unavailable": ErrorDescriptor(
        "auth", False, "当前运行模式未启用托管账号管理", "请在配置中启用 managed 身份模式"
    ),
    "accounts_not_initialized": ErrorDescriptor(
        "auth", False, "账号系统尚未初始化", "请先完成管理员账号初始化后再操作"
    ),
    "identity_mode_conflict": ErrorDescriptor(
        "auth", False, "身份模式配置与现有数据库冲突", "请核对配置的 identity_mode 与数据库状态"
    ),
    "secret_vault_unconfigured": ErrorDescriptor(
        "auth", False, "服务端未配置密钥保险库", "请在服务端配置密钥保险库文件后重试"
    ),
    "secret_vault_unavailable": ErrorDescriptor(
        "auth", True, "服务端密钥保险库暂时不可用", "请检查保险库文件权限与状态后重试"
    ),
    "project_readonly": ErrorDescriptor(
        "auth",
        False,
        "当前项目为只读权限，禁止修改文件或执行写入命令",
        "如需修改代码，请切换或授予项目写权限",
    ),
    # --- model: 模型与上游网关 ---
    "provider_not_configured": ErrorDescriptor(
        "model", False, "尚未配置可用的模型供应商", "请在配置文件或模型网关设置中添加有效模型"
    ),
    "provider_config": ErrorDescriptor(
        "model", False, "模型连接配置无效", "请检查模型地址（Base URL）、模型名及协议配置"
    ),
    "provider_auth": ErrorDescriptor(
        "model", False, "模型供应商认证失败", "请检查模型 API 密钥是否正确且未过期"
    ),
    "provider_auth_error": ErrorDescriptor(
        "model",
        False,
        "模型 API 密钥无效或无访问权限（HTTP 401/403）",
        "请核对模型密钥及账户权限设置",
    ),
    "provider_rate_limited": ErrorDescriptor(
        "model", True, "模型接口触发速率限制（HTTP 429）", "请稍等片刻后重试，或切换备用模型路由"
    ),
    "provider_quota_exceeded": ErrorDescriptor(
        "model", False, "模型账户余额或配额不足", "请检查模型供应商账户余额或更换可用密钥"
    ),
    "provider_context_length": ErrorDescriptor(
        "model",
        False,
        "对话上下文超出模型最大长度限制",
        "请点击整理上下文（Compact）或新建对话继续",
    ),
    "provider_model_not_found": ErrorDescriptor(
        "model",
        False,
        "配置的模型名称不存在或当前端点不支持（HTTP 404）",
        "请核对模型名称拼写及供应商模型列表",
    ),
    "provider_upstream_unavailable": ErrorDescriptor(
        "model", True, "上游模型服务暂时不可用或网关异常（5xx）", "属于上游瞬态故障，请稍后重试"
    ),
    "provider_invalid_request": ErrorDescriptor(
        "model",
        False,
        "模型接口拒绝了本次请求参数（HTTP 400）",
        "请检查模型兼容协议、推理参数或工具声明配置",
    ),
    "provider_http_error": ErrorDescriptor(
        "model",
        True,
        "上游模型接口返回 HTTP 错误",
        "请稍后重试，或查看服务端日志中的状态码定位原因",
    ),
    "provider_models_unsupported": ErrorDescriptor(
        "model", False, "当前模型端点不支持自动拉取模型列表", "请手动填写模型名称"
    ),
    "provider_timeout": ErrorDescriptor(
        "model", True, "等待模型响应超时", "请稍后重试，或降低推理深度（reasoning_effort）"
    ),
    "provider_network": ErrorDescriptor(
        "model", True, "与模型服务的网络连接中断", "请检查网络连通性后重试"
    ),
    "provider_redirect": ErrorDescriptor(
        "model", False, "模型地址发生了未允许的 HTTP 重定向", "请将模型 Base URL 配置为最终直连地址"
    ),
    "provider_protocol": ErrorDescriptor(
        "model",
        True,
        "模型返回了不符合协议的响应或异常流事件",
        "请重试；若持续出现请检查网关兼容性",
    ),
    "provider_incomplete_stream": ErrorDescriptor(
        "model", True, "模型流式响应中途断开，未正常结束", "请稍后重试"
    ),
    "provider_event": ErrorDescriptor(
        "model", False, "模型流事件顺序或格式异常", "请重试；若持续发生请检查模型网关兼容层"
    ),
    "provider_request_limit": ErrorDescriptor(
        "model", False, "单次发往模型的请求体积超出上限", "请整理上下文或减少单次输入内容"
    ),
    "provider_response_limit": ErrorDescriptor(
        "model", False, "模型单次响应体积超出上限", "请拆分任务为更小步骤后重试"
    ),
    "provider_event_limit": ErrorDescriptor(
        "model", False, "模型单次流式事件数量超出上限", "请拆分任务后重试"
    ),
    "provider_output_limit": ErrorDescriptor(
        "model", False, "模型单次输出达到长度上限", "可让 Agent 分步输出或调高单次输出上限"
    ),
    "provider_tool_arguments": ErrorDescriptor(
        "model", True, "模型生成的工具调用参数不是合法 JSON", "请重试或提示 Agent 精简工具调用参数"
    ),
    "provider_usage_conflict": ErrorDescriptor(
        "model", False, "模型返回的 Token 用量统计冲突", "请重试或检查网关用量字段兼容性"
    ),
    "model_timeout": ErrorDescriptor(
        "model", True, "模型单步响应超时", "请稍后重试，或简化当前步骤任务"
    ),
    "no_output": ErrorDescriptor(
        "model", True, "模型未返回有效文本或工具调用", "请重试或补充更明确的指令"
    ),
    "summary_protocol": ErrorDescriptor(
        "model", True, "上下文摘要生成返回格式不符合协议", "请稍后重试上下文整理"
    ),
    "summary_failed": ErrorDescriptor(
        "model", True, "上下文摘要生成失败", "请稍后重试，或新建对话继续"
    ),
    "context_budget": ErrorDescriptor(
        "model", False, "当前对话历史已超出上下文窗口容量", "请执行上下文整理（Compact）或新建对话"
    ),
    "compaction_budget": ErrorDescriptor(
        "model", False, "上下文整理所需的预算空间不足", "请新建对话继续当前工作"
    ),
    "context_binding_changed": ErrorDescriptor(
        "model", False, "对话上下文绑定配置已变更", "请刷新或新建对话以应用最新配置"
    ),
    # --- environment: 项目、沙箱、工作区与预览 ---
    "environment_unavailable": ErrorDescriptor(
        "environment", True, "执行环境当前不可用", "请检查沙箱或开发环境服务状态后重试"
    ),
    "environment_not_configured": ErrorDescriptor(
        "environment", False, "服务端尚未配置该执行环境", "请检查开发或沙箱环境配置文件"
    ),
    "environment_project_required": ErrorDescriptor(
        "environment", False, "开发对话必须先绑定一个项目", "请先创建或选择一个项目，再创建开发会话"
    ),
    "environment_project_not_ready": ErrorDescriptor(
        "environment", False, "项目开发环境尚未准备就绪", "请先在环境面板准备（prepare）该项目环境"
    ),
    "environment_not_prepared": ErrorDescriptor(
        "environment", False, "项目开发环境尚未初始化", "请先准备项目环境后再执行命令或文件操作"
    ),
    "environment_not_ready": ErrorDescriptor(
        "environment", True, "项目环境正在初始化或未就绪", "请稍等环境就绪后再重试"
    ),
    "environment_binding_changed": ErrorDescriptor(
        "environment",
        False,
        "项目运行环境配置已变更，原记录现为只读",
        "请使用最新环境创建新任务或跳转最新执行",
    ),
    "workspace_contract_required": ErrorDescriptor(
        "environment", False, "此操作需要有效的工作区或项目上下文绑定", "请先绑定项目工作区后再执行"
    ),
    "workspace_unavailable": ErrorDescriptor(
        "environment", True, "项目工作区当前不可用", "请检查工作区目录与沙箱环境状态"
    ),
    "workspace_initialization_failed": ErrorDescriptor(
        "environment", False, "工作区初始化未能完成", "请查看准备记录并检查 Git/目录状态"
    ),
    "work_mode_selection_required": ErrorDescriptor(
        "environment", False, "尚未选定工作区协作模式", "请先确认共享或独立副本工作模式"
    ),
    "workspace_busy": ErrorDescriptor(
        "environment", True, "工作区正被其他写入操作占用", "请等待当前写入或准备任务完成后重试"
    ),
    "workspace_conflict": ErrorDescriptor(
        "environment", False, "工作区文件版本或基线发生冲突", "请刷新查看最新文件差异后再合并或重试"
    ),
    "project_service_running": ErrorDescriptor(
        "environment",
        False,
        "项目常驻预览服务正在占用工作区资源",
        "请先停止对应预览/常驻服务，再执行文件修改",
    ),
    "sandbox_unavailable": ErrorDescriptor(
        "environment", True, "沙箱服务当前不可用", "请检查沙箱 Broker 服务是否正常运行"
    ),
    "sandbox_management_unavailable": ErrorDescriptor(
        "environment", False, "当前实例未启用沙箱项目管理", "请检查服务端沙箱配置"
    ),
    "sandbox_config_invalid": ErrorDescriptor(
        "environment", False, "沙箱配置存在无效项", "请核对沙箱配置文件及镜像摘要"
    ),
    "sandbox_backend_unavailable": ErrorDescriptor(
        "environment", True, "底层沙箱容器运行时暂时不可用", "请检查 Docker / runsc 与 Broker 状态"
    ),
    "sandbox_operation_unknown": ErrorDescriptor(
        "environment", True, "沙箱操作最终状态未知", "请先查询原操作状态与项目文件，勿盲目重复执行"
    ),
    "sandbox_setup": ErrorDescriptor(
        "environment", False, "沙箱容器准备或挂载失败", "请检查容器镜像、配额和目录权限"
    ),
    "sandbox_limit": ErrorDescriptor(
        "environment", False, "超出沙箱磁盘、内存或进程配额限制", "请清理项目临时文件或联系调整配额"
    ),
    "sandbox_cleanup_required": ErrorDescriptor(
        "environment", False, "存在未清理的旧沙箱资源", "请先完成清理后再继续操作"
    ),
    "sandbox_cleanup_failed": ErrorDescriptor(
        "environment", True, "沙箱资源清理未完全成功", "请检查残留容器或目录后重试清理"
    ),
    "preview_unavailable": ErrorDescriptor(
        "environment", False, "当前实例未启用应用预览功能", "请检查服务端的开发预览（preview）配置"
    ),
    "preview_binding_drift": ErrorDescriptor(
        "environment", False, "预览绑定的服务进程已变化", "请停止旧预览并重新注册当前运行的服务"
    ),
    "preview_inactive": ErrorDescriptor(
        "environment", False, "该预览已停止或对应服务已退出", "请重新启动项目服务并打开新预览"
    ),
    "preview_not_ready": ErrorDescriptor(
        "environment", True, "预览服务端口尚未监听就绪", "请检查服务日志并稍后重试打开预览"
    ),
    "preview_stop_incomplete": ErrorDescriptor(
        "environment", True, "预览停止流程未完全收尾", "请刷新确认服务进程状态并重试停止"
    ),
    "preview_revision_conflict": ErrorDescriptor(
        "environment", True, "预览状态版本已更新，发生并发冲突", "请刷新预览状态后重试"
    ),
    "preview_route_unavailable": ErrorDescriptor(
        "environment", True, "预览代理路由暂时不可达", "请确认容器服务监听在 0.0.0.0 对应端口"
    ),
    "preview_route_invalidated": ErrorDescriptor(
        "environment",
        False,
        "预览路由已失效（服务可能已重启或退出）",
        "请重新注册预览并打开新预览链接",
    ),
    "preview_route_capacity": ErrorDescriptor(
        "environment", True, "同时活跃的预览路由数量已达上限", "请关闭不再使用的旧预览后重试"
    ),
    "preview_route_denied": ErrorDescriptor(
        "environment", False, "预览路由访问被安全边界拒绝", "请通过控制面的「打开预览」入口访问"
    ),
    "development_tls_invalid": ErrorDescriptor(
        "environment", False, "开发预览 TLS 证书配置无效", "请检查证书路径与私钥完整性"
    ),
    "development_listener_failed": ErrorDescriptor(
        "environment", False, "开发预览监听端口启动失败", "请检查端口占用与监听配置"
    ),
    "development_listener_stopped": ErrorDescriptor(
        "environment", False, "开发预览监听服务已停止", "请重新启动开发服务"
    ),
    "development_listener_unconfigured": ErrorDescriptor(
        "environment", False, "开发预览双 TLS 监听未配置", "请补全 preview.listener 配置"
    ),
    # --- tool: 工具、审批、资源锁、MCP、浏览器、Web 与子代理 ---
    "unknown_tool": ErrorDescriptor(
        "tool", False, "调用了当前会话未注册的工具", "请检查可用工具目录或重新激活目标工具"
    ),
    "tool_error": ErrorDescriptor("tool", True, "工具执行返回错误", "请查看工具调用详情与输出日志"),
    "tool_timeout": ErrorDescriptor(
        "tool", True, "单次工具调用执行超时", "请检查命令是否卡死，或拆分长时间运行的任务"
    ),
    "tool_binding_changed": ErrorDescriptor(
        "tool", False, "会话工具定义或绑定配置已发生变化", "请新建对话以使用最新工具集"
    ),
    "target_binding_changed": ErrorDescriptor(
        "tool", False, "运行目标或模型/策略配置已变更", "请新建对话以应用最新配置"
    ),
    "target_retired": ErrorDescriptor(
        "tool", False, "该历史运行目标已退役", "请改用当前支持的标准或开发目标新建对话"
    ),
    "execution_retired": ErrorDescriptor(
        "tool", False, "旧版执行器接口已退役", "请使用新版开发会话目标执行任务"
    ),
    "tool_limit": ErrorDescriptor(
        "tool", False, "本轮工具调用次数已达上限", "可发送继续指令开展下一轮执行"
    ),
    "step_limit": ErrorDescriptor(
        "tool", False, "本轮模型思考与工具步数已达上限", "可发送继续指令接续完成剩余工作"
    ),
    "duplicate_tool_call": ErrorDescriptor(
        "tool", False, "检测到重复的工具调用 ID", "请重试本轮对话"
    ),
    "invalid_output": ErrorDescriptor(
        "tool", False, "工具返回的结果不符合输出契约", "请查看工具日志或联系排查工具实现"
    ),
    "approval_denied": ErrorDescriptor(
        "tool", False, "工具调用审批已被拒绝", "如需继续执行，请重新发起并在审批中点击允许"
    ),
    "approval_expired": ErrorDescriptor(
        "tool", False, "工具审批请求已过期", "请重新发起任务并及时确认审批"
    ),
    "approval_conflict": ErrorDescriptor(
        "tool", False, "审批决定与已提交记录不一致", "请刷新页面查看最新审批状态"
    ),
    "approval_unavailable": ErrorDescriptor(
        "tool", False, "该审批请求已结束或不再有效", "请刷新对话状态"
    ),
    "hook_denied": ErrorDescriptor(
        "tool", False, "工具调用被安全策略 Hook 拦截", "请检查调用参数与当前会话策略"
    ),
    "pre_hook_error": ErrorDescriptor(
        "tool", False, "工具前置检查钩子执行异常", "请查看服务端日志定位钩子故障"
    ),
    "post_hook_error": ErrorDescriptor(
        "tool", False, "工具后置检查钩子执行异常", "请查看服务端日志定位钩子故障"
    ),
    "middleware_error": ErrorDescriptor(
        "tool", False, "工具执行中间件发生异常", "请查看服务端日志并重试"
    ),
    "wrap_reentry": ErrorDescriptor(
        "tool", False, "工具中间件发生非法重入调用", "属于内部插件缺陷，请查看服务端日志"
    ),
    "self_wait": ErrorDescriptor(
        "tool",
        True,
        "当前任务仍有未释放的后台命令或资源锁占用工作区",
        "请等待上一条命令结束或先查询/停止占用进程",
    ),
    "completion_unverified": ErrorDescriptor(
        "tool", False, "任务交付结果未通过完成条件校验", "请核对验收产物与测试结果后再提交"
    ),
    "artifact_conflict": ErrorDescriptor(
        "tool", False, "文件或产物摘要冲突（目标已被修改）", "请重新读取最新文件后再编辑或合并"
    ),
    "artifact_invalid": ErrorDescriptor(
        "tool", False, "产物格式、路径或摘要校验无效", "请检查文件路径与编码格式"
    ),
    "artifact_limit": ErrorDescriptor(
        "tool", False, "产物大小或数量超出限制", "请精简输出文件体积后重试"
    ),
    "mcp_unavailable": ErrorDescriptor(
        "tool", False, "MCP 工具服务未启用或不可用", "请检查 MCP 连接配置"
    ),
    "mcp_connect_failed": ErrorDescriptor(
        "tool", True, "连接外部 MCP 服务器失败", "请检查 MCP 服务地址、认证信息与网络连通性"
    ),
    "mcp_connection_closed": ErrorDescriptor(
        "tool", True, "MCP 服务器连接已意外断开", "请稍后重试或重新连接该 MCP 服务"
    ),
    "mcp_timeout": ErrorDescriptor(
        "tool", True, "调用 MCP 工具超时", "请检查外部 MCP 服务响应速度后重试"
    ),
    "mcp_tool_failed": ErrorDescriptor(
        "tool", True, "外部 MCP 工具执行返回错误", "请查看 MCP 工具返回详情"
    ),
    "mcp_tool_not_selected": ErrorDescriptor(
        "tool", False, "该 MCP 工具未在当前会话中勾选启用", "请在会话 MCP 设置中勾选该工具"
    ),
    "mcp_invalid_json": ErrorDescriptor(
        "tool", False, "MCP 服务器返回了非法的 JSON 载荷", "请检查 MCP 服务器兼容性"
    ),
    "mcp_output_too_large": ErrorDescriptor(
        "tool", False, "MCP 工具返回结果体积超出上限", "请缩小查询范围后重试"
    ),
    "mcp_discovery_failed": ErrorDescriptor(
        "tool", True, "获取 MCP 服务器工具列表失败", "请检查 MCP 服务状态后重试发现"
    ),
    "mcp_discovery_limit": ErrorDescriptor(
        "tool", False, "MCP 工具列表发现数量超出上限", "请精简服务端暴露的工具数量"
    ),
    "mcp_queue_full": ErrorDescriptor("tool", True, "MCP 请求并发队列已满", "请稍后重试"),
    "mcp_cursor_invalid": ErrorDescriptor(
        "tool", False, "MCP 分页游标无效或已过期", "请从首页重新发起查询"
    ),
    "browser_invalid_input": ErrorDescriptor(
        "tool", False, "浏览器工具调用参数无效", "请检查选择器、路径或操作类型"
    ),
    "browser_protocol": ErrorDescriptor(
        "tool", True, "隔离浏览器桥接协议异常", "请关闭后重新打开预览浏览器"
    ),
    "browser_output_limit": ErrorDescriptor(
        "tool", False, "浏览器操作返回数据或下载体积超出上限", "请缩小页面查询或文件大小"
    ),
    "browser_artifact_invalid": ErrorDescriptor(
        "tool", False, "浏览器截图或下载产物校验无效", "请重试截图或下载操作"
    ),
    "browser_egress_denied": ErrorDescriptor(
        "tool", False, "隔离浏览器禁止访问非授权外部域名", "仅允许访问当前项目授权的预览地址"
    ),
    "browser_worker_failed": ErrorDescriptor(
        "tool", True, "隔离浏览器工作进程异常退出", "请重试或检查浏览器容器服务状态"
    ),
    "browser_timeout": ErrorDescriptor(
        "tool", True, "浏览器页面加载或操作超时", "请检查预览服务是否响应正常后重试"
    ),
    "browser_closed": ErrorDescriptor(
        "tool",
        False,
        "隔离浏览器会话已关闭或未启用",
        "请先打开浏览器会话，或确认服务端已配置浏览器组件",
    ),
    "web_invalid_input": ErrorDescriptor(
        "tool", False, "网页工具请求参数或 URL 无效", "请检查目标网址格式"
    ),
    "web_protocol": ErrorDescriptor("tool", True, "外部网页服务返回协议错误", "请稍后重试"),
    "web_extract_failed": ErrorDescriptor("tool", True, "网页正文提取失败", "请重试或更换目标页面"),
    "web_closed": ErrorDescriptor(
        "tool", False, "外部网页工具客户端已关闭", "请检查服务端网页工具配置"
    ),
    "web_config": ErrorDescriptor(
        "tool", False, "外部网页工具配置无效", "请检查网页搜索/抓取供应商配置"
    ),
    "web_timeout": ErrorDescriptor("tool", True, "外部网页请求超时", "请稍后重试"),
    "web_network": ErrorDescriptor(
        "tool", True, "外部网页网络连接失败", "请检查网络出口策略与连通性"
    ),
    "web_http_error": ErrorDescriptor("tool", True, "外部网页接口返回 HTTP 错误", "请稍后重试"),
    "web_response_too_large": ErrorDescriptor(
        "tool", False, "目标网页响应体积超出上限", "请尝试访问更精简的页面"
    ),
    "web_unauthorized": ErrorDescriptor(
        "tool", False, "外部网页工具认证失败", "请检查网页工具供应商 API 密钥"
    ),
    "web_payment_required": ErrorDescriptor(
        "tool", False, "外部网页工具服务需要付费或额度不足", "请检查供应商套餐与余额"
    ),
    "web_rate_limited": ErrorDescriptor("tool", True, "外部网页工具触发速率限制", "请稍后重试"),
    "web_usage_limit": ErrorDescriptor(
        "tool", False, "外部网页工具达到使用次数上限", "请稍后再试或调整配额"
    ),
    "web_credits_exhausted": ErrorDescriptor(
        "tool", False, "外部网页工具额度已耗尽", "请充值或更换供应商凭据"
    ),
    "web_redirect": ErrorDescriptor(
        "tool", False, "目标网页发生了被拦截的重定向", "请直接使用最终目标 URL"
    ),
    "web_output_too_large": ErrorDescriptor(
        "tool", False, "网页提取结果超出输出上限", "请缩小提取范围"
    ),
    "subagent_name_conflict": ErrorDescriptor(
        "tool", False, "子代理名称已存在冲突", "请更换唯一的子代理名称"
    ),
    "subagent_depth_exceeded": ErrorDescriptor(
        "tool", False, "子代理嵌套层级已达上限", "请在当前层级直接完成任务，勿继续派生下级子代理"
    ),
    "subagent_capability": ErrorDescriptor(
        "tool", False, "当前子代理配置不具备所需能力", "请选用匹配的 subagent profile"
    ),
    "subagent_tree_closed": ErrorDescriptor(
        "tool", False, "当前协作树已关闭，无法再派发子代理", "请在新回合中重新发起"
    ),
    "subagent_activation_closed": ErrorDescriptor(
        "tool", False, "该子代理实例已关闭", "请重新派生新的子代理实例"
    ),
    "subagent_task_closed": ErrorDescriptor(
        "tool", False, "该子代理任务已结束，无法追加操作", "请发起新的子代理任务"
    ),
    "subagent_not_continuable": ErrorDescriptor(
        "tool", False, "该子代理当前状态不支持继续对话", "请查看子代理状态或新派子代理"
    ),
    "subagent_not_recoverable": ErrorDescriptor(
        "tool", False, "该子代理运行记录无法自动恢复", "请新建子代理重新执行"
    ),
    "subagent_cleanup_failed": ErrorDescriptor(
        "tool", True, "子代理工作区资源清理未完成", "请稍后重试清理"
    ),
    # --- input: 输入校验、并发版本与会话状态 ---
    "invalid_input": ErrorDescriptor(
        "input", False, "请求参数格式或内容不符合要求", "请核对必填字段与参数类型后重试"
    ),
    "invalid_json": ErrorDescriptor(
        "input", False, "请求体不是合法的 JSON 格式", "请检查 JSON 语法与编码"
    ),
    "body_too_large": ErrorDescriptor(
        "input", False, "请求体体积超出服务端允许上限", "请缩减请求内容大小后重试"
    ),
    "payload_too_large": ErrorDescriptor(
        "input", False, "请求体体积超出服务端允许上限", "请缩减请求内容大小后重试"
    ),
    "dependency_manifest_missing": ErrorDescriptor(
        "environment",
        False,
        "项目目录缺少依赖清单文件（如 requirements.txt 或 package.json）",
        "请先在项目中提供依赖清单再执行依赖准备",
    ),
    "dependency_output_unavailable": ErrorDescriptor(
        "environment", True, "依赖准备的输出日志暂时无法读取", "请稍后重新查询依赖任务状态"
    ),
    "interaction_pending": ErrorDescriptor(
        "tool", False, "当前有待处理的用户交互请求尚未答复", "请先回复界面中的交互提示后再继续"
    ),
    "project_required": ErrorDescriptor(
        "environment", False, "当前操作需要指定或绑定有效项目", "请先选择或创建项目后重试"
    ),
    "report_pages_required": ErrorDescriptor(
        "input", False, "评测报告体量较大，请使用分页接口读取", "请通过分页参数分批拉取报告明细"
    ),
    "session_execution_policy_required": ErrorDescriptor(
        "auth",
        False,
        "旧版项目级授权接口已停用，请改用会话执行策略接口",
        "请通过会话执行模式（execution-policy）配置读写授权",
    ),
    "session_management_unavailable": ErrorDescriptor(
        "system", False, "当前服务实例未启用会话管理模块", "请检查服务端会话模块启动配置"
    ),
    "input_limit": ErrorDescriptor(
        "input", False, "输入文本长度超出限制", "请精简输入内容或拆分为多条消息"
    ),
    "output_limit": ErrorDescriptor(
        "input", False, "运行累计输出超出配置限制", "请拆分任务分批完成"
    ),
    "event_limit": ErrorDescriptor(
        "input", False, "运行累计事件数超出配置限制", "请分阶段执行复杂任务"
    ),
    "invalid_cursor": ErrorDescriptor("input", False, "分页游标无效或已过期", "请从第一页重新加载"),
    "not_found": ErrorDescriptor(
        "input", False, "请求的资源不存在或无权查看", "请确认对象 ID 是否正确并刷新列表"
    ),
    "not_terminal": ErrorDescriptor(
        "input", True, "任务仍在运行中，尚未进入终态", "请等待运行结束后再执行此操作"
    ),
    "run_closed": ErrorDescriptor(
        "input", False, "该运行记录已结束，不能再修改", "请发起新的运行回合"
    ),
    "session_closed": ErrorDescriptor("input", False, "该会话已关闭", "请先恢复会话或新建对话"),
    "session_must_be_closed": ErrorDescriptor(
        "input", False, "请先关闭该会话再执行归档或删除", "关闭会话后即可继续操作"
    ),
    "session_in_trash": ErrorDescriptor(
        "input", False, "该会话位于回收站中", "请先从回收站恢复后再继续操作"
    ),
    "session_busy": ErrorDescriptor(
        "input", True, "当前会话已有正在执行的任务", "请等待当前任务完成或先点击停止"
    ),
    "key_conflict": ErrorDescriptor(
        "input",
        False,
        "同一幂等请求键（request_key）对应了不同的请求内容",
        "请使用新的 request_key 重新提交",
    ),
    "revision_conflict": ErrorDescriptor(
        "input", True, "数据版本（revision）已过期，发生并发修改", "请刷新最新状态后重新提交"
    ),
    "input_revision_conflict": ErrorDescriptor(
        "input", True, "待处理的用户提问版本已变化", "请刷新当前提问卡片后重新答复"
    ),
    "sidebar_revision_conflict": ErrorDescriptor(
        "input", True, "侧栏布局版本已更新", "已自动或请手动刷新侧栏后重试拖动"
    ),
    "sidebar_project_mismatch": ErrorDescriptor(
        "input", False, "会话与目标分组的项目绑定不一致", "跨项目会话不能直接拖入不匹配的分组"
    ),
    "snapshot_changed": ErrorDescriptor(
        "input", True, "运行快照已更新，原依据已过时", "请刷新后重试"
    ),
    "source_not_eligible": ErrorDescriptor(
        "input", False, "所选运行记录不满足导入评测样本的条件", "请选择已正常完成的合法运行记录"
    ),
    "source_changed": ErrorDescriptor("input", True, "来源数据已变更", "请重新读取来源后重试"),
    "candidate_input_mismatch": ErrorDescriptor(
        "input", False, "评测候选输入与原记录不匹配", "请刷新候选记录后确认"
    ),
    "skill_name_conflict": ErrorDescriptor(
        "input", False, "技能名称已存在冲突", "请使用不同的技能名称"
    ),
    "skill_selection_invalid": ErrorDescriptor(
        "input", False, "所选技能配置无效", "请检查技能启用列表"
    ),
    "invalid_skill": ErrorDescriptor(
        "input", False, "技能定义格式不合法", "请检查技能文件内容与字段规范"
    ),
    "private_memory_workspace": ErrorDescriptor(
        "input", False, "私有记忆仅允许在所属工作区访问", "请切换到对应工作区后操作"
    ),
    "readonly": ErrorDescriptor(
        "input", False, "当前资源处于只读模式，禁止写入", "请检查资源或数据库只读状态"
    ),
    # --- system: 调度、超时、取消、存储与内部故障 ---
    "capacity": ErrorDescriptor(
        "system", True, "并发运行名额或队列已满", "请稍等其他任务完成后重试"
    ),
    "queue_timeout": ErrorDescriptor("system", True, "任务排队等待超时", "请稍后重新提交任务"),
    "run_timeout": ErrorDescriptor(
        "system", True, "本轮任务总运行时长超时", "可发送“继续”接续未完成步骤，或拆分任务"
    ),
    "timeout": ErrorDescriptor("system", True, "操作执行超时", "请稍后重试"),
    "cancelled": ErrorDescriptor(
        "system", False, "任务已被主动停止", "如需继续，可直接发送新消息接续"
    ),
    "interrupted": ErrorDescriptor(
        "system", True, "任务在服务重启或异常中断时停止", "请检查已产出文件后发送消息继续"
    ),
    "execution_error": ErrorDescriptor(
        "system",
        True,
        "服务端内部执行发生未预期异常",
        "请重试；管理员可在服务端日志中查看异常栈定位",
    ),
    "execution_unknown": ErrorDescriptor(
        "system", True, "外部操作执行结果未知", "请先检查实际文件或进程状态，确认后再决定是否重试"
    ),
    "storage_unavailable": ErrorDescriptor(
        "system", True, "数据库或存储暂时不可用", "请稍后重试并检查磁盘与 SQLite 状态"
    ),
    "database_invalid": ErrorDescriptor(
        "system", False, "数据库文件损坏或结构异常", "请检查数据库完整性或恢复备份"
    ),
    "database_busy": ErrorDescriptor("system", True, "数据库写入繁忙（锁竞争）", "请稍后重试"),
    "schema_upgrade_required": ErrorDescriptor(
        "system", False, "数据库版本低于当前程序要求", "请备份数据库并执行版本升级后再启动"
    ),
    "facts_corrupt": ErrorDescriptor(
        "system", False, "持久运行事实记录不完整或校验不一致", "请新建对话继续，并排查原运行日志"
    ),
    "closed": ErrorDescriptor("system", True, "服务正在关闭或资源已释放", "请稍等服务就绪后重试"),
}


def describe_error(code: str) -> ErrorDescriptor:
    return ERROR_CATALOG.get(code, _DEFAULT_DESCRIPTOR)


def format_service_error(error: ServiceError) -> dict[str, JsonValue]:
    descriptor = describe_error(error.code)
    return {
        "error": {
            "code": error.code,
            "category": descriptor.category,
            "retryable": descriptor.retryable,
            "message": descriptor.message,
            "hint": descriptor.hint,
        }
    }


def _safe_field_path(loc: Any) -> str | None:
    if not isinstance(loc, (list, tuple)) or not loc:
        return None
    parts: list[str] = []
    for segment in loc[:8]:
        if isinstance(segment, int):
            parts.append(str(segment))
        elif isinstance(segment, str) and _SAFE_FIELD_SEGMENT.fullmatch(segment):
            parts.append(segment)
        else:
            return None
    return ".".join(parts)


def format_validation_error(error: RequestValidationError) -> dict[str, JsonValue]:
    fields: list[JsonValue] = []
    names: list[str] = []
    for item in error.errors()[:8]:
        path = _safe_field_path(item.get("loc"))
        raw_type = item.get("type")
        kind = (
            raw_type
            if isinstance(raw_type, str) and _SAFE_ERR_TYPE.fullmatch(raw_type)
            else "invalid"
        )
        entry: dict[str, JsonValue] = {"reason": kind}
        if path is not None:
            entry["field"] = path
            short = path.removeprefix("body.").removeprefix("query.").removeprefix("path.")
            if short and short not in names:
                names.append(short)
        fields.append(entry)
    summary = (
        f"请求参数校验失败（字段：{', '.join(names[:3])}）" if names else "请求参数不符合接口要求"
    )
    payload: dict[str, JsonValue] = {
        "code": "invalid_input",
        "category": "input",
        "retryable": False,
        "message": summary,
        "hint": "请检查上述必填字段及参数格式后重试",
    }
    if fields:
        payload["fields"] = fields
    return {"error": payload}


def catalog_missing_codes() -> set[str]:
    """Return any ERROR_CODES entries missing from ERROR_CATALOG (must be empty)."""
    return set(ERROR_CODES) - set(ERROR_CATALOG)
