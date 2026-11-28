"""Character-aligned model text reads, real project bytes and version fences."""
import asyncio
import base64
import hashlib
import uuid
from types import SimpleNamespace

import pytest

from krim_agent.contracts import ServiceError
from krim_agent.development.file_tools import read_text_page
from krim_agent.sandbox.filesystem import ProjectFiles


@pytest.fixture
def project_reader(tmp_path):
    environment, project = str(uuid.uuid4()), str(uuid.uuid4())
    files = ProjectFiles(tmp_path)
    files.create(environment, project)
    root = tmp_path / environment / "projects" / project / "content"
    calls = []

    async def read_file(*, _include_stat_token=False, **kwargs):
        calls.append(dict(kwargs))
        result = files.read(environment, project, **kwargs)
        if not _include_stat_token:
            result.pop("stat_token", None)
        return {**result, "project_id": project, "generation": 1, "may_change": False}

    try:
        yield root, read_file, calls
    finally:
        files.close()


@pytest.mark.parametrize("character", ["中", "😀", "é"])
async def test_every_offset_inside_character_reads_from_its_actual_start(project_reader, character):
    root, reader, calls = project_reader
    text = "start:" + character + "尾\n"
    blob = text.encode()
    (root / "text.md").write_bytes(blob)
    for shift in range(len(character.encode())):
        offset = len(b"start:") + shift
        result = await read_text_page(reader, path="text.md", offset=offset, limit=30)
        assert result["requested_offset"] == offset
        assert result["offset"] == len(b"start:")
        assert result["text"] == character + "尾\n"
        assert result["next_offset"] == len(blob) and result["eof"]
        assert result["sha256"] == hashlib.sha256(blob).hexdigest()
        assert "stat_token" not in result
        assert "expected_sha256" not in calls[-1]  # recompute, do not trust old digest
        assert calls[-1]["offset"] <= offset


@pytest.mark.parametrize("limit", [1, 2, 3, 4, 7, 65536])
async def test_small_pages_advance_and_round_trip_exactly(project_reader, limit):
    root, reader, _ = project_reader
    text = "a中😀é\r\n末尾无换行"
    blob = text.encode()
    (root / "text.md").write_bytes(blob)
    parts, offset = [], 0
    while offset < len(blob):
        result = await read_text_page(reader, path="text.md", offset=offset, limit=limit)
        assert result["offset"] == offset
        assert result["next_offset"] > offset
        assert result["next_offset"] - offset <= max(limit, 4)
        parts.append(result["text"])
        offset = result["next_offset"]
    assert "".join(parts) == text
    assert result["eof"]


async def test_final_character_boundary_matches_reported_failure(project_reader):
    root, reader, _ = project_reader
    # The original failure requested offset=65600 and limit=390. That byte is
    # the second byte of a Chinese character; the file itself is valid UTF-8.
    blob = b"a" * 65599 + "中".encode() + b"x" * 388
    assert len(blob) == 65990
    (root / "novel.md").write_bytes(blob)
    result = await read_text_page(reader, path="novel.md", offset=65600, limit=390)
    assert result["offset"] == 65599 and result["requested_offset"] == 65600
    assert result["text"] == "中" + "x" * 387
    assert result["next_offset"] == 65989
    rest = await read_text_page(reader, path="novel.md", offset=result["next_offset"], limit=390)
    assert rest["text"] == "x" and rest["eof"]


async def test_empty_file_and_exact_eof_remain_valid_text_pages(project_reader):
    root, reader, _ = project_reader
    (root / "empty").write_bytes(b"")
    result = await read_text_page(reader, path="empty", offset=0, limit=1)
    assert result["text"] == "" and result["eof"] and result["next_offset"] == 0
    (root / "text.md").write_text("中😀", encoding="utf-8")
    result = await read_text_page(reader, path="text.md", offset=7, limit=1)
    assert result["text"] == "" and result["offset"] == result["next_offset"] == 7
    assert result["eof"]


