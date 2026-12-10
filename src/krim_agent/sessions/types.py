"""v2会话/Turn/控制合约；不改变v1 Run协议。"""

from typing import Any, Literal

from pydantic import (
    BaseModel,
    Field,
    JsonValue,
    field_validator,
    model_validator,
)

from krim_agent.context.types import ContextPolicy
from krim_agent.contracts import Message, StrictModel
from krim_agent.execution_environments.contracts import EnvironmentMode
from krim_agent.sandbox.tasks import SandboxCompletion

TargetKey = Literal[
    "demo", "target-v1", "target-v2", "target-bad", "target-http", "target-workspace",
    "target-development"
]
ReasoningEffort = Literal["low", "medium", "high", "xhigh"]
Key = str


class SessionCreate(StrictModel):
    request_key: str = Field(min_length=1, max_length=128, pattern=r"^[A-Za-z0-9_.:-]+$")
    title: str = Field(default="新对话", min_length=1, max_length=128)
    # target-http 为历史通用入口；环境由 environment / 项目默认解析。
    # 显式 target-development 兼容为明确开发环境请求，不可用时拒绝。
    # demo / retired / workspace 等历史适配器不参与环境解析。
    target_key: TargetKey = "target-http"
    context_policy: ContextPolicy | None = None
    project_id: str | None = Field(default=None, min_length=1, max_length=128)
    # 用户明确选择的环境模式（脚本沙箱/开发工作区）。target-http 是通用
    # 入口；显式 target-development 只能与 development 同时给出。
    environment: EnvironmentMode | None = None
    # 每会话自定义模型选择（model_gateway.GatewaySelection 的 JSON 形状）。
    # None 时使用账号默认选择，仍无默认则保持宿主目标。字段用 dict 入口，
    # 避免 sessions 与 model_gateway 包互相导入；形状由配置域解析时校验。
    model_selection: dict[str, JsonValue] | None = None
    # 可选会话级推理深度覆盖（白名单 low/medium/high/xhigh）；None 沿用宿主或网关默认。
    reasoning_effort: ReasoningEffort | None = None

    @field_validator("model_selection", mode="before")
    @classmethod
    def typed_selection(cls, value: object) -> object:
        """Python 直调传模型实例时取其 JSON 形状；API/JSON 入口本就是 dict。"""
        return value.model_dump(mode="json") if isinstance(value, BaseModel) else value

    def model_dump(self, *args: Any, **kwargs: Any) -> dict[str, Any]:
        """旧 create 请求摘要兼容：未给定的字段不参与哈希。

        未指定目标或环境时，解析结果由宿主在创建时决定并落库；请求身份仍
        只是这次请求本身，环境变化不会改变同一请求键的含义。
        """
        document = super().model_dump(*args, **kwargs)
        for optional in ("model_selection", "target_key", "environment", "reasoning_effort"):
            if document.get(optional) is None:
                document.pop(optional, None)
        return document


class TurnRequest(StrictModel):
    request_key: str = Field(min_length=1, max_length=128, pattern=r"^[A-Za-z0-9_.:-]+$")
    text: str = Field(min_length=1)
    expected_revision: int = Field(ge=0)
    completion: SandboxCompletion | None = None

    @field_validator("text")
    @classmethod
    def nonempty(cls, text: str) -> str:
        if not text.strip():
            raise ValueError("输入为空")
        text.encode("utf-8")
        return text


class ControlRequest(StrictModel):
    request_key: str = Field(min_length=1, max_length=128, pattern=r"^[A-Za-z0-9_.:-]+$")
    expected_revision: int = Field(ge=0)
    title: str | None = Field(default=None, min_length=1, max_length=128)


class SessionLifecycleRequest(StrictModel):
    request_key: str = Field(min_length=1, max_length=128, pattern=r"^[A-Za-z0-9_.:-]+$")
    expected_revision: int = Field(ge=0)


class SessionView(StrictModel):
    id: str
    workspace_id: str
    owner_id: str
    create_key: str
    title: str
    target_key: TargetKey
    target_fingerprint: str
    context_policy: ContextPolicy
    revision: int
    status: Literal["open", "closed"]
    dispatch_paused: bool
    created_at: float
    closed_at: float | None
    archived_at: float | None = None
    deleted_at: float | None = None
    lifecycle_revision: int = Field(default=0, ge=0)


