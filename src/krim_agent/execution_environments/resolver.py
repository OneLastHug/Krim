"""Project/environment selection shared by Code and peer Sessions.

The host default is the script sandbox, NOT "development if it exists". A
project preference or explicit environment request chooses development. Internal
legacy target names do not bypass this resolver at a product entry point.
No provisioning, process launch, credential copy or fallback happens here.
"""
from __future__ import annotations

from collections.abc import Callable, Mapping
from copy import deepcopy
from functools import lru_cache
from typing import TYPE_CHECKING, Any, cast

from pydantic import JsonValue
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncConnection

from krim_agent.contracts import ServiceError, fingerprint, parse_json
from krim_agent.project_access.policy import resolve_project_access
from krim_agent.security import PrincipalContext
from krim_agent.storage.development_models import development_environments
from krim_agent.storage.execution_environment_models import session_execution_environments
from krim_agent.storage.execution_environments import project_row, read_preference
from krim_agent.storage.models import sessions
from krim_agent.storage.project_sessions import effective_project
from krim_agent.storage.sandbox_models import sandbox_session_bindings
from krim_agent.storage.sessions import read

from .contracts import (
    DEVELOPMENT_TARGET,
    SANDBOX_TARGET,
    EnvironmentDecision,
    EnvironmentKind,
    EnvironmentMode,
    EnvironmentSource,
    runtime_target_fingerprint,
)

if TYPE_CHECKING:
    from krim_agent.storage.sqlite import SQLiteStore
    from krim_agent.tools.session import SessionToolScope


def project_tool(spec: Any) -> bool:
    """Follow aliases: neither hiding a name nor passing project_id grants access."""
    from krim_agent.tools.project_names import LEGACY_PROJECT_NAMES, PROJECT_CAPABILITIES

    seen: set[int] = set()
    while spec is not None:
        if id(spec) in seen:
            raise ServiceError("tool_binding_changed")
        seen.add(id(spec))
        name = LEGACY_PROJECT_NAMES.get(spec.name, spec.name)
        if (spec.capability in {"read", "write", "search", "command", "artifact"}
                or name in PROJECT_CAPABILITIES
                or name.startswith(("sandbox_", "workspace_"))):
            return True
        spec = spec.binding_target
    return False


@lru_cache(maxsize=32)
def _descriptor_identity(descriptor_json: str) -> dict[str, JsonValue]:
    """Pure frozen-descriptor projection; never cache live authority or bindings."""
    descriptor = parse_json(descriptor_json)
    if not isinstance(descriptor, dict):
        raise ServiceError("facts_corrupt")
    limits = descriptor.get("limits")
    return {
        "sandbox": descriptor.get("sandbox"),
        "development": descriptor.get("development"),
        "tools_fingerprint": fingerprint(descriptor["tools"]),
        "binding_fingerprint": runtime_target_fingerprint(descriptor),
        "prompt_fingerprint": descriptor.get("prompt_fingerprint"),
        "settings_fingerprint": fingerprint({key: value for key, value in limits.items()
                                             if key != "http"}
                                            if isinstance(limits, dict) else {}),
    }


