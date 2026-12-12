"""Model-facing file inputs and a fixed sandbox worker command."""

from __future__ import annotations

import base64
import codecs
import hashlib
import json
import shlex
from collections.abc import Awaitable, Callable, Iterator
from pathlib import Path
from typing import Any, Literal

from pydantic import Field, field_validator, model_validator

from krim_agent.contracts import ServiceError, StrictModel
from krim_agent.sandbox.filesystem import _parts

WORKER = Path(__file__).with_name("file_worker.py")


class FileInput(StrictModel):
    path: str = Field(min_length=1, max_length=512)

    @field_validator("path")
    @classmethod
    def project_path(cls, value: str) -> str:
        try:
            _parts(value)
        except ServiceError as error:
            if error.code != "invalid_input":
                raise
            # Pydantic reports a field error to the existing no-dispatch input
            # recovery path. Protected project paths remain permission errors.
            raise ValueError("Use a valid project-relative path.") from None
        return value


class WriteInput(FileInput):
    content: str
    expected_sha256: str | None = Field(default=None, pattern=r"^[0-9a-f]{64}$")
    create_parents: bool = True


class RemoveInput(FileInput):
    expected_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")


class EditHunk(StrictModel):
    old_string: str = Field(min_length=1)
    new_string: str
    replace_all: bool = False

    @model_validator(mode="after")
    def changed_hunk(self) -> EditHunk:
        if self.old_string == self.new_string:
            raise ValueError("replacement must differ")
        return self


class EditInput(FileInput):
    expected_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    old_string: str | None = Field(default=None, min_length=1)
    new_string: str | None = None
    replace_all: bool = False
    edits: list[EditHunk] | None = Field(
        default=None,
        min_length=1,
        max_length=64,
        description=(
            "Batch of ordered exact replacements applied atomically in a single call. "
            "Provide either (old_string + new_string) or edits, not both."
        ),
    )

    @model_validator(mode="after")
    def changed_edit(self) -> EditInput:
        has_single = self.old_string is not None or self.new_string is not None
        has_batch = self.edits is not None
        if has_single and has_batch:
            raise ValueError("specify either old_string/new_string or edits, not both")
        if has_batch:
            if self.replace_all:
                raise ValueError("set replace_all on each item in edits")
            return self
        if self.old_string is None or self.new_string is None:
            raise ValueError("old_string and new_string are required")
        if self.old_string == self.new_string:
            raise ValueError("replacement must differ")
        return self


class FindInput(StrictModel):
    include_glob: str = Field(min_length=1, max_length=256)
    path: str = "."
    offset: int = Field(default=0, ge=0)
    limit: int = Field(default=100, ge=1, le=100)


class SearchInput(StrictModel):
    query: str = Field(min_length=1, max_length=256)
    path: str = "."
    include_glob: str | None = None
    mode: Literal["literal", "regex"] = "literal"
    case_sensitive: bool = True
    offset: int = Field(default=0, ge=0)
    limit: int = Field(default=20, ge=1, le=50)
    before: int = Field(default=0, ge=0, le=3)
    after: int = Field(default=0, ge=0, le=3)


def worker_source() -> str:
    return WORKER.read_text(encoding="utf-8")


def implementation_digest(source: str) -> str:
    return hashlib.sha256(
        (source + Path(__file__).read_text(encoding="utf-8") + worker_source()).encode()
    ).hexdigest()


def mutation_chunks(
    request: WriteInput | EditInput | RemoveInput, chunk_size: int = 8192,
) -> Iterator[str]:
    """ASCII JSON chunks for authenticated stdin; chunk_size is a transport window.

    Reiteration produces the identical bytes used by mutation_command's digest.
    Bodies never enter argv, shell syntax or environment variables.
    """
    if not 1 <= chunk_size <= 8192:
        raise ValueError("invalid stdin chunk size")
    payload = {
        "operation": ("edit" if isinstance(request, EditInput)
                      else "remove" if isinstance(request, RemoveInput) else "write"),
        **request.model_dump(mode="json"),
    }
    encoder = json.JSONEncoder(ensure_ascii=True, sort_keys=True, separators=(",", ":"),
                               allow_nan=False)
    for part in encoder.iterencode(payload):
        for start in range(0, len(part), chunk_size):
            yield part[start:start + chunk_size]


def mutation_payload_and_digest(
    request: WriteInput | EditInput | RemoveInput,
) -> tuple[bytes, str]:
    """Return canonical ASCII JSON bytes and SHA-256 hex digest for stdin delivery."""
    digest = hashlib.sha256()
    parts: list[bytes] = []
    for chunk in mutation_chunks(request):
        raw = chunk.encode("ascii")
        digest.update(raw)
        parts.append(raw)
    return b"".join(parts), digest.hexdigest()