class TurnView(StrictModel):
    id: str
    session_id: str
    workspace_id: str
    owner_id: str
    ordinal: int
    request_key: str
    text: str
    accepted_revision: int
    status: Literal["queued", "running", "completed", "failed", "cancelled", "interrupted"]
    run_id: str | None
    context_fingerprint: str | None
    transcript: list[Message] | None
    code: str | None
    created_at: float
    started_at: float | None
    finished_at: float | None


class TraceIndexItem(StrictModel):
    source_kind: Literal["session_turn"]
    run_id: str
    trace_id: str
    session_id: str
    turn_id: str
    session_title: str
    target_key: TargetKey
    status: Literal["queued", "running", "completed", "failed", "aborted", "interrupted"]
    created_at: float
    finished_at: float | None


class TraceIndexPage(StrictModel):
    items: list[TraceIndexItem]
    next_cursor: str | None


class ControlView(StrictModel):
    id: str
    session_id: str
    request_key: str
    kind: str
    status: Literal["pending", "completed"]
    result: dict[str, JsonValue] | None


# 侧栏呈现（schema 17 引入，21 起按项目分组）：group.id/group_id 即 project_id；
# title 是主体的显示别名，null 仅容纳历史无绑定会话。服务端事务校验真实绑定。
# 数组顺序即手动排序；parent 链最多 32 层且必须属于同项目，不改变执行父子关系。
SIDEBAR_MAX_PARENT_DEPTH = 32


class SidebarGroup(StrictModel):
    id: str = Field(min_length=1, max_length=128, pattern=r"^[!-~]{1,128}$")
    title: str = Field(min_length=1, max_length=256)


class SidebarSessionEntry(StrictModel):
    session_id: str = Field(min_length=1, max_length=128, pattern=r"^[!-~]{1,128}$")
    group_id: str | None = Field(
        default=None, min_length=1, max_length=128, pattern=r"^[!-~]{1,128}$"
    )
    parent_id: str | None = Field(
        default=None, min_length=1, max_length=128, pattern=r"^[!-~]{1,128}$"
    )
    pinned: bool = False


class SessionSidebarDocument(StrictModel):
    revision: int = Field(ge=0)
    groups: tuple[SidebarGroup, ...]
    sessions: tuple[SidebarSessionEntry, ...]


class SessionSidebarWrite(StrictModel):
    # Entries reference existing, authorized facts; project counts are not layout quotas.
    groups: tuple[SidebarGroup, ...] = ()
    sessions: tuple[SidebarSessionEntry, ...] = ()
    expected_revision: int = Field(ge=0)

    @model_validator(mode="after")
    def structure(self) -> "SessionSidebarWrite":
        ids = [group.id for group in self.groups]
        if len(set(ids)) != len(ids):
            raise ValueError("重复分组ID")
        known = set(ids)
        entries: dict[str, SidebarSessionEntry] = {}
        for entry in self.sessions:
            if entry.session_id in entries:
                raise ValueError("重复会话条目")
            entries[entry.session_id] = entry
        for entry in self.sessions:
            if entry.group_id is not None and entry.group_id not in known:
                raise ValueError("分组不存在")
            if entry.parent_id is not None and entry.parent_id not in entries:
                raise ValueError("父会话不存在")
        depths: dict[str, int] = {}
        for start in self.sessions:
            chain: list[str] = []
            current = start
            while current.parent_id is not None and current.session_id not in depths:
                if current.session_id in chain:
                    raise ValueError("父会话成环")
                chain.append(current.session_id)
                parent = entries[current.parent_id]
                if parent.group_id != current.group_id:
                    raise ValueError("父会话分组不一致")
                current = parent
            if current.parent_id is None:
                base = 1
            else:
                base = depths[current.session_id]
            depth = base
            for session_id in reversed(chain):
                depth += 1
                if depth > SIDEBAR_MAX_PARENT_DEPTH:
                    raise ValueError("父会话层级超限")
                depths[session_id] = depth
        return self
