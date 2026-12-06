"""Read-only capability projection from real bindings, roles and request records.

No model request, project preparation, approval or external tool connection is
opened to produce this view. Candidate policy eligibility and an actual model
request's frozen tool schema are deliberately separate fields.
"""
from __future__ import annotations

from typing import Any

from sqlalchemy import select

from krim_agent.collaboration.contracts import AgentVersion, DeliveryClaim
from krim_agent.contracts import ServiceError, fingerprint
from krim_agent.model_gateway.runtime import frozen_gateway_marker
from krim_agent.project_access.execution import is_readonly
from krim_agent.project_access.policy import resolve_project_access
from krim_agent.providers.openai_compatible import OpenAICompatibleProvider
from krim_agent.runtime.run_tools import assemble_run_catalog, trusted_readonly_names
from krim_agent.storage import sessions as session_sql
from krim_agent.storage.collaboration_execution_models import (
    execution_deliveries,
    execution_segments,
)
from krim_agent.storage.execution_environment_models import session_execution_environments
from krim_agent.storage.execution_policy import get_mode
from krim_agent.storage.mcp_models import turn_mcp
from krim_agent.storage.models import run_events, session_controls, sessions, turns
from krim_agent.storage.sandbox_models import sandbox_session_bindings
from krim_agent.tools.core import Invocation
from krim_agent.tools.project_names import PROJECT_CAPABILITIES
from krim_agent.tools.session import (
    SESSION_CAPABILITIES,
    SUBAGENT_CAPABILITIES,
    SessionToolScope,
)

from .resolver import project_tool

MCP_RESOURCES = {"list_mcp_resources", "list_mcp_resource_templates", "read_mcp_resource"}
MANAGEMENT = {"collab_create_agent", "collab_create_conversation", "collab_invite"}
LABELS = {"none": "未关联项目", "sandbox": "脚本沙箱", "development": "开发工作区"}


def ceiling_reason(spec: Any, agent: Any, grant: Any) -> str | None:
    """Ceilings inspect every native/alias name, like HostCollaborationAuthorizer."""
    current = spec
    seen: set[int] = set()
    while current is not None:
        if id(current) in seen:
            raise ServiceError("tool_binding_changed")
        seen.add(id(current))
        if grant is not None and current.name in MANAGEMENT:
            return "peer_management_not_delegated"
        if grant is not None and grant.tools is not None and current.name not in grant.tools:
            return "source_not_authorized"
        if agent is not None and agent.tools is not None and current.name not in agent.tools:
            return "role_excluded"
        if (current.name == "spawn_agent" and agent is not None
                and not (agent.may_delegate and grant is not None and grant.may_delegate)):
            return "delegation_not_authorized"
        current = current.binding_target
    return None


