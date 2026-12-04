"""Model preparation and tool calls retain distinct producer-owned authority."""

import asyncio
from types import SimpleNamespace

import pytest

from krim_agent.contracts import ServiceError
from krim_agent.runtime.session_tools import SessionToolHost
from krim_agent.tools.core import Invocation
from krim_agent.tools.pipeline import _calling, _producing


class Store:
    def __init__(self):
        self.record = {
            "session_id": "session", "workspace_id": "local", "owner_id": "local",
            "session_status": "open", "turn_id": "turn", "turn_status": "running",
            "stop_requested": False, "run_status": "running", "project_id": None,
        }

    async def work_read(self, _read):
        return dict(self.record)


def setup():
    task = asyncio.current_task()
    runtime = SimpleNamespace(closed=False, tasks={"run": task}, _cancelled=set())
    host = SessionToolHost(Store())
    host.runtime = runtime
    return host, runtime, task


@pytest.mark.asyncio
async def test_preparation_requires_the_exact_registered_live_producer():
    host, runtime, task = setup()
    with pytest.raises(ServiceError, match="permission_denied"):
        await host.by_run("run")
    with _producing(runtime, "run", task):
        scope = await host.by_run("run")
        assert (scope.run_id, scope.session_id, scope.actor.principal_id) == (
            "run", "session", "local",
        )
        scope.check()
        with pytest.raises(ServiceError, match="permission_denied"):
            await host.by_run("another-run")
        runtime._cancelled.add("run")
        with pytest.raises(ServiceError, match="permission_denied"):
            scope.check()
        runtime._cancelled.clear()
    with pytest.raises(ServiceError, match="permission_denied"):
        scope.check()


@pytest.mark.asyncio
async def test_tool_resolver_cannot_be_replaced_by_a_fabricated_invocation():
    host, runtime, task = setup()
    call = Invocation("run", "call", "span", 0, "plan_read", "{}", "a" * 64)
    forged = Invocation("run", "other", "span", 0, "plan_read", "{}", "a" * 64)
    with _producing(runtime, "run", task):
        # Model preparation has producer authority, not tool-call authority.
        await host.by_run("run")
        with pytest.raises(ServiceError, match="permission_denied"):
            await host.resolve(call)
        with _calling(call):
            scope = await host.resolve(call)
            scope.check()
            with pytest.raises(ServiceError, match="permission_denied"):
                await host.resolve(forged)
        with pytest.raises(ServiceError, match="permission_denied"):
            scope.check()


@pytest.mark.asyncio
@pytest.mark.parametrize("field,value,code", [
    ("stop_requested", True, "cancelled"),
    ("run_status", "awaiting", "cancelled"),
    ("session_status", "closed", "session_closed"),
    ("owner_id", "someone-else", "unauthorized"),
])
async def test_preparation_rechecks_current_session_and_run(field, value, code):
    host, runtime, task = setup()
    host.store.record[field] = value
    with _producing(runtime, "run", task):
        with pytest.raises(ServiceError, match=code):
            await host.by_run("run")


async def test_scope_hook_keeps_model_and_tool_producer_fences():
    host, runtime, task = setup()
    checked = []

    async def authorize(scope):
        scope.check()
        checked.append((scope.run_id, scope.turn_id))

    host.authorize_scope = authorize
    with pytest.raises(ServiceError, match="permission_denied"):
        await host.by_run("run")
    assert checked == []
    call = Invocation("run", "call", "span", 0, "plan_read", "{}", "a" * 64)
    with _producing(runtime, "run", task):
        await host.authorize_model_request("run")
        with _calling(call):
            await host.resolve(call)
    assert checked == [("run", "turn"), ("run", "turn")]


async def test_scope_hook_denial_applies_to_parked_policy_without_execution_authority():
    host, runtime, task = setup()
    host.store.record["run_status"] = "awaiting"
    checked = []

    async def authorize(scope):
        scope.check()
        checked.append(scope.run_id)
        raise ServiceError("permission_denied", 403)

    host.authorize_scope = authorize
    with pytest.raises(ServiceError, match="permission_denied"):
        await host.policy_scope("run")
    assert checked == ["run"]
    with pytest.raises(ServiceError, match="permission_denied"):
        await host.by_run("run")
    assert checked == ["run"]


async def test_scope_hook_cannot_return_after_producer_revocation():
    host, runtime, task = setup()

    async def authorize(scope):
        runtime._cancelled.add(scope.run_id)

    host.authorize_scope = authorize
    with _producing(runtime, "run", task):
        with pytest.raises(ServiceError, match="permission_denied"):
            await host.by_run("run")


async def test_unconfigured_model_hook_preserves_legacy_non_session_runs():
    host, runtime, task = setup()
    # An absent optional domain checker does not introduce session requirements.
    await host.authorize_model_request("not-a-session-run")


class TransactionStore(Store):
    schema_version = 26

    def __init__(self):
        super().__init__()
        self.transactions = 0
        self.active = False
        self.connection = None
        self.revoked = False

    async def work_read(self, read):
        store = self

        class Connection:
            async def execute(self, statement):
                value = (None if "sandbox_session_bindings" in str(statement)
                         else dict(store.record))
                return SimpleNamespace(mappings=lambda: SimpleNamespace(first=lambda: value))

        self.transactions += 1
        self.connection = Connection()
        self.active = True
        try:
            return await read(self.connection)
        finally:
            self.active = False