def mutation_command(request: WriteInput | EditInput | RemoveInput, source: str) -> str:
    digest = hashlib.sha256()
    for chunk in mutation_chunks(request):
        digest.update(chunk.encode("ascii"))
    # Only the program and an immutable payload digest are passed through argv.
    command = "exec /usr/bin/python3 -I -c " + shlex.quote(source) + " " + digest.hexdigest()
    if len(command) > 32768:
        raise ServiceError("invalid_input", 422)
    return command


async def read_text_page(
    read_file: Callable[..., Awaitable[dict[str, Any]]], *,
    path: str, offset: int = 0, limit: int = 32768,
) -> dict[str, Any]:
    """Character-aligned model text pages over the authorized raw byte reader.

    Raw download/archive reads retain exact byte semantics. Both reads below
    use the normal project authorization path. The second recomputes the file
    digest; supplied digest/stat tokens alone can miss same-size changes on
    filesystems with coarse timestamps. Only a verified out-of-range offset becomes
    a recoverable result; permission, version, storage and encoding errors do
    not get reclassified as model input mistakes.
    """
    FileInput(path=path)
    if (type(offset) is not int or offset < 0 or type(limit) is not int
            or not 1 <= limit <= 65536):
        raise ServiceError("invalid_input", 422)
    metadata = await read_file(path=path, offset=0, limit=4, _include_stat_token=True)
    size = metadata["size"]
    if offset > size:
        return {
            "ok": False, "code": "invalid_input", "reason": "offset_out_of_range",
            "retryable": True, "path": path, "offset": offset, "size": size,
            "suggested_offset": max(0, size - limit),
            "next_action": "Retry read with suggested_offset or offset=0. Offsets are bytes; "
                           "continue subsequent pages at the returned next_offset.",
        }
    # UTF-8 has at most three continuation bytes. Include a small look-behind
    # and enough look-ahead to finish one character even when limit=1.
    start = max(0, offset - 3)
    try:
        window = await read_file(
            path=path, offset=start, limit=min(65536, limit + (offset - start) + 3),
            _include_stat_token=True,
        )
    except ServiceError as error:
        if error.code == "invalid_input":
            # The original metadata proved this offset was in range; a later
            # range rejection indicates a concurrent shrink, not bad input.
            raise ServiceError("artifact_conflict") from None
        raise
    if (window["sha256"] != metadata["sha256"] or window["size"] != size
            or window["stat_token"] != metadata["stat_token"]
            or window.get("generation") != metadata.get("generation")):
        raise ServiceError("artifact_conflict")
    raw = base64.b64decode(window["data"], validate=True)
    index = offset - start
    if offset < size:
        while index > 0 and raw[index] & 0xC0 == 0x80:
            index -= 1
    actual_offset = start + index
    page_bytes = raw[index:index + limit]
    eof = actual_offset + len(page_bytes) >= size
    decoder = codecs.getincrementaldecoder("utf-8")("strict")
    try:
        decoder.decode(page_bytes, final=eof)
        pending = decoder.getstate()[0]
        if page_bytes and len(pending) == len(page_bytes):
            # The caller's page is smaller than its first character. A text
            # page may exceed that requested byte limit by at most three bytes.
            page_bytes = raw[index:index + 4]
            eof = actual_offset + len(page_bytes) >= size
    except UnicodeDecodeError:
        raise ServiceError("invalid_input", 422) from None
    page = text_page({
        **window, "offset": actual_offset, "data": base64.b64encode(page_bytes).decode(),
        "eof": eof,
    })
    page.pop("stat_token", None)
    page.update(
        requested_offset=offset,
        may_change=bool(metadata.get("may_change") or window.get("may_change")),
    )
    return page


def text_page(value: dict[str, Any]) -> dict[str, Any]:
    raw = base64.b64decode(value["data"], validate=True)
    decoder = codecs.getincrementaldecoder("utf-8")("strict")
    try:
        text = decoder.decode(raw, final=value["eof"])
    except UnicodeDecodeError:
        raise ServiceError("invalid_input", 422) from None
    pending = decoder.getstate()[0]
    consumed = len(raw) - len(pending)
    if raw and not consumed:
        raise ServiceError("invalid_input", 422)
    return {key: item for key, item in value.items() if key != "data"} | {
        "text": text,
        "next_offset": value["offset"] + consumed,
        "encoding": "utf-8",
    }
