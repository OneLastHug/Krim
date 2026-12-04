"""S6共享工作区：两个同项目peer用真实sandbox工具做读写/CAS冲突/目录冲突/锁与shell交叉。

夹具fixtures.collaboration_workspace：真实StorageBroker（FakeXfs配额）+
本地subprocess命令runner；文件/目录语义、租约、检查点、配额全部真实。
模型为脚本化provider；每次send=一个新Turn，peer在Turn内按脚本顺序消费步骤
直到产出文本或Turn失败；跨peer时序只用命名门控事件与持久状态轮询确定。
已知现行行为：sandbox策略层拒绝（如workspace_busy）与broker拒绝
（如input_revision_conflict/artifact_conflict）都会使该peer的整个Turn以该
错误码failed，而非可恢复的工具错误；记录见workspace-notes.md。
"""
from __future__ import annotations

import asyncio
import base64
import hashlib
import json

from fixtures.collaboration_workspace import workspace_application
from sqlalchemy import select

from krim_agent.collaboration.agents import AgentConfiguration
from krim_agent.collaboration.contracts import (
    AudienceRequest,
    MessageOrigin,
    MessageRequest,
    ParticipantRef,
    TextBlock,
)
from krim_agent.collaboration.conversations import ConversationCreate
from krim_agent.providers.types import ModelText, ModelToolCall
from krim_agent.storage import sessions as session_sql
from krim_agent.storage.collaboration_models import (
    collab_deliveries,
    collab_messages,
)
from krim_agent.storage.collaboration_resource_models import (
    collaboration_resource_requests as resource_rows,
)
from krim_agent.storage.sandbox_models import sandbox_projects

WRONG_SHA = "0" * 64


