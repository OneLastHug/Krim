"""统一执行环境解析：Code 与协作成员共用同一选择与装配入口。

本文件只导出契约。解析器需要存储与会话层，必须由装配点显式从
``krim_agent.execution_environments.resolver`` 导入；存储层导入契约时不会
被反向拉入解析器，避免 storage ↔ execution_environments 的循环导入。
"""

from __future__ import annotations

from .contracts import (
    DEVELOPMENT_TARGET,
    KIND_TARGETS,
    SANDBOX_TARGET,
    EnvironmentDecision,
    EnvironmentKind,
    EnvironmentMode,
    EnvironmentSource,
    EnvironmentTargetKey,
)

__all__ = [
    "DEVELOPMENT_TARGET",
    "KIND_TARGETS",
    "SANDBOX_TARGET",
    "EnvironmentDecision",
    "EnvironmentKind",
    "EnvironmentMode",
    "EnvironmentSource",
    "EnvironmentTargetKey",
]
