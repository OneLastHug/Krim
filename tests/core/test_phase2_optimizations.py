"""Regression tests for Phase 2 architecture optimizations (Batch 2A & 2B)."""

from __future__ import annotations

import asyncio
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from krim_agent.account_mcp.contracts import SecretContext
from krim_agent.account_mcp.secrets import AuthenticatedSecretVault, MasterKeyring
from krim_agent.account_mcp.service import AccountMCPService
from krim_agent.api.boundary import _parse_trusted_proxies, extract_client_address
from krim_agent.contracts import RunRequest, ServiceError
from krim_agent.dev_browser.host_bridge import PreviewConnectBridge
from krim_agent.development.browser_worker import BrowserWorkers
from krim_agent.development.configuration import (
    DevelopmentBrowserConfiguration,
    DevelopmentConfiguration,
    DevelopmentListenerConfiguration,
    DevelopmentPreviewConfiguration,
)
from krim_agent.evaluation.domain import Budget, CaseSpec, DatasetSpec
from krim_agent.evaluation.kernel import EvalKernel
from krim_agent.evaluation.scale_store import capacity as scale_capacity
from krim_agent.mcp.types import MCPServerConfig
from krim_agent.providers.types import ModelProgress, ModelText, ModelToolInput
from krim_agent.runtime.model_step import ModelStep
from krim_agent.storage.sqlite import SQLiteStore


@pytest.mark.asyncio
async def test_wal_read_does_not_block_on_write_lock(tmp_path: Path) -> None:
    """Holding store.lock for a write must not block concurrent read-only queries."""
    store = await SQLiteStore.open(tmp_path / "wal_rw.db")
    try:
        req = RunRequest(text="hello", request_key="req-wal-rw-1", target="target-http")
        view, created = await store.begin(req, {"target_key": "target-http", "tools": []})
        assert created is True

        async with store.lock:
            snap, page, found = await asyncio.wait_for(
                asyncio.gather(
                    store.snapshot(view.id),
                    store.event_page(view.id, 0, 16),
                    store.by_key("req-wal-rw-1"),
                ),
                timeout=3.0,
            )
            assert snap.run.id == view.id
            assert page.event_count >= 1
            assert found is not None and found.id == view.id
    finally:
        await store.close()


@pytest.mark.asyncio
async def test_snapshots_batch_fetches_and_isolates_missing_runs(tmp_path: Path) -> None:
    store = await SQLiteStore.open(tmp_path / "batch.db")
    try:
        r1, _ = await store.begin(
            RunRequest(text="one", request_key="batch-1", target="target-http"),
            {"target_key": "target-http", "tools": []},
        )
        r2, _ = await store.begin(
            RunRequest(text="two", request_key="batch-2", target="target-http"),
            {"target_key": "target-http", "tools": []},
        )
        await store.append(r1.id, "text", {"text": "alpha"}, event_id="ev-1")
        await store.append(r2.id, "text", {"text": "beta"}, event_id="ev-2")

        snaps, errors = await store.snapshots_batch([r1.id, "missing-run-id", r2.id, r1.id])
        assert set(snaps.keys()) == {r1.id, r2.id}
        assert "missing-run-id" in errors
        assert errors["missing-run-id"].code == "not_found"
        assert any(e.kind == "text" and e.data.get("text") == "alpha" for e in snaps[r1.id].events)
        assert any(e.kind == "text" and e.data.get("text") == "beta" for e in snaps[r2.id].events)
    finally:
        await store.close()


@pytest.mark.asyncio
async def test_model_step_fast_validation_rejects_corrupt_constructed_chunks() -> None:
    """Fast scalar checks on ModelText/ModelProgress/ModelToolInput still reject invalid chunks."""

    class _BadStreamProvider:
        def __init__(self, chunk: Any) -> None:
            self._chunk = chunk

        async def stream(self, *_args: Any, **_kwargs: Any) -> Any:
            yield self._chunk

    async def _noop_emit(_kind: str, _data: dict[str, Any]) -> None:
        return None

    for bad_chunk in (
        ModelText.model_construct(kind="text", text=123),
        ModelProgress.model_construct(kind="progress", phase="bogus", argument_bytes=0),
        ModelProgress.model_construct(kind="progress", phase="text", argument_bytes=-1),
        ModelToolInput.model_construct(
            kind="tool_input", id="", name="x", delta="", complete=False, arguments=None
        ),
    ):
        step = ModelStep(
            provider=_BadStreamProvider(bad_chunk),  # type: ignore[arg-type]
            emit=_noop_emit,
            check=lambda: None,
            max_steps=1,
            max_output=None,
            deadline=None,
            workspace=False,
            stream_check=lambda: None,
        )
        with pytest.raises(ServiceError) as exc:
            await step.call(
                messages=[],
                tools=[],
                max_group=1,
                remaining_tools=1,
            )
        assert exc.value.code == "provider_event"