class ExecutionEnvironmentResolver:
    def __init__(self, store: SQLiteStore, targets: Callable[[], Mapping[str, Any]]) -> None:
        self.store, self._targets = store, targets

    @staticmethod
    def runtime_identity(binding: Any) -> dict[str, JsonValue]:
        if binding is None:
            return {"unavailable": "provider_not_configured"}
        # Environment rechecks run under the shared store lock. Retain live
        # identity/config fences here; model/tool boundaries still rebuild and
        # compare the full live schemas through RunBinding.assert_current().
        binding.assert_runtime_current()
        return {"adapter": type(binding.loop).__name__,
                **deepcopy(_descriptor_identity(binding.descriptor_json))}

    def host_model_fingerprint(self, target_key: str) -> str:
        binding = self._targets().get(target_key)
        if binding is None:
            raise ServiceError("provider_not_configured", 503)
        descriptor = parse_json(binding.descriptor_json)
        if not isinstance(descriptor, dict):
            raise ServiceError("facts_corrupt")
        return fingerprint(descriptor.get("provider"))

    async def decide(
        self, *, principal: PrincipalContext, project_id: str | None,
        requested: EnvironmentMode | None,
    ) -> EnvironmentDecision:
        return await read(self.store, lambda conn: self.decide_in_transaction(
            conn, principal=principal, project_id=project_id, requested=requested,
        ))

    async def decide_for_session(
        self, *, principal: PrincipalContext, workspace: str,
        requested_project: str | None, use_default_project: bool,
        requested: EnvironmentMode | None,
    ) -> EnvironmentDecision:
        async def operation(conn: AsyncConnection) -> EnvironmentDecision:
            project_id = await effective_project(
                conn, principal.principal_id, workspace, requested_project,
                use_default_project=use_default_project, materialize_default=False,
            )
            if (project_id is None and requested_project is None and use_default_project
                    and requested in {None, "auto"}):
                return EnvironmentDecision(
                    kind="none", target_key=SANDBOX_TARGET, mode="auto",
                    selection_source="host", requested=requested,
                    identity={"pending_default": True}, reason="由创建事务解析账号默认项目",
                )
            return await self.decide_in_transaction(
                conn, principal=principal, project_id=project_id, requested=requested,
                defer_project_readiness=(requested_project is None and use_default_project
                                         and requested in {None, "auto"}),
            )
        return await read(self.store, operation)

    async def decide_in_transaction(
        self, conn: AsyncConnection, *, principal: PrincipalContext,
        project_id: str | None, requested: EnvironmentMode | None,
        defer_project_readiness: bool = False,
    ) -> EnvironmentDecision:
        if project_id is None:
            if requested not in {None, "auto"}:
                raise ServiceError("environment_project_required", 409)
            return EnvironmentDecision(
                kind="none", target_key=SANDBOX_TARGET, mode="auto",
                selection_source="host", requested=requested,
                identity={"runtime": self.runtime_identity(self._targets().get(SANDBOX_TARGET))},
                reason="未关联项目：通用会话与已启用的非项目能力",
            )
        project = await project_row(conn, principal, project_id)
        targets = self._targets()
        sandbox_binding = targets.get(SANDBOX_TARGET)
        sandbox = getattr(getattr(sandbox_binding, "loop", None), "sandbox", None)
        development_binding = targets.get(DEVELOPMENT_TARGET)
        raw_development = (await conn.execute(select(development_environments).where(
            development_environments.c.project_id == project_id,
        ))).mappings().first()
        preference = await read_preference(conn, project_id)
        revision = preference.revision if preference else 0
        source: EnvironmentSource
        if requested not in {None, "auto"}:
            mode = cast(EnvironmentMode, requested)
            source = "session"
            revision = 0  # An explicit mode does not inherit project-default revisions.
        elif preference is not None and preference.mode != "auto":
            mode, source = preference.mode, "project"
        else:
            mode, source = "sandbox", "host"
        # A model-only host with no project executor keeps ordinary conversations
        # usable. An explicit/preferred executor never falls back to this path.
        if (source == "host" and sandbox is None and development_binding is None
                and raw_development is None):
            return EnvironmentDecision(
                kind="none", target_key=SANDBOX_TARGET, mode="auto",
                selection_source="host", project_id=project_id, requested=requested,
                revision=revision, unavailable="environment_not_configured",
                identity={"project_environment": project["environment_id"],
                          "runtime": self.runtime_identity(sandbox_binding)},
                reason="项目未配置执行环境：仅提供通用会话能力",
            )
        if (project["status"] not in {"ready", "running"}
                and not (defer_project_readiness and mode == "sandbox")):
            # A logical default-project conversation may precede provisioning.
            # Its executor/configuration is still frozen below; Run admission
            # always calls this resolver with the strict default.
            raise ServiceError("environment_project_not_ready", 409)
        identity: dict[str, JsonValue] = {
            "project_environment": project["environment_id"],
            "project_owner": project["principal_id"], "workspace_id": project["workspace_id"],
        }
        kind: EnvironmentKind
        if mode == "development":
            if project["principal_id"] != principal.principal_id:
                raise ServiceError("permission_denied", 403)
            if development_binding is None:
                raise ServiceError("environment_not_configured", 409)
            if raw_development is None:
                raise ServiceError("environment_not_prepared", 409)
            record = raw_development["record"]
            if (not isinstance(record, dict) or not isinstance(record.get("environment"), dict)
                    or raw_development["owner_id"] != project["principal_id"]):
                raise ServiceError("facts_corrupt")
            handle = record["environment"]
            if handle.get("state") != "ready":
                raise ServiceError("environment_not_ready", 409)
            if (handle.get("project_id") != project_id
                    or handle.get("owner_id") != project["principal_id"]
                    or handle.get("environment_id") != raw_development["environment_id"]
                    or handle.get("generation") != raw_development["generation"]):
                raise ServiceError("facts_corrupt")
            identity.update(environment_id=handle["environment_id"],
                            generation=handle["generation"],
                            binding_revision=raw_development["revision"])
            binding, kind = development_binding, "development"
        else:
            if sandbox is None:
                raise ServiceError("environment_not_configured", 409)
            identity["configuration"] = fingerprint(
                sandbox.service.configuration.model_dump(mode="json"),
            )
            binding, kind = sandbox_binding, "sandbox"
        # Model-independent runtime/tool identity. Gateway substitution must not
        # change the selected environment, nor borrow a different tool surface.
        identity["runtime"] = self.runtime_identity(binding)
        label = "脚本沙箱" if kind == "sandbox" else "开发工作区"
        return EnvironmentDecision(
            kind=kind, target_key=(DEVELOPMENT_TARGET if kind == "development" else SANDBOX_TARGET),
            mode=mode, selection_source=source, project_id=project_id,
            requested=requested, revision=revision, identity=identity, reason=label,
        )

    async def discussion_in_transaction(
        self, conn: AsyncConnection, *, principal: PrincipalContext,
        project_id: str, unavailable: str, requested: EnvironmentMode | None = None,
    ) -> EnvironmentDecision:
        if unavailable not in {"environment_project_not_ready", "environment_not_prepared",
                               "environment_not_ready", "environment_not_configured"}:
            raise ServiceError(unavailable, 409)
        project = await project_row(conn, principal, project_id)
        preference = await read_preference(conn, project_id)
        if requested not in {None, "auto"}:
            mode, source, revision = requested, "session", 0
        elif preference is not None and preference.mode != "auto":
            mode, source, revision = preference.mode, "project", preference.revision
        else:
            mode, source, revision = "sandbox", "host", preference.revision if preference else 0
        target_key = DEVELOPMENT_TARGET if mode == "development" else SANDBOX_TARGET
        return EnvironmentDecision(
            kind="none", target_key=target_key, mode=cast(EnvironmentMode, mode),
            selection_source=cast(EnvironmentSource, source), project_id=project_id,
            requested=requested, revision=revision, unavailable=unavailable,
            identity={"discussion_only": True,
                      "project_environment": project["environment_id"],
                      "project_owner": project["principal_id"],
                      "workspace_id": project["workspace_id"],
                      "runtime": self.runtime_identity(self._targets().get(target_key))},
            reason="项目执行环境未就绪：仅允许讨论；项目工具和子代理执行须先准备环境",
        )

    async def validate_decision(
        self, conn: AsyncConnection, principal: PrincipalContext, decision: EnvironmentDecision,
        *, defer_project_readiness: bool = False,
    ) -> None:
        if decision.identity.get("discussion_only") is True:
            if decision.project_id is None or decision.unavailable is None:
                raise ServiceError("facts_corrupt")
            live = await self.discussion_in_transaction(
                conn, principal=principal, project_id=decision.project_id,
                requested=decision.requested, unavailable=decision.unavailable,
            )
        else:
            live = await self.decide_in_transaction(
                conn, principal=principal, project_id=decision.project_id,
                requested=decision.requested, defer_project_readiness=defer_project_readiness,
            )
        if live != decision:
            raise ServiceError("environment_binding_changed", 409)

    async def check_session(
        self, conn: AsyncConnection, principal: PrincipalContext, session_id: str,
    ) -> EnvironmentDecision | None:
        if self.store.schema_version < 26:
            return None
        saved = session_execution_environments
        bound = sandbox_session_bindings
        row = (await conn.execute(select(
            saved.c.snapshot, saved.c.fingerprint,
            sessions.c.owner_id, sessions.c.target_key, sessions.c.target,
            bound.c.session_id.label("bound_session_id"),
            bound.c.project_id, bound.c.principal_id, bound.c.revision,
        ).select_from(saved.join(sessions, sessions.c.id == saved.c.session_id).outerjoin(
            bound, bound.c.session_id == saved.c.session_id,
        )).where(saved.c.session_id == session_id))).mappings().first()
        if row is None:
            return None  # historical session: keep its original adapter/descriptor semantics
        body = row["snapshot"]
        if not isinstance(body, dict) or fingerprint(body) != row["fingerprint"]:
            raise ServiceError("facts_corrupt")
        decision = EnvironmentDecision.model_validate(body["decision"])
        if row["owner_id"] != principal.principal_id:
            raise ServiceError("permission_denied", 403)
        if decision.project_id is None:
            if row["bound_session_id"] is not None:
                raise ServiceError("environment_binding_changed", 409)
        elif (row["bound_session_id"] is None or row["project_id"] != decision.project_id
              or row["principal_id"] != principal.principal_id or row["revision"] != 1):
            raise ServiceError("environment_binding_changed", 409)
        if (row["target_key"] != decision.target_key
                or runtime_target_fingerprint(row["target"]) != body["target_fingerprint"]):
            raise ServiceError("environment_binding_changed", 409)
        await self.validate_decision(conn, principal, decision)
        if decision.project_id is not None:
            access = await resolve_project_access(conn, principal, decision.project_id)
            access.require()
            if access.revision != body["project_access_revision"]:
                raise ServiceError("environment_binding_changed", 409)
        return decision

    async def refresh_runtime_snapshot_in_transaction(
        self,
        conn: AsyncConnection,
        principal: PrincipalContext,
        session_id: str,
        target: dict[str, JsonValue],
    ) -> None:
        """新用户空闲 turn 升级 target 时同步刷新运行时环境指纹。

        仅刷新 ``decision.identity.runtime`` 与 ``target_fingerprint``；项目归属、
        执行模式（sandbox/development）、偏好版本、容器 generation 及 ACL 全部保持
        严格一致，任何跨模式/跨项目/权限变更均不刷新，仍由 check_session 拒绝。
        """
        if self.store.schema_version < 26:
            return
        saved = session_execution_environments
        row = (
            await conn.execute(
                select(
                    saved.c.snapshot,
                    saved.c.fingerprint,
                    sessions.c.owner_id,
                    sessions.c.target_key,
                )
                .select_from(saved.join(sessions, sessions.c.id == saved.c.session_id))
                .where(saved.c.session_id == session_id)
            )
        ).mappings().first()
        if row is None:
            return
        body = row["snapshot"]
        if not isinstance(body, dict) or fingerprint(body) != row["fingerprint"]:
            return
        if row["owner_id"] != principal.principal_id:
            return
        old = EnvironmentDecision.model_validate(body["decision"])
        if old.target_key != row["target_key"]:
            return
        try:
            if old.identity.get("discussion_only") is True:
                if old.project_id is None or old.unavailable is None:
                    return
                live = await self.discussion_in_transaction(
                    conn,
                    principal=principal,
                    project_id=old.project_id,
                    requested=old.requested,
                    unavailable=old.unavailable,
                )
            else:
                live = await self.decide_in_transaction(
                    conn,
                    principal=principal,
                    project_id=old.project_id,
                    requested=old.requested,
                )
        except ServiceError:
            return
        if (
            live.kind != old.kind
            or live.target_key != old.target_key
            or live.mode != old.mode
            or live.selection_source != old.selection_source
            or live.project_id != old.project_id
            or live.requested != old.requested
            or live.revision != old.revision
            or live.unavailable != old.unavailable
        ):
            return
        old_non_runtime = {k: v for k, v in old.identity.items() if k != "runtime"}
        live_non_runtime = {k: v for k, v in live.identity.items() if k != "runtime"}
        if old_non_runtime != live_non_runtime:
            return
        updated_decision = old.model_copy(
            update={"identity": {**old.identity, "runtime": live.identity.get("runtime")}}
        )
        refreshed = {
            **body,
            "decision": updated_decision.model_dump(mode="json"),
            "target_fingerprint": runtime_target_fingerprint(target),
        }
        if refreshed == body:
            return
        await conn.execute(
            update(saved)
            .where(saved.c.session_id == session_id)
            .values(snapshot=refreshed, fingerprint=fingerprint(refreshed))
        )

    async def check_scope_in_transaction(
        self, conn: AsyncConnection, scope: SessionToolScope,
    ) -> None:
        scope.check()
        await self.check_session(conn, scope.actor, scope.session_id)
        scope.check()

    async def check_scope(self, scope: SessionToolScope) -> None:
        await read(self.store, lambda conn: self.check_scope_in_transaction(conn, scope))
        scope.check()
