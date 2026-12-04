"""Deterministic public-text projection; never renders tool traces or platform pings."""

from __future__ import annotations

from krim_agent.collaboration.contracts import (
    ArtifactBlock,
    MentionBlock,
    MessageRecord,
    QuoteBlock,
    TextBlock,
)
from krim_agent.contracts import ServiceError


def render_parts(message: MessageRecord, *, max_chars: int = 4000) -> tuple[str, ...]:
    if max_chars < 32 or max_chars > 262144:
        raise ServiceError("invalid_input", 422)
    lines: list[str] = []
    for block in message.content:
        if isinstance(block, TextBlock):
            lines.append(block.text)
        elif isinstance(block, MentionBlock):
            # These labels are not platform-native mentions. S5 must also disable
            # native allowed_mentions / special entities in the send request.
            target = "全体 Agent" if block.target == "all_agents" else block.target.id
            lines.append(f"〔提及：{target}〕")
        elif isinstance(block, QuoteBlock):
            lines.append(f"〔回复：{block.message_id}〕")
            if block.text:
                lines.append("\n".join("> " + line for line in block.text.splitlines()))
        elif isinstance(block, ArtifactBlock):
            # Public names only, not host storage paths, private URLs or credentials.
            lines.append(f"〔附件：{block.artifact.name}〕")
    text = "\n".join(lines)
    if not text.strip():
        raise ServiceError("invalid_input", 422)
    if message.sender.kind == "agent":
        text = f"〔Agent {message.sender.id}〕\n{text}"
    return tuple(text[start : start + max_chars] for start in range(0, len(text), max_chars))