def test_development_config_allows_non_privileged_preview_port_and_browser_pool(
    tmp_path: Path,
) -> None:
    ca = tmp_path / "ca.pem"
    seccomp = tmp_path / "seccomp.json"
    cfg = DevelopmentConfiguration(
        image_id="sha256:" + "a" * 64,
        broker_environments_root=tmp_path / "envs",
        private_state_root=tmp_path / "private",
        preview=DevelopmentPreviewConfiguration(
            control_origin="https://control.example",
            control_cookie_domain="control.example",
            preview_domain="preview.example",
            listener=DevelopmentListenerConfiguration(
                preview_port=8443,
                control_certificate=ca,
                preview_certificate=ca,
                control_private_key=tmp_path / "k.pem",
                preview_private_key=tmp_path / "k.pem",
            ),
        ),
        browser=DevelopmentBrowserConfiguration(
            image_id="sha256:" + "b" * 64,
            ca_path=ca,
            ca_sha256="c" * 64,
            seccomp_path=seccomp,
            max_concurrent_browsers=4,
        ),
    )
    assert cfg.browser is not None
    assert cfg.browser.max_concurrent_browsers == 4
    assert cfg.preview is not None and cfg.preview.listener is not None
    assert cfg.preview.listener.preview_port == 8443

    async def _noop() -> None:
        return None

    bridge = PreviewConnectBridge(
        "/run/krim-browser/s/bridge.sock",
        "p-" + "a" * 40 + ".preview.example",
        _noop,
        expected_uid=1000,
        expected_gid=1000,
        preview_port=8443,
    )
    assert bridge.preview_port == 8443

    workers = BrowserWorkers(
        SimpleNamespace(),  # type: ignore[arg-type]
        cfg.browser,
        preview_port=8443,
    )
    assert workers.preview_port == 8443
    assert workers.configuration.max_concurrent_browsers == 4


def test_eval_kernel_and_scale_capacity_support_configured_concurrency() -> None:
    kernel = EvalKernel(
        SimpleNamespace(),  # type: ignore[arg-type]
        max_active_tasks=4,
        max_active_per_scope=2,
        max_trial_concurrency=4,
    )
    assert kernel.max_active_tasks == 4
    assert kernel.max_active_per_scope == 2
    assert kernel.max_trial_concurrency == 4

    ds = DatasetSpec(
        name="scale-test",
        version="1",
        cases=[CaseSpec(case_id="c1", instruction="hello", files={})],
    )
    # Default max_concurrency=2 still rejects concurrency=4 for backwards compatibility.
    with pytest.raises(ServiceError) as default_err:
        scale_capacity(ds, Budget(repetitions=1, concurrency=4))
    assert default_err.value.code == "invalid_input"
    # Explicit higher max_concurrency admits concurrency=4.
    info = scale_capacity(ds, Budget(repetitions=1, concurrency=4), max_concurrency=4)
    assert info["schema_version"] == "neutral-capacity/2"


