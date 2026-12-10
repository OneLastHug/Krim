"""Deterministic, projection-only folding of large historical tool payloads.

Pruning runs strictly on the transient model-request projection and never
mutates persisted SQLite run events, snapshots, or audit trails. It preserves
message count, role ordering, ``call_id`` pairings, and the most recent tool
steps verbatim while replacing older large tool arguments/results with compact
traceable placeholders.
"""

from __future__ import annotations

import hashlib
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any

from pydantic import JsonValue

from krim_agent.contracts import Message, encoded, parse_json

DEFAULT_PRUNE_KEEP_STEPS = 4
DEFAULT_PRUNE_MIN_BYTES = 2048

_PROTECTED_TOOLS = frozenset({"view_image", "ask_user", "exit_plan_mode"})
_HEAD_CHARS = 320
_TAIL_CHARS = 200


@dataclass(frozen=True, slots=True)
class PruningStats:
    pruned_calls: int = 0
    pruned_results: int = 0
    saved_bytes: int = 0


def _sha256_prefix(raw: bytes) -> str:
    return hashlib.sha256(raw).hexdigest()[:12]


def _utf8_len(text: str) -> int:
    return len(text.encode("utf-8"))


def _clip_text(text: str, head: int = _HEAD_CHARS, tail: int = _TAIL_CHARS) -> str:
    if len(text) <= head + tail + 64:
        return text
    raw = text.encode("utf-8")
    omitted = len(text) - head - tail
    return (
        f"{text[:head]}\n"
        f"...[已折叠 {omitted} 字符 / 原总计 {len(raw)} bytes, sha256={_sha256_prefix(raw)}]...\n"
        f"{text[-tail:]}"
    )


def _contains_media(value: Any) -> bool:
    if isinstance(value, str):
        return "data:image/" in value or '"media_ref"' in value
    if isinstance(value, dict):
        if "media" in value or "image_url" in value or "media_ref" in value:
            return True
        return any(_contains_media(child) for child in value.values())
    if isinstance(value, list):
        return any(_contains_media(child) for child in value)
    return False