async def test_environment_reuses_scope_connection_but_each_authorization_reads_again():
    store = TransactionStore()
    host = SessionToolHost(store)
    task = asyncio.current_task()
    runtime = SimpleNamespace(closed=False, tasks={"run": task}, _cancelled=set())
    host.runtime = runtime
    seen = []

    async def environment(conn, scope):
        assert conn is store.connection and store.active
        scope.check()
        seen.append(("environment", store.transactions))
        if store.revoked:
            raise ServiceError("permission_denied", 403)

    async def source(scope):
        assert not store.active
        scope.check()
        seen.append(("source", store.transactions))

    host.environment_check_in_transaction = environment
    host.authorize_scope = source
    with _producing(runtime, "run", task):
        await host.authorize_model_request("run")
        # Represents a change while waiting for the model permit: the second
        # call must run a new transaction and cannot reuse the first decision.
        store.revoked = True
        with pytest.raises(ServiceError, match="permission_denied"):
            await host.authorize_model_request("run")
    assert store.transactions == 2
    assert seen == [("environment", 1), ("source", 1), ("environment", 2)]


async def test_transaction_environment_hook_cannot_outlive_producer_revocation():
    store = TransactionStore()
    host = SessionToolHost(store)
    task = asyncio.current_task()
    runtime = SimpleNamespace(closed=False, tasks={"run": task}, _cancelled=set())
    host.runtime = runtime

    async def environment(conn, scope):
        assert conn is store.connection and store.active
        runtime._cancelled.add(scope.run_id)

    host.environment_check_in_transaction = environment
    with _producing(runtime, "run", task):
        with pytest.raises(ServiceError, match="permission_denied"):
            await host.by_run("run")
    assert store.transactions == 1


async def test_transaction_environment_hook_preserves_exact_tool_call_ownership():
    store = TransactionStore()
    host = SessionToolHost(store)
    task = asyncio.current_task()
    runtime = SimpleNamespace(closed=False, tasks={"run": task}, _cancelled=set())
    host.runtime = runtime
    checked = []

    async def environment(conn, scope):
        assert conn is store.connection and store.active
        checked.append(scope.run_id)
        scope.check()

    host.environment_check_in_transaction = environment
    call = Invocation("run", "call", "span", 0, "plan_read", "{}", "a" * 64)
    forged = Invocation("run", "other", "span", 0, "plan_read", "{}", "a" * 64)
    with _producing(runtime, "run", task), _calling(call):
        with pytest.raises(ServiceError, match="permission_denied"):
            await host.resolve(forged)
        scope = await host.resolve(call)
        scope.check()
    assert checked == ["run"] and store.transactions == 1


async def test_paired_source_and_environment_share_each_fresh_transaction():
    store = TransactionStore()
    host = SessionToolHost(store)
    task = asyncio.current_task()
    runtime = SimpleNamespace(closed=False, tasks={"run": task}, _cancelled=set())
    host.runtime = runtime
    seen = []

    async def environment(conn, scope):
        assert conn is store.connection and store.active
        scope.check()
        seen.append(("environment", store.transactions))

    async def source(conn, scope):
        assert conn is store.connection and store.active
        scope.check()
        seen.append(("source", store.transactions))
        if store.revoked:
            raise ServiceError("permission_denied", 403)

    async def legacy_source(scope):
        await store.work_read(lambda conn: source(conn, scope))

    host.environment_check_in_transaction = environment
    host.bind_scope_authorizer(legacy_source, in_transaction=source)
    assert host.authorize_scope is legacy_source
    with _producing(runtime, "run", task):
        await host.authorize_model_request("run")
        store.revoked = True
        with pytest.raises(ServiceError, match="permission_denied"):
            await host.authorize_model_request("run")
    assert store.transactions == 2
    assert seen == [("source", 1), ("environment", 1), ("source", 2)]


async def test_peer_environment_result_is_reused_only_for_this_scope_transaction():
    store = TransactionStore()
    host = SessionToolHost(store)
    task = asyncio.current_task()
    runtime = SimpleNamespace(closed=False, tasks={"run": task}, _cancelled=set())
    host.runtime = runtime
    seen = []

    async def environment(conn, scope):
        assert conn is store.connection and store.active
        seen.append(("environment", store.transactions))
        if store.revoked:
            raise ServiceError("permission_denied", 403)

    async def source(conn, scope):
        assert conn is store.connection and store.active
        scope.check()
        seen.append(("source", store.transactions))
        await environment(conn, scope)
        return True

    async def legacy_source(scope):
        await store.work_read(lambda conn: source(conn, scope))

    host.environment_check_in_transaction = environment
    host.bind_scope_authorizer(legacy_source, in_transaction=source)
    with _producing(runtime, "run", task):
        await host.authorize_model_request("run")
        store.revoked = True
        with pytest.raises(ServiceError, match="permission_denied"):
            await host.authorize_model_request("run")
    assert store.transactions == 2
    assert seen == [("source", 1), ("environment", 1), ("source", 2), ("environment", 2)]


async def test_replacing_legacy_source_hook_does_not_reuse_its_old_transaction_pair():
    store = TransactionStore()
    host = SessionToolHost(store)
    task = asyncio.current_task()
    runtime = SimpleNamespace(closed=False, tasks={"run": task}, _cancelled=set())
    host.runtime = runtime
    seen = []

    async def environment(conn, scope):
        assert conn is store.connection and store.active
        scope.check()
        seen.append("environment")

    async def original(scope):
        raise AssertionError("replaced source hook must not run")

    async def original_transaction(conn, scope):
        raise AssertionError("the replaced hook's transaction pair must not run")

    async def replacement(scope):
        assert not store.active
        scope.check()
        seen.append("replacement")

    host.environment_check_in_transaction = environment
    host.bind_scope_authorizer(original, in_transaction=original_transaction)
    host.authorize_scope = replacement
    with _producing(runtime, "run", task):
        await host.authorize_model_request("run")
    assert seen == ["environment", "replacement"] and store.transactions == 1