@pytest.mark.asyncio
async def test_account_mcp_connection_pool_reuses_and_evicts(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = await SQLiteStore.open(tmp_path / "mcp_pool.db")
    connect_calls = 0
    close_calls = 0

    class _FakeMCPConnection:
        def __init__(self, config: MCPServerConfig, *, egress_policy: Any = None) -> None:
            self.config = config
            self.egress_policy = egress_policy
            self.closed = False

        async def connect(self) -> None:
            nonlocal connect_calls
            connect_calls += 1

        async def close(self) -> None:
            nonlocal close_calls
            if not self.closed:
                self.closed = True
                close_calls += 1

    monkeypatch.setattr("krim_agent.account_mcp.service.MCPConnection", _FakeMCPConnection)
    monkeypatch.setattr("krim_agent.account_mcp.service.mcp_tools", lambda _conn, **_kw: ())

    service = AccountMCPService(store, None, None, pool_idle_ttl=60.0, max_pooled_connections=4)
    server = MCPServerConfig(
        name="docs",
        transport="streamable_http",
        url="https://docs.example/mcp",
        allowed_hosts=frozenset({"docs.example"}),
    )
    try:
        conn1, key1 = await service._checkout_connection("user-1", server)
        assert connect_calls == 1
        assert key1 is not None
        await service._release_connections([(key1, conn1)])
        assert not conn1.closed
        assert close_calls == 0

        # Second checkout for the same principal & exact config reuses without reconnecting.
        conn2, key2 = await service._checkout_connection("user-1", server)
        assert conn2 is conn1
        assert key2 == key1
        assert connect_calls == 1
        await service._release_connections([(key2, conn2)])

        # Different principal never shares the pooled connection.
        conn3, key3 = await service._checkout_connection("user-2", server)
        assert conn3 is not conn1
        assert connect_calls == 2
        await service._release_connections([(key3, conn3)])

        # Evicting user-1 closes only user-1's pooled connection.
        await service.evict_principal("user-1")
        assert conn1.closed
        assert not conn3.closed
        assert close_calls == 1

        # Closing service closes remaining pooled connections.
        await service.close()
        assert conn3.closed
        assert close_calls == 2
    finally:
        await store.close()


@pytest.mark.asyncio
async def test_sqlite_online_backup_produces_consistent_readable_copy(tmp_path: Path) -> None:
    store = await SQLiteStore.open(tmp_path / "live.sqlite")
    try:
        req = RunRequest(text="backup check", request_key="backup-key-1", target="target-http")
        view, _ = await store.begin(req, {"target_key": "target-http", "tools": []})
        await store.append(view.id, "text", {"text": "persisted"}, event_id="ev-b1")

        backup_path = await store.backup_to(tmp_path / "backups" / "snapshot.sqlite")
        assert backup_path.exists()

        restored = await SQLiteStore.open(backup_path, readonly=True)
        try:
            snap = await restored.snapshot(view.id)
            assert snap.run.id == view.id
            assert any(e.data.get("text") == "persisted" for e in snap.events)
        finally:
            await restored.close()
    finally:
        await store.close()


def test_secret_vault_reencrypt_if_stale_rotates_retired_envelopes() -> None:
    ring1 = MasterKeyring.create(b"\x11" * 32)
    vault1 = AuthenticatedSecretVault(ring1)
    ctx = SecretContext("principal-1", "conn-1", 1, "mcp-credential")
    envelope1 = vault1.encrypt(ctx, b'{"Authorization":"Bearer tok"}')
    assert vault1.envelope_key_id(envelope1) == ring1.active_key_id

    unchanged, rotated_same = vault1.reencrypt_if_stale(ctx, envelope1)
    assert unchanged == envelope1
    assert rotated_same is False

    ring2 = ring1.rotate(b"\x22" * 32)
    vault2 = AuthenticatedSecretVault(ring2)
    envelope2, rotated = vault2.reencrypt_if_stale(ctx, envelope1)
    assert rotated is True
    assert vault2.envelope_key_id(envelope2) == ring2.active_key_id
    assert vault2.decrypt(ctx, envelope2) == b'{"Authorization":"Bearer tok"}'


def test_trusted_proxies_extracts_real_client_ip_and_blocks_spoofing() -> None:
    trusted = _parse_trusted_proxies(["127.0.0.1/32", "10.0.0.0/8"])
    # Untrusted peer cannot spoof X-Forwarded-For.
    assert extract_client_address("203.0.113.5", "198.51.100.1", trusted) == "203.0.113.5"
    # Trusted reverse proxy extracts right-most untrusted client IP.
    assert (
        extract_client_address("127.0.0.1", "198.51.100.9, 10.1.2.3", trusted) == "198.51.100.9"
    )
    # Attacker-prepended fake IP before real client is ignored because we walk right-to-left.
    assert (
        extract_client_address("10.0.0.5", "1.2.3.4, 198.51.100.77, 10.0.0.2", trusted)
        == "198.51.100.77"
    )
    # No trusted proxies configured always uses socket peer IP.
    assert extract_client_address("127.0.0.1", "198.51.100.9", ()) == "127.0.0.1"

