"""普通 Code 会话的真实部分失败恢复：命令先改文件再非零退出、同批成功项保留、
CAS 冲突重读后按当前摘要重应用。容器传输由 LocalExecutionPort 进程内替换，
终端授权/账本/文件 worker 保持真实；脚本模型离线，无真实外发。batch 场景
仅为缺失文件的 read 增加窄传输适配：把 ProjectBroker 直连时未经协议层转换的
FileNotFoundError 映射回真实 BrokerClient 的 not_found，不改变任何授权。"""

from __future__ import annotations

import asyncio
import hashlib
import json

from test_execution_environment_resolution import create_session, environment_application

from krim_agent.contracts import ServiceError
from krim_agent.providers.types import ModelText, ModelToolCall
from krim_agent.sessions.types import TurnRequest
from krim_agent.storage import execution_environments as sql


class ReadMappedBroker:
    """只包 read 的窄协议适配：缺失文件映射 not_found，其余动作原样直传。"""

    def __init__(self, inner):
        self.inner = inner

    async def call(self, action, **values):
        try:
            return await self.inner.call(action, **values)
        except FileNotFoundError:
            if action == "read":
                raise ServiceError("not_found", 404) from None
            raise


def sha(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def pick(payloads, label, predicate):
    """显式匹配一条工具结果；未命中时给出全部实际载荷而非静默 StopIteration。"""
    for payload in payloads:
        if predicate(payload):
            return payload
    raise AssertionError(f"{label} 不在工具结果中: {payloads!r}")


class Script:
    """按计划步驱动真实运行；断言失败被记录并让运行失败，测试优先展示真实原因。"""

    def __init__(self, steps):
        self.steps = steps
        self.index = 0
        self.errors: list[str] = []

    async def stream(self, messages, tools):
        step_index = self.index
        self.index += 1
        if step_index >= len(self.steps):
            raise AssertionError("脚本计划外的额外模型请求")
        payloads = []
        for message in messages:
            if message.role != "tool":
                continue
            value = message.content
            payloads.append(value if isinstance(value, dict) else json.loads(value))
        try:
            produced = await self.steps[step_index](payloads)
        except AssertionError as error:
            self.errors.append(f"step {step_index}: {error}")
            raise
        except (KeyError, TypeError, RuntimeError) as error:
            message = f"step {step_index}: {type(error).__name__}: {error}"
            self.errors.append(message)
            raise AssertionError(message) from error
        if isinstance(produced, ModelText):
            yield produced
        else:
            for call in produced:
                yield call

    async def close(self):
        pass


async def ready(world):
    """真实登记并就绪开发环境；返回项目内容目录供预置与断言。"""
    handle = await world.app.development.prepare_project(
        world.actor, world.project, request_key="prepare",
    )
    await sql.set_preference(
        world.app.store, principal=world.actor, project_id=world.project,
        mode="development", expected_revision=0,
    )
    record = await world.app.development.repositories.environments.resolve(handle)
    return record.content_path


async def run_task(app, actor, workspace, session, text, request_key):
    submitted = await app.sessions.submit(actor, workspace, session.id, TurnRequest(
        request_key=request_key, expected_revision=session.revision, text=text,
    ))
    return await app.sessions.wait(actor, workspace, session.id, submitted.id)


async def tool_ends(app, run_id):
    events = await app.service.events(run_id)
    return [event.data for event in events if event.kind == "tool_end"]


async def test_shell_partial_failure_keeps_effect_and_fixes_only_rest(tmp_path, monkeypatch):
    async def step_shell(payloads):
        assert payloads == []
        return [ModelToolCall(id="shell-a", name="shell", arguments={
            "command": "printf 'appended\n' >> A.txt; exit 1", "wait_seconds": 5.0,
        })]

    async def step_read(payloads):
        receipt = payloads[-1]
        assert receipt["state"] == "exited" and receipt["exit_code"] == 1
        return [ModelToolCall(id="read-a", name="read", arguments={"path": "A.txt"})]

    expected = "line1\nappended\n"

    async def step_verify(payloads):
        page = payloads[-1]
        assert page["text"] == expected and page["eof"] is True
        assert page["sha256"] == sha(expected)
        return [ModelToolCall(id="write-b", name="write", arguments={
            "path": "B.txt", "content": "b\n", "expected_sha256": None,
        })]

    async def step_done(payloads):
        assert payloads[-1]["ok"] is True and payloads[-1]["created"] is True
        return ModelText(text="A 保留原有效果，仅补齐 B")

    script = Script([step_shell, step_read, step_verify, step_done])
    async with environment_application(tmp_path, monkeypatch, script, sandbox=True) as w:
        root = await ready(w)
        await asyncio.to_thread((root / "A.txt").write_text, "line1\n", encoding="utf-8")
        session = await create_session(w.app, w.actor, w.workspace, w.project)
        finished = await run_task(
            w.app, w.actor, w.workspace, session, "修复失败的命令", "code-recovery-shell",
        )
        assert script.errors == [], script.errors
        assert finished.status == "completed", finished.code
        assert await asyncio.to_thread((root / "A.txt").read_text) == expected
        assert await asyncio.to_thread((root / "B.txt").read_text) == "b\n"
        ends = await tool_ends(w.app, finished.run_id)
        assert [end["name"] for end in ends] == ["shell", "read", "write"]
        assert all(end["status"] == "ok" for end in ends)
        assert ends[0]["value"]["exit_code"] == 1
        # 一条 shell 加一条 write 进程：失败命令未被重新派发。
        assert len(w.port.process_workers) == 2


async def test_batch_sibling_failure_keeps_written_sibling_and_only_retries_rest(
    tmp_path, monkeypatch,
):
    async def step_batch(payloads):
        assert payloads == []
        return [
            ModelToolCall(id="write-a", name="write", arguments={
                "path": "A.txt", "content": "a\n", "expected_sha256": None,
            }),
            ModelToolCall(id="read-missing", name="read", arguments={
                "path": "missing.txt",
            }),
        ]

    async def step_verify(payloads):
        failed = pick(
            payloads, "failed read", lambda payload: payload.get("status") == "failed",
        )
        written = pick(
            payloads, "written A", lambda payload: payload.get("created") is True,
        )
        assert failed["code"] == "not_found"
        assert failed["failure_disposition"] == "model_continue"
        assert failed["replay_forbidden"] is True
        assert written["ok"] is True and written["path"] == "A.txt"
        return [ModelToolCall(id="write-b", name="write", arguments={
            "path": "B.txt", "content": "b\n", "expected_sha256": None,
        })]

    async def step_done(payloads):
        assert payloads[-1].get("ok") is True, payloads[-1]
        return ModelText(text="同批成功项保留，仅补失败项")

    script = Script([step_batch, step_verify, step_done])
    async with environment_application(tmp_path, monkeypatch, script, sandbox=True) as w:
        # 真实 BrokerClient 协议把缺失文件映射为 not_found；本夹具直连
        # ProjectBroker，缺这一层，仅在测试内补窄适配，不改动公共 fixture。
        original = w.app.sandbox.broker
        assert original is w.broker
        w.app.sandbox.broker = ReadMappedBroker(original)
        root = await ready(w)
        session = await create_session(w.app, w.actor, w.workspace, w.project)
        finished = await run_task(
            w.app, w.actor, w.workspace, session, "补齐缺失文件", "code-recovery-batch",
        )
        if script.errors:
            from sqlalchemy import select

            from krim_agent.storage.collaboration_resource_models import (
                collaboration_resource_requests as resource_requests,
            )
            async def resource_rows(conn):
                return [dict(row) for row in (await conn.execute(select(resource_requests)))
                        .mappings().all()]
            raise AssertionError((script.errors, await w.app.store.work_read(resource_rows)))
        assert finished.status == "completed", finished.code
        assert await asyncio.to_thread((root / "A.txt").read_text) == "a\n"
        assert await asyncio.to_thread((root / "B.txt").read_text) == "b\n"
        ends = await tool_ends(w.app, finished.run_id)
        assert [end["name"] for end in ends] == ["write", "read", "write"]
        assert [end["status"] for end in ends] == ["ok", "failed", "ok"]
        failed_end = ends[1]
        assert failed_end["code"] == "not_found"
        assert failed_end["failure_disposition"] == "model_continue"
        assert len(w.port.process_workers) == 2


async def test_cas_conflict_rereads_current_digest_and_reapplies_once(tmp_path, monkeypatch):
    async def step_stale_edit(payloads):
        assert payloads == []
        return [ModelToolCall(id="edit-b", name="edit", arguments={
            "path": "B.txt", "old_string": "v1", "new_string": "v2",
            "expected_sha256": sha("stale\n"), "replace_all": False,
        })]

    async def step_reread(payloads):
        rejected = payloads[-1]
        assert rejected["ok"] is False and rejected["code"] == "source_changed"
        assert rejected["exit_code"] == 1
        return [ModelToolCall(id="read-b", name="read", arguments={"path": "B.txt"})]

    async def step_reapply(payloads):
        page = payloads[-1]
        assert page["text"] == "v1\n" and page["eof"] is True
        assert page["sha256"] == sha("v1\n")
        return [ModelToolCall(id="edit-b2", name="edit", arguments={
            "path": "B.txt", "old_string": "v1", "new_string": "v2",
            "expected_sha256": page["sha256"], "replace_all": False,
        })]

    async def step_done(payloads):
        applied = payloads[-1]
        assert applied["ok"] is True and applied["replacements"] == 1
        return ModelText(text="已按当前摘要重新应用")

    script = Script([step_stale_edit, step_reread, step_reapply, step_done])
    async with environment_application(tmp_path, monkeypatch, script, sandbox=True) as w:
        root = await ready(w)
        await asyncio.to_thread((root / "B.txt").write_text, "v1\n", encoding="utf-8")
        session = await create_session(w.app, w.actor, w.workspace, w.project)
        finished = await run_task(
            w.app, w.actor, w.workspace, session, "更新配置值", "code-recovery-cas",
        )
        assert script.errors == [], script.errors
        assert finished.status == "completed", finished.code
        assert await asyncio.to_thread((root / "B.txt").read_text) == "v2\n"
        ends = await tool_ends(w.app, finished.run_id)
        assert [end["name"] for end in ends] == ["edit", "read", "edit"]
        assert all(end["status"] == "ok" for end in ends)
        assert ends[0]["value"]["ok"] is False
        assert ends[0]["value"]["code"] == "source_changed"
        # 两次 edit 各一条进程：拒绝的那次未改动文件，修正只应用一次。
        assert len(w.port.process_workers) == 2
