"""UTF-8 read pagination recovery in a real SDK round: an out-of-range offset
comes back as a structured retry result instead of ending the run, a corrected
aligned read returns the Chinese content, and permission/artifact failures are
never swallowed by the helper."""

import base64
import hashlib
import json

import ai
import pytest
from ai import events, messages
from pydantic import Field

from krim_agent.agent_sdk import SDKAdapter
from krim_agent.contracts import ServiceError, StrictModel
from krim_agent.development import file_tools
from krim_agent.tools.core import ToolSpec
from krim_agent.tools.executor import ToolExecutor
from krim_agent.tools.registry import ToolRegistry
from tests.coding_agent.sdk_fixtures import Scripted, done, model, setup

CONTENT = "中文内容：文件读取恢复示例 🙂\n第二行也有中文"
CONTENT_BYTES = CONTENT.encode("utf-8")
PATH = "docs/报告.txt"
MID_CHINESE = 2  # inside the leading 中 (3 bytes)
EMOJI_START = len(CONTENT[: CONTENT.index("🙂")].encode("utf-8"))
MID_EMOJI = EMOJI_START + 2  # inside the 4-byte 🙂 sequence


class RawReadEnd:
    """In-memory authorized SandboxService.read_file binding for one file.

    Mirrors the real raw contract: base64 data with offset/size/eof/sha256 and
    a stat_token that only appears when the caller asks for it; foreign paths
    are permission errors. The expected fields are honored like the real raw
    end but never required, and a same-size overwrite keeps the stat_token
    pinned (coarse timestamps), so only a recomputed digest can spot it.
    """

    def __init__(self, content: bytes) -> None:
        self.content = content
        self.calls: list[dict] = []
        self.allowed_path = PATH
        self.race_same_size: bytes | None = None

    async def read_file(self, **kwargs: object) -> dict:
        self.calls.append(dict(kwargs))
        path = kwargs.get("path")
        if path != self.allowed_path:
            raise ServiceError("permission_denied", 403)
        offset, limit = kwargs.get("offset", 0), kwargs.get("limit", 65536)
        expected_sha256 = kwargs.get("expected_sha256")
        expected_stat = kwargs.get("expected_stat")
        if (
            type(offset) is not int
            or offset < 0
            or type(limit) is not int
            or not 1 <= limit <= 65536
            or (expected_sha256 is None) != (expected_stat is None)
        ):
            raise ServiceError("invalid_input", 422)
        if len(self.calls) > 1 and self.race_same_size is not None:
            self.content = self.race_same_size
        stat = [2049, 42, len(self.content), 1_000_000, 2_000_000]
        digest = hashlib.sha256(self.content).hexdigest()
        if expected_stat is not None and (
            list(expected_stat) != stat or expected_sha256 != digest
        ):
            raise ServiceError("artifact_conflict")
        if offset > len(self.content):
            raise ServiceError("invalid_input", 422)
        chunk = self.content[offset : offset + limit]
        response = {
            "path": path,
            "offset": offset,
            "size": len(self.content),
            "eof": offset + len(chunk) >= len(self.content),
            "sha256": digest,
            "stat_token": stat,
            "data": base64.b64encode(chunk).decode(),
            "project_id": "project",
            "generation": 1,
            "may_change": False,
        }
        if not kwargs.get("_include_stat_token"):
            response.pop("stat_token")
        return response


class PageArgs(StrictModel):
    path: str
    offset: int = Field(default=0, ge=0)
    limit: int = Field(default=32768, ge=1)


PAGE_OUTPUT = {
    "type": "object",
    "properties": {
        "ok": {"type": "boolean"},
        "text": {"type": "string"},
        "offset": {"type": "integer"},
        "size": {"type": "integer"},
        "eof": {"type": "boolean"},
    },
    "required": [],
    "additionalProperties": True,
}


@ai.tool
async def read_text_page(path: str, offset: int = 0, limit: int = 32768) -> dict:
    return None


def page_call(name: str, call_id: str, arguments: dict) -> list:
    raw = json.dumps(arguments)
    part = messages.ToolCallPart(tool_call_id=call_id, tool_name=name, tool_args=raw)
    return [
        events.StreamStart(),
        events.ToolStart(tool_call_id=call_id, tool_name=name),
        events.ToolDelta(tool_call_id=call_id, chunk=raw),
        events.ToolEnd(tool_call_id=call_id, tool_call=part),
        events.StreamEnd(finish_reason="tool_call"),
    ]


def read_page_adapter(raw: RawReadEnd):
    trace: list[str] = []

    async def execute_page(args: PageArgs) -> dict:
        return await file_tools.read_text_page(
            raw.read_file, path=args.path, offset=args.offset, limit=args.limit
        )

    async def policy(invocation) -> str:
        trace.append(f"admit:{invocation.name}")
        return "allow"

    spec = ToolSpec("read_text_page", PageArgs, execute_page, PAGE_OUTPUT, "1", "c" * 64)
    executor = ToolExecutor(ToolRegistry((spec,)), policy)
    harness = setup(approval=False)
    adapter = SDKAdapter(
        store=harness.store, operations=harness.operations, executor=executor,
        tools=[read_text_page], environment=harness.environment,
        ownership=harness.ownership, read_result=harness.store.read_result,
        approval_request=harness.adapter().approval_request, fail_on_tool_error=True,
    )
    return harness, adapter, trace