def sha(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()


class PeerScript:
    """按(role, 第几次采样)回放固定计划；step可等待命名门控事件。

    {"final": True} 显式结束当前Turn；同peer下一次send从后续步骤继续。
    """

    def __init__(self, program: dict[str, list[dict]]):
        self.program = program
        self.entered = {name: asyncio.Event() for name in program}
        self.calls = {name: 0 for name in program}
        self.histories: list[tuple[str, list]] = []
        names = {step["gate"] for steps in program.values() for step in steps if "gate" in step}
        self.gates = {name: asyncio.Event() for name in names}

    def role(self, messages) -> str:
        return next(name for name in self.entered if any(
            message.role == "system" and ("Role " + name) in message.content
            for message in messages
        ))

    async def stream(self, messages, tools):
        name = self.role(messages)
        history = list(messages)
        self.histories.append((name, history))
        index = self.calls[name]
        self.calls[name] = index + 1
        self.entered[name].set()
        steps = self.program[name]
        if index < len(steps):
            step = steps[index]
            gate = step.get("gate")
            if gate is not None:
                async with asyncio.timeout(120):
                    await self.gates[gate].wait()
            if step.get("final"):
                yield ModelText(text="turn boundary " + name)
                return
            yield ModelToolCall(
                id=step["id"], name=step["name"], arguments=step["arguments"](history)
            )
        else:
            yield ModelText(text="done " + name)

    def release(self, name: str) -> None:
        self.gates[name].set()


def receipts(history) -> list[dict]:
    found = []
    for message in history:
        if getattr(message, "role", None) != "tool":
            continue
        try:
            value = json.loads(message.content)
        except (TypeError, ValueError):
            continue
        if isinstance(value, dict):
            found.append(value)
    return found


def last_generation(history) -> int:
    for value in reversed(receipts(history)):
        if isinstance(value.get("generation"), int):
            return value["generation"]
    raise AssertionError("history has no generation receipt")


def read_receipt(history) -> dict:
    for value in reversed(receipts(history)):
        if "data" in value and "sha256" in value and "generation" in value:
            return value
    raise AssertionError("history has no read receipt")


def file_receipt(history) -> dict:
    for value in reversed(receipts(history)):
        file = value.get("file")
        if isinstance(file, dict) and "sha256" in file:
            return file
    raise AssertionError("history has no file receipt")


def operation_id(history) -> str:
    for value in receipts(history):
        if isinstance(value.get("operation_id"), str) and value.get("status") == "accepted":
            return value["operation_id"]
    raise AssertionError("history has no accepted task receipt")


async def setup_room(state, names=("dev", "test")):
    app = state.app
    for name in names:
        await app.collaboration.agents.create(
            state.actor, state.workspace,
            AgentConfiguration(name=name, role_prompt="Role " + name), agent_id=name,
        )
    await app.collaboration.conversations.create(
        state.actor, state.workspace, ConversationCreate(
            title="workspace-room", project_id=state.project["project_id"],
            participants=tuple(ParticipantRef(kind="agent", id=name) for name in names),
        ), conversation_id="room",
    )
    return await app.collaboration.resolve_human_grant(
        state.actor, state.workspace, "room", "message"
    )


async def send(state, grant, key, targets):
    return await state.app.collaboration.messages.accept(
        MessageRequest(
            request_key=key, conversation_id="room",
            content=(TextBlock(text="workspace task"),),
            audience=AudienceRequest(kind="agents", agent_ids=targets),
        ), sender=grant.requester, origin=MessageOrigin(source="krim"), grant=grant,
    )


async def all_deliveries(state):
    rows = (await state.app.store.work_read(
        lambda conn: conn.execute(select(collab_deliveries))
    )).mappings().all()
    messages = (await state.app.store.work_read(
        lambda conn: conn.execute(select(collab_messages))
    )).mappings().all()
    keys = {message["id"]: message["request_key"] for message in messages}
    return [{**dict(row), "request_key": keys.get(row["message_id"])} for row in rows]


async def wait_delivery_terminal(state, key, target, *, limit=120):
    async with asyncio.timeout(limit):
        while True:
            row = next((
                item for item in await all_deliveries(state)
                if item["request_key"] == key and item["target_agent_id"] == target
            ), None)
            if row is not None and row["status"] in {"completed", "failed", "cancelled"}:
                return row
            assert state.app.collaboration.execution.failure is None
            await asyncio.sleep(0.02)


async def delivery(state, key, target, rows=None):
    return next(item for item in (rows or await all_deliveries(state))
                if item["request_key"] == key and item["target_agent_id"] == target)


async def wait_job_row(state, job_prefix, status):
    async with asyncio.timeout(60):
        while True:
            rows = (await state.app.store.work_read(
                lambda conn: conn.execute(select(resource_rows))
            )).mappings().all()
            matches = [dict(row) for row in rows
                       if row["job_id"] is not None and row["job_id"].startswith(job_prefix)]
            if any(row["status"] == status for row in matches):
                return matches
            await asyncio.sleep(0.02)


async def run_events(state, row):
    async with asyncio.timeout(60):
        while True:
            turn = await session_sql.get_turn(state.app.store, row["launch"]["turn_id"])
            if turn.run_id is not None:
                return await state.app.service.events(turn.run_id)
            await asyncio.sleep(0.02)


async def tool_receipts(state, row, name):
    events = await run_events(state, row)
    return [event.data for event in events
            if event.kind == "tool_end" and event.data.get("name") == name]


async def wait_peer_tool_ok(state, key, target, tool):
    async with asyncio.timeout(90):
        while True:
            row = next((item for item in await all_deliveries(state)
                        if item["request_key"] == key and item["target_agent_id"] == target),
                       None)
            if row is not None and row["launch"]:
                if any(item.get("status") == "ok"
                       for item in await tool_receipts(state, row, tool)):
                    return row
            assert state.app.collaboration.execution.failure is None
            await asyncio.sleep(0.02)


async def project_generation(state) -> int:
    row = (await state.app.store.work_read(
        lambda conn: conn.execute(select(sandbox_projects))
    )).mappings().one()
    return dict(row)["generation"]


async def test_workspace_peers_share_real_files_with_verified_versions(
    tmp_path, monkeypatch,
):
    script = PeerScript({
        "dev": [
            {"id": "dev-write1", "name": "sandbox_write", "arguments": lambda history: {
                "path": "design.md", "expected_generation": 0, "expected_sha256": None,
                "content": "v1 from dev\n"}},
            {"final": True},
            {"id": "dev-write2", "name": "sandbox_write", "arguments": lambda history: {
                "path": "design.md", "expected_generation": 1,
                "expected_sha256": file_receipt(history)["sha256"],
                "content": "v2 from dev\n"}},
            {"final": True},
        ],
        "test": [
            {"id": "test-read1", "name": "sandbox_read", "arguments": lambda history: {
                "path": "design.md"}},
            {"final": True},
            {"id": "test-read2", "name": "sandbox_read", "arguments": lambda history: {
                "path": "design.md"}},
            {"final": True},
        ],
    })
    async with workspace_application(tmp_path, monkeypatch, script) as state:
        grant = await setup_room(state)
        await send(state, grant, "dev-1", ("dev",))
        first = await wait_delivery_terminal(state, "dev-1", "dev")
        assert first["status"] == "completed", first
        writes = await tool_receipts(state, first, "sandbox_write")
        assert writes[-1]["value"]["file"]["sha256"] == sha("v1 from dev\n")
        assert (state.content_dir / "design.md").read_bytes() == b"v1 from dev\n"

        await send(state, grant, "test-1", ("test",))
        second = await wait_delivery_terminal(state, "test-1", "test")
        assert second["status"] == "completed", second
        reads = await tool_receipts(state, second, "sandbox_read")
        assert reads[-1]["value"]["generation"] == 1
        assert reads[-1]["value"]["sha256"] == sha("v1 from dev\n")

        await send(state, grant, "dev-2", ("dev",))
        third = await wait_delivery_terminal(state, "dev-2", "dev")
        assert third["status"] == "completed", third
        writes = await tool_receipts(state, third, "sandbox_write")
        assert writes[-1]["value"]["file"]["sha256"] == sha("v2 from dev\n")
        assert (state.content_dir / "design.md").read_bytes() == b"v2 from dev\n"

        await send(state, grant, "test-2", ("test",))
        fourth = await wait_delivery_terminal(state, "test-2", "test")
        assert fourth["status"] == "completed", fourth
        reads = await tool_receipts(state, fourth, "sandbox_read")
        assert reads[-1]["value"]["generation"] == 2
        assert reads[-1]["value"]["sha256"] == sha("v2 from dev\n")
        assert await project_generation(state) == 2


async def test_racing_peers_same_generation_conflict_fails_loser_turn(
    tmp_path, monkeypatch,
):
    """真实write持锁后让command排队，再推进generation；关联确切call和资源行。

    门控仅透传真实coordinator授予结果，不替换native工具、权限或结算。
    r8应保留失败证据；同一用例在正式修正输入上要求败者资源释放及后续读完成。
    """
    import os
    import time
    from pathlib import Path

    from krim_agent.contracts import fingerprint
    from krim_agent.storage.collaboration_resource_host_models import (
        collaboration_resource_stop_proofs,
    )
    from krim_agent.storage.collaboration_resource_models import collaboration_resource_owners
    from krim_agent.storage.models import run_events as stored_events
    from krim_agent.storage.models import runs, turns
    from krim_agent.storage.sandbox_models import sandbox_operations

    evidence = {"scenario": "native-write-then-stale-command", "snapshots": [],
                "grant_order": [], "broker_calls": []}
    release_winner, winner_held = asyncio.Event(), asyncio.Event()
    first_grant = {}
    script = PeerScript({
        "dev": [
            {"id": "dev-race", "name": "sandbox_write", "arguments": lambda history: {
                "path": "design.md", "expected_generation": 0, "expected_sha256": None,
                "content": "v1 from dev\n"}},
            {"final": True},
        ],
        "test": [
            {"id": "test-race", "name": "sandbox_command_run", "arguments":
             lambda history: {
                 "expected_generation": 0, "program": "python", "wall_seconds": 30,
                 "argv": ["python3", "-c",
                          "open('loser.txt', 'w').write('unexpected\\n')"]}},
            {"final": True},
        ],
        "reader": [
            {"id": "reader-check", "name": "sandbox_read", "arguments":
             lambda history: {"path": "design.md"}},
            {"final": True},
        ],
    })
    async with workspace_application(tmp_path, monkeypatch, script) as state:
        coordinator = state.app.collaboration_resources.coordinator
        original_grant = coordinator._try_grant
        original_rpc = state.app.sandbox.broker.call

        async def snapshot(label):
            async def read(conn):
                values = {}
                for table in (
                    sandbox_projects, sandbox_operations, collaboration_resource_owners,
                    resource_rows, collaboration_resource_stop_proofs,
                    collab_deliveries, turns, runs, stored_events,
                ):
                    rows = (await conn.execute(select(table))).mappings().all()
                    values[table.name] = [dict(row) for row in rows]
                return values

            view = {"label": label, "monotonic": time.monotonic(),
                    "tables": await state.app.store.work_read(read)}
            evidence["snapshots"].append(view)
            return view["tables"]

        async def gated_grant(identity):
            result = await original_grant(identity)
            if result is not None:
                lease = result[0]
                evidence["grant_order"].append({
                    "request_id": lease.id, "run_id": lease.claim.owner_run_id,
                    "request_key": lease.claim.request_key,
                    "project_generation": await project_generation(state),
                    "monotonic": time.monotonic(),
                })
                if not first_grant:
                    first_grant.update(id=lease.id, run_id=lease.claim.owner_run_id)
                    winner_held.set()
                    await release_winner.wait()
            return result

        async def observed_rpc(action, **arguments):
            evidence["broker_calls"].append({
                "action": action, "arguments": dict(arguments),
                "monotonic": time.monotonic(),
            })
            return await original_rpc(action, **arguments)

        monkeypatch.setattr(coordinator, "_try_grant", gated_grant)
        monkeypatch.setattr(state.app.sandbox.broker, "call", observed_rpc)
        grant = await setup_room(state, names=("dev", "test", "reader"))
        try:
            # Only the writer exists until its real held lease is committed.
            await send(state, grant, "writer", ("dev",))
            await asyncio.wait_for(winner_held.wait(), 60)
            winner = await delivery(state, "writer", "dev")
            winner_turn = await session_sql.get_turn(state.app.store, winner["launch"]["turn_id"])
            assert first_grant["run_id"] == winner_turn.run_id
            assert await project_generation(state) == 0
            await snapshot("writer-held-before-native-execution")

            await send(state, grant, "stale-command", ("test",))
            async with asyncio.timeout(60):
                while True:
                    rows = await all_deliveries(state)
                    loser = next((row for row in rows
                                  if row["request_key"] == "stale-command"), None)
                    if loser is not None and loser["launch"]:
                        loser_turn = await session_sql.get_turn(
                            state.app.store, loser["launch"]["turn_id"])
                        events = await run_events(state, loser)
                        starts = [event.data for event in events if event.kind == "tool_start"
                                  and event.data.get("name") == "sandbox_command_run"]
                        if starts and loser_turn.run_id is not None:
                            assert len(starts) == 1, starts
                            call_id = starts[0]["call_id"]
                            effect_key = "effect-" + fingerprint({
                                "run": loser_turn.run_id, "call": call_id,
                            })
                            found = (await state.app.store.work_read(
                                lambda conn, run_id=loser_turn.run_id, key=effect_key: conn.execute(
                                    select(resource_rows).where(
                                        resource_rows.c.owner_run_id == run_id,
                                        resource_rows.c.request_key == key,
                                    )
                                )
                            )).mappings().all()
                            if found:
                                assert len(found) == 1
                                waiting = dict(found[0])
                                if waiting["status"] == "waiting":
                                    break
                        assert loser["status"] not in {"failed", "cancelled"}, loser
                    assert state.app.collaboration.execution.failure is None
                    await asyncio.sleep(0.02)
            assert await project_generation(state) == 0
            assert waiting["job_id"] is None
            assert waiting["owner_run_id"] == loser_turn.run_id
            evidence["loser_identity"] = {
                "delivery_id": loser["id"], "turn_id": loser_turn.id,
                "run_id": loser_turn.run_id, "call_id": call_id,
                "request_id": waiting["id"], "request_key": effect_key,
                "operation_request_key": "command:" + fingerprint({
                    "run": loser_turn.run_id, "call": call_id,
                }),
            }
            await snapshot("stale-command-confirmed-waiting-at-generation-zero")
            # Release immediately after the positive waiting observation, not after terminal.
            release_winner.set()
            winner = await wait_delivery_terminal(state, "writer", "dev")
            loser = await wait_delivery_terminal(state, "stale-command", "test")
            assert winner["status"] == "completed", winner
            assert (loser["status"], loser["code"]) == ("failed", "input_revision_conflict")
            after = await snapshot("writer-completed-stale-command-rejected")
            exact = [row for row in after[resource_rows.name] if row["id"] == waiting["id"]]
            assert len(exact) == 1 and exact[0]["request_key"] == effect_key
            grants = [entry for entry in evidence["grant_order"]
                      if entry["request_id"] == waiting["id"]]
            assert len(grants) == 1 and grants[0]["project_generation"] == 1, grants
            assert (state.content_dir / "design.md").read_bytes() == b"v1 from dev\n"
            assert not (state.content_dir / "loser.txt").exists()
            assert await project_generation(state) == 1
            operation_key = evidence["loser_identity"]["operation_request_key"]
            assert not [row for row in after[sandbox_operations.name]
                        if row["request_key"] == operation_key]
            assert not state.runner.executions, state.runner.executions
            loser_events = await run_events(state, loser)
            intents = [event.data for event in loser_events if event.kind == "tool_intent"
                       and event.data.get("call_id") == call_id]
            ends = [event.data for event in loser_events if event.kind == "tool_end"
                    and event.data.get("call_id") == call_id]
            assert len(intents) == len(ends) == 1
            assert ends[0]["code"] == "input_revision_conflict"
            evidence["loser_tool_intent"], evidence["loser_tool_end"] = intents[0], ends[0]

            await send(state, grant, "followup-read", ("reader",))
            async with asyncio.timeout(45):
                while True:
                    rows = await all_deliveries(state)
                    reader = next((row for row in rows
                                   if row["request_key"] == "followup-read"), None)
                    if reader is not None:
                        if reader["status"] in {"completed", "failed", "cancelled"}:
                            break
                        if reader["launch"] and exact[0]["status"] == "quarantined":
                            reader_turn = await session_sql.get_turn(
                                state.app.store, reader["launch"]["turn_id"])
                            reader_requests = (await state.app.store.work_read(
                                lambda conn, run_id=reader_turn.run_id: conn.execute(
                                    select(resource_rows).where(
                                        resource_rows.c.owner_run_id == run_id,
                                        resource_rows.c.status == "waiting",
                                    )
                                )
                            )).mappings().all()
                            if reader_requests:
                                evidence["reader_observed_waiting"] = [
                                    dict(row) for row in reader_requests
                                ]
                                break
                    assert state.app.collaboration.execution.failure is None
                    await asyncio.sleep(0.02)
            final = await snapshot("independent-reader-observed")
            evidence["loser_resource_final"] = exact[0]
            evidence["reader_delivery_final"] = reader
            assert exact[0]["status"] == "released", json.dumps(exact[0], default=str)
            assert not [row for row in final[resource_rows.name]
                        if row["id"] == waiting["id"] and row["status"] == "quarantined"]
            assert ends[0]["executor_started"] is False, ends[0]
            assert reader["status"] == "completed", reader
            reads = await tool_receipts(state, reader, "sandbox_read")
            assert len(reads) == 1 and reads[0]["status"] == "ok", reads
            assert base64.b64decode(reads[0]["value"]["data"]) == b"v1 from dev\n"
        finally:
            release_winner.set()
            await snapshot("before-application-cleanup")

            def persist():
                for name in ("runtime/collaboration_resource_host.py",
                             "runtime/collaboration_resources.py", "sandbox/execution.py"):
                    filename = Path("src/krim_agent") / name
                    evidence.setdefault("source_sha256", {})[name] = hashlib.sha256(
                        filename.read_bytes()).hexdigest()
                output = Path(os.environ.get("KRIM_S6_EVIDENCE_DIR", str(tmp_path)))
                output.mkdir(parents=True, exist_ok=True)
                with (output / "resource-race.json").open("x", encoding="utf-8") as stream:
                    stream.write(json.dumps(evidence, ensure_ascii=False,
                                            indent=2, default=str) + "\n")

            await asyncio.to_thread(persist)


async def test_background_job_blocks_peer_write_until_cancelled_with_stop_proof(
    tmp_path, monkeypatch,
):
    script = PeerScript({
        "dev": [
            {"id": "dev-baseline", "name": "sandbox_write", "arguments": lambda history: {
                "path": "gen.txt", "expected_generation": 0, "expected_sha256": None,
                "content": "baseline\n"}},
            {"final": True},
            {"id": "dev-task", "name": "sandbox_task_start", "arguments": lambda history: {
                "expected_generation": last_generation(history), "program": "python",
                "wall_seconds": 60,
                "argv": ["python3", "-c", "import time\nwhile True: time.sleep(0.05)"]}},
            {"id": "dev-cancel", "name": "sandbox_task_cancel", "gate": "dev",
             "arguments": lambda history: {
                 "operation_id": operation_id(history),
                 "expected_generation": last_generation(history)}},
            {"final": True},
        ],
        "test": [
            {"id": "test-busy", "name": "sandbox_write", "arguments": lambda history: {
                "path": "settled.txt", "expected_generation": 1,
                "expected_sha256": None, "content": "after job\n"}},
            {"id": "test-read", "name": "sandbox_read", "arguments": lambda history: {
                "path": "gen.txt"}},
            {"id": "test-write", "name": "sandbox_write", "arguments": lambda history: {
                "path": "settled.txt",
                "expected_generation": read_receipt(history)["generation"],
                "expected_sha256": None, "content": "after job\n"}},
            {"final": True},
        ],
    })
    async with workspace_application(tmp_path, monkeypatch, script) as state:
        grant = await setup_room(state)
        await send(state, grant, "dev-baseline", ("dev",))
        first = await wait_delivery_terminal(state, "dev-baseline", "dev")
        assert first["status"] == "completed", first
        assert (state.content_dir / "gen.txt").read_bytes() == b"baseline\n"

        await send(state, grant, "job-round", ("dev",))
        held = await wait_job_row(state, "sandbox:", "job")
        assert any(row["status"] == "job" for row in held), held

        await send(state, grant, "test-busy", ("test",))
        busy = await wait_delivery_terminal(state, "test-busy", "test")
        assert busy["status"] == "failed" and busy["code"] == "workspace_busy", busy
        assert not (state.content_dir / "settled.txt").exists()

        script.release("dev")
        dev_row = await wait_delivery_terminal(state, "job-round", "dev")
        assert dev_row["status"] == "completed", dev_row
        released = await wait_job_row(state, "sandbox:", "released")
        assert all(row["status"] in {"released", "cancelled"} for row in released), released
        # sandbox域的正停止证据=持久账本清洁回执（release仅凭它，不写proof行；
        # proof行属development域RuntimeStatus证据）。断言被取消任务的账本终态：
        from krim_agent.storage.sandbox_models import sandbox_operations

        cancelled_ops = (await state.app.store.work_read(
            lambda conn: conn.execute(select(sandbox_operations))
        )).mappings().all()
        task_row = next(dict(row) for row in cancelled_ops
                        if dict(row)["result"].get("background") is True)
        receipt = task_row["result"]["receipt"]
        assert task_row["status"] == "completed", task_row
        assert receipt["code"] == "cancelled" and receipt["cleanup"] == "clean", receipt
        assert receipt["executor_started"] is True, receipt

        await send(state, grant, "test-settle", ("test",))
        settle = await wait_delivery_terminal(state, "test-settle", "test")
        assert settle["status"] == "completed", settle
        writes = await tool_receipts(state, settle, "sandbox_write")
        assert writes[-1]["value"]["file"]["sha256"] == sha("after job\n")
        reads = await tool_receipts(state, settle, "sandbox_read")
        assert reads[-1]["value"]["sha256"] == sha("baseline\n")
        assert (state.content_dir / "settled.txt").read_bytes() == b"after job\n"
        assert (state.content_dir / "gen.txt").read_bytes() == b"baseline\n"


async def test_foreground_shell_and_peer_file_tool_cross_on_project_lock(
    tmp_path, monkeypatch,
):
    script = PeerScript({
        "dev": [
            {"id": "dev-shell", "name": "sandbox_command_run", "arguments": lambda history: {
                "expected_generation": 0, "program": "python", "wall_seconds": 40,
                "argv": ["python3", "-c",
                         "import time\ntime.sleep(20)\n"
                         "open('shell.txt', 'w').write('from shell\\n')"]}},
            {"final": True},
        ],
        "test": [
            {"id": "test-busy", "name": "sandbox_write", "arguments": lambda history: {
                "path": "cross.txt", "expected_generation": 0,
                "expected_sha256": None, "content": "too early\n"}},
            {"id": "test-read", "name": "sandbox_read", "arguments": lambda history: {
                "path": "shell.txt"}},
            {"final": True},
        ],
    })
    async with workspace_application(tmp_path, monkeypatch, script) as state:
        grant = await setup_room(state)
        await send(state, grant, "shell-round", ("dev",))
        held = await wait_job_row(state, "sandbox:", "job")
        assert held, held

        await send(state, grant, "test-busy", ("test",))
        busy = await wait_delivery_terminal(state, "test-busy", "test")
        assert busy["status"] == "failed" and busy["code"] == "workspace_busy", busy
        assert not (state.content_dir / "cross.txt").exists()
        assert not (state.content_dir / "shell.txt").exists()

        dev_row = await wait_delivery_terminal(state, "shell-round", "dev")
        commands = await tool_receipts(state, dev_row, "sandbox_command_run")
        assert dev_row["status"] == "completed", (
            json.dumps(dev_row, default=str), commands, state.runner.executions)
        assert state.runner.executions and state.runner.executions[0]["argv"][0] == "python3"
        assert (state.content_dir / "shell.txt").read_bytes() == b"from shell\n"
        released = await wait_job_row(state, "sandbox:", "released")
        assert all(row["status"] in {"released", "cancelled"} for row in released), released

        await send(state, grant, "test-read", ("test",))
        read = await wait_delivery_terminal(state, "test-read", "test")
        assert read["status"] == "completed", read
        reads = await tool_receipts(state, read, "sandbox_read")
        assert base64.b64decode(reads[-1]["value"]["data"]) == b"from shell\n"


async def test_directory_operations_conflict_and_shell_listing_cross(
    tmp_path, monkeypatch,
):
    params: dict[str, int] = {}
    script = PeerScript({
        "dev": [
            {"id": "dev-mkdir", "name": "sandbox_mkdir", "arguments": lambda history: {
                "path": "notes", "expected_generation": 0}},
            {"id": "dev-write", "name": "sandbox_write", "arguments": lambda history: {
                "path": "notes/a.md", "expected_generation": last_generation(history),
                "expected_sha256": None, "content": "a content\n"}},
            {"final": True},
            {"id": "dev-shell", "name": "sandbox_command_run", "gate": "shell-go",
             "arguments": lambda history: {
                 "expected_generation": params["command_generation"], "program": "python",
                 "wall_seconds": 30,
                 "argv": ["python3", "-c",
                          "open('notes/shell.md', 'w').write('from shell\\n')"]}},
            {"final": True},
        ],
        "test": [
            {"id": "test-mkdir-idempotent", "name": "sandbox_mkdir", "gate": "dev-done",
             "arguments": lambda history: {
                 "path": "notes", "expected_generation": 2}},
            {"id": "test-write-blocker", "name": "sandbox_write", "arguments":
             lambda history: {
                 "path": "blocker", "expected_generation": last_generation(history),
                 "expected_sha256": None, "content": "f\n"}},
            {"id": "test-write-b", "name": "sandbox_write", "arguments": lambda history: {
                "path": "notes/b.md", "expected_generation": last_generation(history),
                "expected_sha256": None, "content": "b\n"}},
            {"id": "test-rename", "name": "sandbox_rename", "arguments": lambda history: {
                "source": "notes/b.md", "destination": "notes/c.md",
                "expected_generation": last_generation(history),
                "expected_source_sha256": file_receipt(history)["sha256"]}},
            {"final": True},
            {"id": "test-list", "name": "sandbox_list", "gate": "shell-done",
             "arguments": lambda history: {"path": "notes"}},
            {"final": True},
            {"id": "test-mkdir-on-file", "name": "sandbox_mkdir", "arguments":
             lambda history: {
                 "path": "blocker", "expected_generation": params["probe_generation"]}},
            {"id": "test-remove-stale", "name": "sandbox_remove", "arguments":
             lambda history: {
                 "path": "notes/a.md", "expected_generation": params["probe_generation"],
                 "expected_sha256": WRONG_SHA}},
            {"final": True},
        ],
    })
    async with workspace_application(tmp_path, monkeypatch, script) as state:
        grant = await setup_room(state)
        await send(state, grant, "dir-round", ("dev", "test"))
        await wait_peer_tool_ok(state, "dir-round", "dev", "sandbox_write")
        script.release("dev-done")
        dev_row = await wait_delivery_terminal(state, "dir-round", "dev")
        test_row = await wait_delivery_terminal(state, "dir-round", "test")
        assert dev_row["status"] == "completed" and test_row["status"] == "completed", (
            dev_row, test_row)
        mkdirs = await tool_receipts(state, test_row, "sandbox_mkdir")
        assert mkdirs[-1]["value"]["file"] == {"path": "notes", "created": False}, mkdirs
        renames = await tool_receipts(state, test_row, "sandbox_rename")
        assert renames[-1].get("status") == "ok", renames
        rename_file = renames[-1]["value"]["file"]
        assert rename_file["receipt"]["renamed"] is True, renames
        assert (state.content_dir / "notes" / "a.md").read_bytes() == b"a content\n"
        assert (state.content_dir / "blocker").read_bytes() == b"f\n"
        assert (state.content_dir / "notes" / "c.md").read_bytes() == b"b\n"

        params["command_generation"] = await project_generation(state)
        script.release("shell-go")
        await send(state, grant, "shell-step", ("dev",))
        await send(state, grant, "list-step", ("test",))
        await wait_peer_tool_ok(state, "shell-step", "dev", "sandbox_command_run")
        assert (state.content_dir / "notes" / "shell.md").read_bytes() == b"from shell\n"
        commands = await tool_receipts(
            state, await delivery(state, "shell-step", "dev"), "sandbox_command_run")
        assert commands[-1]["value"]["exit_code"] == 0, commands
        released = await wait_job_row(state, "sandbox:", "released")
        assert all(row["status"] in {"released", "cancelled"} for row in released), released
        script.release("shell-done")
        listing = await wait_delivery_terminal(state, "list-step", "test")
        assert listing["status"] == "completed", listing
        entries = (await tool_receipts(state, listing, "sandbox_list"))[-1]["value"]["entries"]
        names = {entry["name"]: entry["type"] for entry in entries}
        assert names == {"a.md": "file", "c.md": "file", "shell.md": "file"}, entries

        params["probe_generation"] = await project_generation(state)
        await send(state, grant, "probe-mkdir", ("test",))
        probe = await wait_delivery_terminal(state, "probe-mkdir", "test")
        assert probe["status"] == "failed" and probe["code"] == "artifact_invalid", probe
        assert (state.content_dir / "blocker").read_bytes() == b"f\n"

        params["probe_generation"] = await project_generation(state)
        await send(state, grant, "probe-remove", ("test",))
        probe = await wait_delivery_terminal(state, "probe-remove", "test")
        assert probe["status"] == "failed" and probe["code"] == "artifact_conflict", probe
        assert (state.content_dir / "notes" / "a.md").read_bytes() == b"a content\n"