def _prune_call_arguments(
    name: str,
    arguments: dict[str, JsonValue],
    min_bytes: int,
) -> tuple[dict[str, JsonValue], int]:
    if name in _PROTECTED_TOOLS:
        return arguments, 0
    raw_before = encoded(arguments).encode("utf-8")
    if len(raw_before) <= min_bytes:
        return arguments, 0

    updated: dict[str, JsonValue] = dict(arguments)
    changed = False
    path_label = arguments.get("path") if isinstance(arguments.get("path"), str) else "<unknown>"

    if name == "write":
        content = arguments.get("content")
        if isinstance(content, str) and _utf8_len(content) > min_bytes:
            raw = content.encode("utf-8")
            lines = content.count("\n") + (1 if content else 0)
            updated["content"] = (
                f"[已折叠历史 write 内容: {path_label}, {len(raw)} bytes, {lines} lines, "
                f"sha256={_sha256_prefix(raw)}；如需查看请调用 read]"
            )
            changed = True
    elif name == "edit":
        for field in ("old_text", "new_text", "old_string", "new_string", "content"):
            val = arguments.get(field)
            if isinstance(val, str) and _utf8_len(val) > max(512, min_bytes // 2):
                raw = val.encode("utf-8")
                updated[field] = (
                    f"[已折叠历史 edit.{field}: {path_label}, {len(raw)} bytes, "
                    f"sha256={_sha256_prefix(raw)}]"
                )
                changed = True
        edits = arguments.get("edits")
        if isinstance(edits, list) and len(encoded(edits).encode("utf-8")) > min_bytes:
            compact_edits: list[JsonValue] = []
            for item in edits:
                if isinstance(item, dict):
                    compact_item = dict(item)
                    for field in ("old_text", "new_text", "old_string", "new_string"):
                        val = compact_item.get(field)
                        if isinstance(val, str) and _utf8_len(val) > 512:
                            raw = val.encode("utf-8")
                            compact_item[field] = (
                                f"[已折叠 edit.{field}: {len(raw)} bytes, "
                                f"sha256={_sha256_prefix(raw)}]"
                            )
                            changed = True
                    compact_edits.append(compact_item)
                else:
                    compact_edits.append(item)
            if changed:
                updated["edits"] = compact_edits
    else:
        for key, val in arguments.items():
            if isinstance(val, str) and _utf8_len(val) > min_bytes and not _contains_media(val):
                raw = val.encode("utf-8")
                updated[key] = (
                    f"[已折叠历史 {name}.{key}: {len(raw)} bytes, sha256={_sha256_prefix(raw)}]"
                )
                changed = True

    if not changed:
        return arguments, 0
    raw_after = encoded(updated).encode("utf-8")
    saved = len(raw_before) - len(raw_after)
    if saved <= 0:
        return arguments, 0
    return updated, saved


def _prune_tool_result(
    tool_name: str | None,
    content: str,
    min_bytes: int,
) -> tuple[str, int]:
    if tool_name in _PROTECTED_TOOLS:
        return content, 0
    raw_before = content.encode("utf-8")
    if len(raw_before) <= min_bytes:
        return content, 0
    if "data:image/" in content:
        return content, 0

    try:
        parsed = parse_json(content)
    except ValueError:
        pruned_text = _clip_text(content)
        saved = len(raw_before) - len(pruned_text.encode("utf-8"))
        return (pruned_text, saved) if saved > 0 else (content, 0)

    if _contains_media(parsed):
        return content, 0

    if isinstance(parsed, dict):
        # Preserve small/explicit error diagnostics intact unless massive.
        tools_val = parsed.get("tools")
        if tool_name == "tool_search" and isinstance(tools_val, list):
            compact_tools: list[JsonValue] = []
            for entry in tools_val:
                if isinstance(entry, dict):
                    compact_entry: dict[str, JsonValue] = {}
                    for keep_key in ("name", "handle", "risk"):
                        if keep_key in entry:
                            compact_entry[keep_key] = entry[keep_key]
                    compact_tools.append(compact_entry)
                else:
                    compact_tools.append(entry)
            updated_dict = dict(parsed)
            updated_dict["tools"] = compact_tools
            updated_dict["pruned"] = True
            updated_dict["pruned_note"] = (
                f"已折叠历史 tool_search schema 明细（原 {len(raw_before)} bytes）；"
                "已激活工具已在当前工具列表中。"
            )
            pruned_json = encoded(updated_dict)
            saved = len(raw_before) - len(pruned_json.encode("utf-8"))
            if saved > 0:
                return pruned_json, saved

        text_val = parsed.get("text")
        if tool_name == "read" and isinstance(text_val, str):
            if _utf8_len(text_val) > min_bytes:
                raw_text = text_val.encode("utf-8")
                lines = text_val.count("\n") + (1 if text_val else 0)
                path_label = parsed.get("path") if isinstance(parsed.get("path"), str) else "<file>"
                updated_dict = dict(parsed)
                updated_dict["text"] = (
                    f"[已折叠历史 read 输出: {path_label}, {len(raw_text)} bytes, "
                    f"{lines} lines, sha256={_sha256_prefix(raw_text)}；如需查看请重新调用 read]"
                )
                updated_dict["pruned"] = True
                pruned_json = encoded(updated_dict)
                saved = len(raw_before) - len(pruned_json.encode("utf-8"))
                if saved > 0:
                    return pruned_json, saved

        # Shell / output / generic dict results: clip large string fields or long arrays.
        updated_dict = dict(parsed)
        changed = False
        for key, value in parsed.items():
            if isinstance(value, str) and _utf8_len(value) > min_bytes:
                updated_dict[key] = _clip_text(value)
                changed = True
            elif isinstance(value, list) and len(encoded(value).encode("utf-8")) > min_bytes:
                head_items = value[:8]
                tail_items = value[-3:] if len(value) > 11 else []
                omitted = max(0, len(value) - len(head_items) - len(tail_items))
                if omitted > 0:
                    raw_field_bytes = len(encoded(value).encode("utf-8"))
                    updated_dict[key] = [
                        *head_items,
                        f"[已折叠 {omitted} 条历史项；原字段 {raw_field_bytes} bytes]",
                        *tail_items,
                    ]
                    changed = True
        if changed:
            updated_dict["pruned"] = True
            pruned_json = encoded(updated_dict)
            saved = len(raw_before) - len(pruned_json.encode("utf-8"))
            if saved > 0:
                return pruned_json, saved

    # Fallback for huge non-dict JSON or deeply nested objects that exceeded min_bytes.
    summary_payload: dict[str, JsonValue] = {
        "pruned": True,
        "tool": tool_name or "tool",
        "original_bytes": len(raw_before),
        "sha256": _sha256_prefix(raw_before),
        "preview": _clip_text(content),
    }
    pruned_json = encoded(summary_payload)
    saved = len(raw_before) - len(pruned_json.encode("utf-8"))
    if saved > 0:
        return pruned_json, saved
    return content, 0


def prune_tool_exchanges(
    messages: Sequence[Message],
    *,
    keep_recent_steps: int = DEFAULT_PRUNE_KEEP_STEPS,
    min_bytes: int = DEFAULT_PRUNE_MIN_BYTES,
) -> tuple[list[Message], PruningStats]:
    """Fold oversized historical tool arguments/results outside the recent window.

    Returns a new message list with identical length, role sequence, and
    ``call_id`` bindings plus aggregate byte-savings statistics.
    """
    if keep_recent_steps < 0 or min_bytes < 1:
        raise ValueError("invalid pruning parameters")

    tool_assistant_indices = [
        index
        for index, message in enumerate(messages)
        if message.role == "assistant" and message.tool_calls
    ]
    if len(tool_assistant_indices) <= keep_recent_steps:
        return list(messages), PruningStats()

    cutoff_index = (
        tool_assistant_indices[-keep_recent_steps]
        if keep_recent_steps > 0
        else len(messages)
    )

    # Map call_id -> (tool_name, belongs_to_prunable_assistant_step)
    call_meta: dict[str, tuple[str, bool]] = {}
    pruned_messages: list[Message] = []
    pruned_calls = 0
    pruned_results = 0
    saved_bytes = 0

    for index, message in enumerate(messages):
        if message.role == "assistant" and message.tool_calls:
            prunable = index < cutoff_index
            new_calls: list[dict[str, JsonValue]] | None = None
            for call_idx, call in enumerate(message.tool_calls):
                call_id = call.get("id")
                call_name = call.get("name")
                arguments = call.get("arguments")
                if isinstance(call_id, str) and isinstance(call_name, str):
                    call_meta[call_id] = (call_name, prunable)
                if (
                    prunable
                    and isinstance(call_name, str)
                    and isinstance(arguments, dict)
                ):
                    new_args, delta = _prune_call_arguments(call_name, arguments, min_bytes)
                    if delta > 0:
                        if new_calls is None:
                            new_calls = [dict(item) for item in message.tool_calls]
                        new_calls[call_idx] = {**call, "arguments": new_args}
                        pruned_calls += 1
                        saved_bytes += delta
            if new_calls is not None:
                pruned_messages.append(message.model_copy(update={"tool_calls": new_calls}))
            else:
                pruned_messages.append(message)
        elif message.role == "tool":
            meta = call_meta.get(message.call_id or "")
            if meta is not None and meta[1]:
                new_content, delta = _prune_tool_result(meta[0], message.content, min_bytes)
                if delta > 0:
                    pruned_messages.append(message.model_copy(update={"content": new_content}))
                    pruned_results += 1
                    saved_bytes += delta
                    continue
            pruned_messages.append(message)
        else:
            pruned_messages.append(message)

    return pruned_messages, PruningStats(
        pruned_calls=pruned_calls,
        pruned_results=pruned_results,
        saved_bytes=saved_bytes,
    )


__all__ = [
    "DEFAULT_PRUNE_KEEP_STEPS",
    "DEFAULT_PRUNE_MIN_BYTES",
    "PruningStats",
    "prune_tool_exchanges",
]