def observed(provider: Scripted, turn_index: int, call_id: str) -> dict:
    return next(
        part.result
        for message in provider._seen[turn_index]
        for part in message.tool_results
        if part.tool_call_id == call_id
    )["value"]


def group_errors(group: BaseExceptionGroup) -> list[BaseException]:
    found: list[BaseException] = []
    for item in group.exceptions:
        found.extend(group_errors(item) if isinstance(item, BaseExceptionGroup) else [item])
    return found


async def test_out_of_range_offset_recovers_to_aligned_chinese_read():
    raw = RawReadEnd(CONTENT_BYTES)
    harness, adapter, trace = read_page_adapter(raw)
    stale_offset = len(CONTENT_BYTES) + 4096
    provider = Scripted([
        page_call("read_text_page", "stale-offset", {
            "path": PATH, "offset": stale_offset, "limit": 4096,
        }),
        page_call("read_text_page", "aligned-read", {
            "path": PATH, "offset": MID_CHINESE, "limit": 4096,
        }),
        done(),
    ])

    result = await adapter.run(model(provider), [ai.user_message("继续读取项目文件")])

    assert result.status == "completed" and len(provider._seen) == 3
    retry = observed(provider, 1, "stale-offset")
    assert retry["ok"] is False
    assert retry["code"] == "invalid_input"
    assert retry["reason"] == "offset_out_of_range"
    assert retry["retryable"] is True
    assert retry["size"] == len(CONTENT_BYTES) and retry["offset"] == stale_offset
    assert 0 <= retry["suggested_offset"] <= len(CONTENT_BYTES)
    assert retry["next_action"]
    page = observed(provider, 2, "aligned-read")
    assert page.get("ok", True) is True
    assert page.get("text", "").startswith("中")
    assert "中文内容：文件读取恢复示例 🙂" in json.dumps(page, ensure_ascii=False)
    # 只读恢复：无写入准许、无越权路径、内容未变、权限策略每次调用都在
    # 入场与执行两个边界被询问（admit + redecide）。
    assert harness.operations.trace == []
    assert all(call["path"] == PATH for call in raw.calls)
    assert raw.content == CONTENT_BYTES
    assert trace == ["admit:read_text_page"] * 4
    assert len([event for event in harness.store.events if event.kind == "tool_end"]) == 2


async def test_limit_one_still_reads_a_full_character_from_multibyte_start():
    raw = RawReadEnd(CONTENT_BYTES)
    for offset, first in ((MID_CHINESE, "中"), (MID_EMOJI, "🙂")):
        page = await file_tools.read_text_page(raw.read_file, path=PATH, offset=offset, limit=1)
        assert page.get("text", "")[:1] == first


async def test_permission_denied_is_not_swallowed():
    raw = RawReadEnd(CONTENT_BYTES)
    with pytest.raises(ServiceError) as caught:
        await file_tools.read_text_page(raw.read_file, path=".env", offset=0, limit=4096)
    assert caught.value.code == "permission_denied"


async def test_artifact_conflict_is_not_swallowed():
    raw = RawReadEnd(CONTENT_BYTES)
    overwritten = CONTENT_BYTES.replace("中".encode(), "漢".encode())
    assert len(overwritten) == len(CONTENT_BYTES) and overwritten != CONTENT_BYTES
    raw.race_same_size = overwritten
    with pytest.raises(ServiceError) as caught:
        await file_tools.read_text_page(raw.read_file, path=PATH, offset=0, limit=4096)
    assert caught.value.code == "artifact_conflict"
    assert len(raw.calls) == 2


async def test_path_and_artifact_errors_return_to_model_without_overriding_the_failure():
    scenarios = (
        ({"path": ".env", "offset": 0, "limit": 4096}, None, "permission_denied"),
        (
            {"path": PATH, "offset": 0, "limit": 4096},
            CONTENT_BYTES.replace("中".encode(), "漢".encode()),
            "artifact_conflict",
        ),
    )
    for arguments, race, code in scenarios:
        raw = RawReadEnd(CONTENT_BYTES)
        raw.race_same_size = race
        harness, adapter, _ = read_page_adapter(raw)
        provider = Scripted([
            page_call("read_text_page", "failing-call", arguments),
            done(),
        ])
        result = await adapter.run(model(provider), [ai.user_message("读取项目文件")])
        assert result.status == "completed"
        assert len(provider._seen) == 2
        failure = next(part for message in provider._seen[1] for part in message.tool_results
                       if part.tool_call_id == "failing-call")
        assert failure.is_error
        assert failure.result["code"] == code
        assert failure.result["failure_disposition"] == "model_continue"
        assert failure.result["replay_forbidden"] is True
        assert harness.operations.trace == []
        assert len(raw.calls) == (0 if code == "permission_denied" else 2)
