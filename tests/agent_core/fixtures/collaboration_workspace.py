"""S6共享工作区夹具：真实StorageBroker文件语义 + 本地stub命令runner。

文件读写、CAS（expected_generation/expected_sha256）、写租约、检查点、
配额记账全部走真实StorageBroker：FakeXfs按真实目录树模拟XFS project配额，
os.chown跳过仅因测试非root。仅容器命令runner替换为在真实项目content目录内
直接执行argv的本地subprocess，用于覆盖shell与文件工具的交叉；不复制任何
生产授权、锁或会计逻辑。
"""
from __future__ import annotations

import asyncio
import base64
import subprocess
import threading
import time
from contextlib import asynccontextmanager
from types import SimpleNamespace
from typing import Any

from test_quota_retirement_adapter import FakeXfs

from krim_agent.contracts import ServiceError
from krim_agent.sandbox import broker as broker_module
from krim_agent.sandbox import jobs as jobs_module
from krim_agent.sandbox import service as service_module
from krim_agent.sandbox.broker import StorageBroker
from krim_agent.sandbox.configuration import SandboxConfiguration

IMAGE = "sha256:" + "f" * 64


def _cancelled_receipt() -> dict[str, Any]:
    return {
        "executor_started": True, "exit_code": 143, "stdout": "", "stderr": "",
        "output_complete": True, "cleanup": "clean", "code": "cancelled",
    }


class LocalRunner:
    """替换RunscRunner：同一content目录直接执行argv；只少容器隔离。"""

    def __init__(self, image: str, installation_id: str, runtime: Any = None) -> None:
        self.image = image
        self.identity = image
        self.runtime = runtime
        self.runtime_fingerprint = None
        self.executions: list[dict[str, Any]] = []

    def remove(self, operation_id: str) -> None:
        """RunscRunner.remove对应：本地runner无容器可删，仅在作业完成后被调用。"""
        return None

    def stop(self, operation_id: str) -> dict[str, Any]:
        """本夹具场景不触发restart/reconcile停止路径；显式不支持，
        不伪造停止证据（有活进程必须由run/cancel真实等待退出）。"""
        raise NotImplementedError(
            "LocalRunner.stop未实现：本夹具不覆盖broker restart/reconcile路径"
        )

    def run(
        self,
        operation_id: str,
        content: Any,
        argv: list[str],
        wall: int,
        cancel: threading.Event,
        phase: Any,
    ) -> dict[str, Any]:
        if type(wall) is not int or not 1 <= wall <= 60:
            raise ServiceError("invalid_input", 422)
        phase("started", {"executor_started": True})
        if cancel.is_set():
            return _cancelled_receipt()
        started = time.monotonic()
        timed_out = False
        self.executions.append({"operation_id": operation_id, "argv": list(argv)})
        process = subprocess.Popen(
            argv, cwd=str(content), stdout=subprocess.PIPE, stderr=subprocess.PIPE
        )
        exit_code: int | None = None
        cancelled = False
        while True:
            exit_code = process.poll()
            if exit_code is not None:
                break
            if cancel.wait(0.05):
                cancelled = True
                process.terminate()
                try:
                    process.wait(5)
                except subprocess.TimeoutExpired:
                    process.kill()
                    process.wait(5)
                exit_code = process.poll()
                break
            if time.monotonic() - started > wall:
                timed_out = True
                process.kill()
                process.wait(5)
                exit_code = process.poll()
                break
        stdout, stderr = process.communicate()
        if cancelled:
            return {
                "executor_started": True, "exit_code": exit_code,
                "stdout": base64.b64encode(stdout).decode(),
                "stderr": base64.b64encode(stderr).decode(),
                "output_complete": True, "cleanup": "clean", "code": "cancelled",
            }
        return {
            "executor_started": True,
            "exit_code": exit_code,
            "stdout": base64.b64encode(stdout).decode(),
            "stderr": base64.b64encode(stderr).decode(),
            "output_complete": not timed_out,
            "cleanup": "clean",
            "code": "wall_exceeded" if timed_out else None,
        }


class LocalBrokerClient:
    """进程内BrokerClient适配：dispatch即真实服务器入口，无RPC捷径。"""

    def __init__(self, broker: StorageBroker) -> None:
        self.broker = broker

    async def call(self, action: str, **arguments: Any) -> dict[str, Any]:
        return await asyncio.to_thread(self.broker.dispatch, action, dict(arguments))


@asynccontextmanager
async def workspace_application(tmp_path: Any, monkeypatch: Any, provider: Any):
    """真实sandbox绑定的collaboration应用：共享项目已登记并provision。"""
    mount, state = tmp_path / "broker-mount", tmp_path / "broker-state"
    mount.mkdir(mode=0o700)
    state.mkdir(mode=0o700)
    monkeypatch.setattr(broker_module, "XfsAccounts", FakeXfs)
    monkeypatch.setattr(broker_module.os, "chown", lambda *a, **k: None)
    monkeypatch.setattr(jobs_module, "RunscRunner", LocalRunner)
    holder: dict[str, LocalBrokerClient] = {}
    monkeypatch.setattr(service_module, "BrokerClient", lambda *a, **k: holder["client"])
    broker = StorageBroker(mount, state, image=IMAGE)
    holder["client"] = LocalBrokerClient(broker)
    from test_account_api import initialize

    database = tmp_path / "workspace.sqlite"
    token = await initialize(database)
    from krim_agent.collaboration.configuration import CollaborationConfiguration
    from krim_agent.composition import open_application
    from krim_agent.config import Settings

    app = await open_application(
        database,
        settings=Settings(database=database, run_timeout=240, tool_timeout=120),
        provider=provider,
        sandbox_configuration=SandboxConfiguration(
            broker_socket=tmp_path / "broker.sock", command_image=IMAGE
        ),
        collaboration_configuration=CollaborationConfiguration(enabled=True),
    )
    try:
        actor = app.identities.authenticate("Bearer " + str(token))
        workspace = actor.memberships[0].workspace_id
        project = await app.sandbox.create_project(
            actor, {"workspace_id": workspace, "title": "S6共享工作区"},
            request_key="s6-project",
        )
        await app.sandbox.provision(
            actor, project_id=project["project_id"], request_key="s6-prepare"
        )
        yield SimpleNamespace(
            app=app, actor=actor, workspace=workspace, project=project, broker=broker,
            runner=broker.jobs.runners["python"],
            content_dir=(
                broker.environments / project["environment_id"]
                / "projects" / project["project_id"] / "content"
            ),
        )
    finally:
        await asyncio.wait_for(app.close(), 90)
        broker.close()