async def test_out_of_range_returns_safe_recovery_without_dispatching_bad_offset(project_reader):
    root, reader, calls = project_reader
    (root / "text.md").write_text("中文", encoding="utf-8")
    result = await read_text_page(reader, path="text.md", offset=1000, limit=1)
    assert result["ok"] is False and result["retryable"] is True
    assert result["reason"] == "offset_out_of_range"
    assert result["size"] == 6 and result["suggested_offset"] == 5
    assert "next_offset" in result["next_action"]
    assert len(calls) == 1 and calls[0]["offset"] == 0
    corrected = await read_text_page(reader, path="text.md", offset=result["suggested_offset"],
                                     limit=1)
    assert corrected["text"] == "文" and corrected["eof"]


@pytest.mark.parametrize("blob,offset", [(b"\xff", 0), (b"\x80a", 0), (b"a\xffb", 1),
                                       (b"\xe4\xb8", 0), (b"\xed\xa0\x80", 1)])
async def test_invalid_utf8_is_not_silently_ignored_or_marked_retryable(
    project_reader, blob, offset,
):
    root, reader, _ = project_reader
    (root / "invalid").write_bytes(blob)
    with pytest.raises(ServiceError, match="invalid_input"):
        await read_text_page(reader, path="invalid", offset=offset, limit=20)


async def test_file_change_between_metadata_and_page_preserves_conflict(project_reader):
    root, reader, _ = project_reader
    path = root / "text.md"
    path.write_text("original 中", encoding="utf-8")
    seen = 0

    async def raced(**kwargs):
        nonlocal seen
        seen += 1
        if seen == 2:
            path.write_text("changed 😀", encoding="utf-8")
        return await reader(**kwargs)

    with pytest.raises(ServiceError, match="artifact_conflict"):
        await read_text_page(raced, path="text.md", offset=3, limit=4)


@pytest.mark.parametrize("code", ["permission_denied", "storage_unavailable", "cancelled"])
async def test_read_failures_keep_their_original_code(code):
    async def denied(**kwargs):
        raise ServiceError(code)

    with pytest.raises(ServiceError, match=code):
        await read_text_page(denied, path="text.md", offset=3, limit=4)


async def test_task_cancellation_is_not_converted_into_a_recoverable_read_error():
    async def cancelled(**kwargs):
        raise asyncio.CancelledError

    with pytest.raises(asyncio.CancelledError):
        await read_text_page(cancelled, path="text.md")


async def test_development_read_dispatch_uses_authorized_aligned_reader(project_reader):
    from krim_agent.development.service import DevelopmentService, ReadInput

    root, reader, _ = project_reader
    (root / "text.md").write_text("中文😀", encoding="utf-8")
    actor = object()
    calls = []

    async def authorized_read(actual_actor, project_id, **kwargs):
        assert actual_actor is actor and project_id == "authorized-project"
        calls.append(kwargs)
        return await reader(**kwargs)

    scope = SimpleNamespace(actor=actor, environment=SimpleNamespace(
        project_id="authorized-project",
    ))
    service = SimpleNamespace(current=lambda invocation: scope,
                              sandbox=SimpleNamespace(read_file=authorized_read))
    result = await DevelopmentService.execute(
        service, object(), ReadInput(path="text.md", offset=2, limit=1), None,
    )
    assert result["text"] == "中" and result["offset"] == 0
    assert result["requested_offset"] == 2 and result["next_offset"] == 3
    assert len(calls) == 2
    retry = await DevelopmentService.execute(
        service, object(), ReadInput(path="text.md", offset=1000, limit=1), None,
    )
    assert retry["ok"] is False and retry["retryable"] is True


async def test_raw_byte_reader_does_not_change_download_semantics(project_reader):
    root, reader, _ = project_reader
    blob = "中文😀".encode()
    (root / "text.md").write_bytes(blob)
    raw = await reader(path="text.md", offset=1, limit=2)
    assert raw["offset"] == 1
    assert base64.b64decode(raw["data"]) == blob[1:3]