async def session_capabilities(app: Any, principal: Any, workspace: str, session_id: str,
                               run_id: str | None = None) -> dict[str, Any]:
    # This is the same owner/project authorization used by the Session APIs.
    await app.sessions.get(principal, workspace, session_id)

    async def load(conn: Any) -> dict[str, Any]:
        row = (await conn.execute(select(sessions).where(
            sessions.c.id == session_id,
        ))).mappings().one()
        if row["owner_id"] != principal.principal_id:
            raise ServiceError("not_found", 404)
        binding = (await conn.execute(select(sandbox_session_bindings).where(
            sandbox_session_bindings.c.session_id == session_id,
        ))).mappings().first()
        project_id = binding["project_id"] if binding else None
        access = (await resolve_project_access(conn, principal, project_id)
                  if project_id else None)
        saved = (await conn.execute(select(session_execution_environments).where(
            session_execution_environments.c.session_id == session_id,
        ))).mappings().first() if app.store.schema_version >= 26 else None
        peer = (await conn.execute(select(execution_segments).where(
            execution_segments.c.session_id == session_id,
        ))).mappings().first() if app.store.schema_version >= 25 else None
        execution = None
        if peer:
            if app.store.schema_version >= 28:
                from krim_agent.collaboration.execution.phases import phase_history

                execution = (await conn.execute(select(phase_history).where(
                    phase_history.c.segment_id == peer["id"],
                ).order_by(phase_history.c.created_at.desc()).limit(1))).mappings().first()
            else:
                execution = (await conn.execute(select(execution_deliveries).where(
                    execution_deliveries.c.segment_id == peer["id"],
                ).order_by(execution_deliveries.c.created_at.desc()).limit(1))).mappings().first()
        selected_run = run_id
        if selected_run is None:
            selected_run = await conn.scalar(select(turns.c.run_id).where(
                turns.c.session_id == session_id, turns.c.run_id.is_not(None),
            ).order_by(turns.c.ordinal.desc()).limit(1))
        account_sources_configured = False
        if selected_run is not None:
            belongs = await conn.scalar(select(turns.c.id).where(
                turns.c.session_id == session_id, turns.c.run_id == selected_run,
            ))
            if belongs is None:
                raise ServiceError("not_found", 404)
            if app.store.schema_version >= 12:
                mcp = (await conn.execute(select(turn_mcp).where(
                    turn_mcp.c.turn_id == belongs,
                ))).mappings().first()
                if mcp is not None:
                    snapshot = mcp["snapshot"]
                    if (not isinstance(snapshot, dict)
                            or fingerprint(snapshot) != mcp["fingerprint"]
                            or not isinstance(snapshot.get("connections"), list)):
                        raise ServiceError("facts_corrupt")
                    # Inspect only the sealed snapshot's presence, not secrets.
                    account_sources_configured = bool(snapshot["connections"])
        memory = (await app.extensions.memory_access(
            conn, principal, workspace, session_id, project_id=project_id,
        )) if app.extensions is not None else {"enabled": False}
        model_control = await conn.scalar(select(session_controls.c.id).where(
            session_controls.c.session_id == session_id,
            session_controls.c.kind == "model_selection",
            session_controls.c.status == "completed",
        ).limit(1))
        return {"row": dict(row), "project_id": project_id, "access": access,
                "has_model_control": model_control is not None,
                "memory_enabled": memory["enabled"],
                "account_sources_configured": account_sources_configured,
                "saved": dict(saved) if saved else None, "peer": dict(peer) if peer else None,
                "execution": dict(execution) if execution else None,
                "run_id": selected_run, "mode": await get_mode(conn, session_id)}

    facts = await session_sql.read(app.store, load)
    row, saved = facts["row"], facts["saved"]
    frozen = saved["snapshot"]["decision"] if saved else None
    current_error = None
    try:
        await session_sql.read(app.store, lambda conn: app.environments.check_session(
            conn, principal, session_id,
        ))
    except ServiceError as error:
        current_error = error.code
    binding_error = None
    try:
        binding = await app.service.binding_for_target(
            row["target_key"], row["target"], owner_id=row["owner_id"],
        )
        if binding is not None:
            binding.assert_current()
    except ServiceError as error:
        binding, binding_error = None, error.code
    agent = AgentVersion.model_validate(facts["peer"]["agent"]) if facts["peer"] else None
    claim = (DeliveryClaim.model_validate(facts["execution"]["claim"])
             if facts["execution"] else None)
    grant = claim.delivery.grant if claim else None
    source_error = None
    if claim is not None and app.collaboration is not None:
        try:
            await session_sql.read(app.store, lambda conn:
                app.collaboration.execution.recheck_capability_source(conn, claim))
        except ServiceError as error:
            source_error = error.code
    configured_role = None
    if agent is not None and app.collaboration is not None:
        latest = await app.collaboration.agents.get(
            principal, workspace, agent.agent.agent_id,
        )
        configured_role = latest.configuration.model_dump(mode="json")

    async def unavailable_scope(_invocation: Invocation) -> SessionToolScope:
        # The read model composes definitions only, never an executable scope.
        raise ServiceError("permission_denied", 403)

    assembled = None
    resources = None
    if binding is not None:
        try:
            assembled, _catalog, resources = assemble_run_catalog(
                binding.loop.executor, resolve=unavailable_scope, host=app.tool_runtime,
            )
        except ServiceError as error:
            binding_error = error.code
    resource_sources = (any(not connection.closed
                            and getattr(connection, "supports_resources", True)
                            for connection in resources._bindings.values())
                        if resources is not None else False)
    readonly_names = trusted_readonly_names(
        (spec for spec, _ in assembled.registry._frozen) if assembled is not None else (),
        resources._bindings.values() if resources is not None else (),
    )
    tool_rows = []
    supported_project = []
    eligible = []
    for spec, _ in assembled.registry._frozen if assembled is not None else ():
        reason = current_error or binding_error or (
            "source_not_authorized" if source_error is not None else None
        )
        native_project = project_tool(spec)
        if native_project:
            supported_project.append(spec.name)
            if facts["project_id"] is None:
                reason = "project_not_associated"
            elif frozen is not None and frozen.get("identity", {}).get("discussion_only") is True:
                reason = frozen.get("unavailable") or "environment_not_ready"
        reason = reason or ceiling_reason(spec, agent, grant)
        if (frozen is not None and frozen.get("identity", {}).get("discussion_only") is True
                and spec.name in {"spawn_agent", "send_message"}):
            reason = frozen.get("unavailable") or "environment_not_ready"
        if spec.name.startswith("memory_") and not facts["memory_enabled"]:
            reason = reason or "feature_not_enabled"
        if spec.name == "view_image" and not (
            isinstance(binding.loop.provider, OpenAICompatibleProvider)
            and binding.loop.provider.config.allow_images
        ):
            reason = reason or "model_images_unavailable"
        readonly = is_readonly(spec, readonly_names)
        if (reason is None and facts["access"] is not None
                and facts["access"].access != "write" and not readonly
                and spec.capability not in {"session_read", "session_state"}):
            reason = "project_readonly"
        # Closed/unopened connections are not usable resource sources. Reading
        # this configuration view never opens them or decrypts credentials.
        if spec.name in MCP_RESOURCES and not resource_sources:
            reason = reason or ("mcp_connection_not_opened"
                                if facts["account_sources_configured"]
                                else "requires_mcp_resource_source")
        if reason is None:
            eligible.append(spec.name)
        tool_rows.append({
            "name": spec.name, "fingerprint": spec.fingerprint,
            "definition_source": "configured_assembly",
            "kind": "environment" if native_project else "shared",
            "eligible": reason is None, "unavailable_reason": reason,
            "approval": ("policy_evaluated_at_call" if not readonly
                         and spec.capability not in {"session_read", "session_state"}
                         else "not_required"),
        })
    registered = {item["name"] for item in tool_rows}
    for name in sorted(set(SESSION_CAPABILITIES) | set(PROJECT_CAPABILITIES) | {
        "web_search", "web_fetch",
    }):
        if name in registered:
            continue
        if current_error or binding_error:
            reason = current_error or binding_error
        elif source_error is not None:
            reason = "source_not_authorized"
        elif name in SUBAGENT_CAPABILITIES and app.subagents is None:
            reason = "feature_not_enabled"
        elif name.startswith("collab_") and app.collaboration is None:
            reason = "feature_not_enabled"
        elif name.startswith("web_"):
            reason = "web_service_not_configured"
        elif facts["project_id"] is None:
            reason = "project_not_associated"
        else:
            reason = "not_provided_by_environment"
        tool_rows.append({"name": name, "kind": "unavailable", "eligible": False,
                          "unavailable_reason": reason})
    def model_view(target: dict[str, Any]) -> dict[str, Any]:
        config = target.get("provider", {}).get("config", {})
        model = {name: config[name] for name in ("model", "reasoning_effort", "thinking")
                 if name in config}
        gateway = frozen_gateway_marker(target)
        if gateway:
            model["selection"] = gateway["selection"]
            model["gateway_revision"] = gateway["revision"]
        return model

    catalog = None
    if app.model_gateways is not None:
        document = await app.model_gateways.get(principal.principal_id)
        catalog = {
            "revision": document.revision,
            "default_selection": (document.default_selection.model_dump(mode="json")
                                  if document.default_selection else None),
            "gateways": [{"gateway_id": gateway.gateway_id, "name": gateway.name,
                          "models": [model.model_dump(mode="json") for model in gateway.models]}
                         for gateway in document.gateways],
        }
    model = model_view(row["target"])
    marker = frozen_gateway_marker(row["target"])
    run_model = None
    run_status = None
    if facts["run_id"] is not None:
        run = await app.store.snapshot(facts["run_id"])
        run_model = model_view(run.target)
        run_status = run.run.status
    selection_origin = saved["snapshot"].get("model_selection_source") if saved else None
    model_source = ("role" if agent and agent.model_selection else
                    "session" if marker and (selection_origin == "explicit"
                                              or facts["has_model_control"]) else
                    "account_default" if marker and selection_origin == "inherited" else
                    "frozen" if marker else "host")
    last_request = None
    pending = []
    if facts["run_id"] is not None:
        async def events(conn: Any) -> list[Any]:
            return list((await conn.execute(select(run_events.c.kind, run_events.c.data).where(
                run_events.c.run_id == facts["run_id"],
                run_events.c.kind.in_(("model_start", "approval_request", "approval_reply",
                                      "execution_policy_allow")),
            ).order_by(run_events.c.seq))).mappings())
        records = await session_sql.read(app.store, events)
        answered = {event["data"].get("call_id") for event in records
                    if event["kind"] in {"approval_reply", "execution_policy_allow"}}
        for event in records:
            if event["kind"] == "model_start" and "tool_snapshot" in event["data"]:
                last_request = event["data"]["tool_snapshot"]
            if event["kind"] == "approval_request" and event["data"].get("call_id") not in answered:
                pending.append({key: event["data"].get(key)
                                for key in ("call_id", "name", "request_id", "arguments",
                                            "arguments_hash", "tool_hash", "expires_at")})
    if last_request is not None:
        by_name = {item["name"]: item for item in tool_rows}
        for definition in last_request["tools"]:
            name = definition["name"]
            if name in by_name:
                by_name[name]["last_model_fingerprint"] = definition["fingerprint"]
            else:
                # A historical account tool is visible as a fact, not as newly
                # executable authority without opening/rechecking its runtime.
                tool_rows.append({
                    "name": name, "kind": "last_request", "eligible": False,
                    "last_model_fingerprint": definition["fingerprint"],
                    "unavailable_reason": "requires_runtime_recheck",
                })
    return {
        "schema_version": "execution-capabilities/1", "session_id": session_id,
        "project_id": facts["project_id"], "environment": frozen,
        "environment_label": ("项目未配置执行环境"
                              if frozen and frozen["kind"] == "none"
                              and facts["project_id"] is not None
                              else LABELS[frozen["kind"]] if frozen else "历史冻结运行环境"),
        "environment_unavailable_reason": frozen.get("unavailable") if frozen else None,
        "binding_error": current_error or binding_error or source_error,
        "source_error": source_error,
        "role": (agent.model_dump(mode="json") if agent else None),
        "configured_role": configured_role, "model_catalog": catalog,
        "configured_model": (configured_role.get("model_selection")
                             if configured_role is not None
                             else marker["selection"] if marker else None),
        "model_source": model_source,
        "session_frozen_model": model, "run_frozen_model": run_model,
        "run_id": facts["run_id"], "run_status": run_status,
        "context": {"source": "session.context_policy", "policy": row["context_policy"]},
        "environment_tools": (sorted(supported_project)
                              if facts["project_id"] is not None
                              and (frozen is None or frozen["kind"] != "none") else []),
        "role_tool_ceiling": list(agent.tools) if agent and agent.tools is not None else None,
        "source_tool_ceiling": list(grant.tools) if grant and grant.tools is not None else None,
        "policy_eligible_tools": sorted(eligible), "tools": tool_rows,
        "last_model_request_tools": last_request,
        "pending_approvals": pending if run_status == "awaiting" else [],
        "execution_policy": facts["mode"],
    }
