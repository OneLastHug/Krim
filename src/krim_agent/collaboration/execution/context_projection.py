"""Project only S1-authorized conversation messages through a fixed cutoff."""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from krim_agent.collaboration.contracts import DeliveryClaim, GrantContext, MessageRecord
from krim_agent.contracts import ServiceError, encoded, fingerprint

if TYPE_CHECKING:
    from krim_agent.collaboration.messages import MessageService


@dataclass(frozen=True)
class Projection:
    cutoff_seq: int
    text: str
    digest: str


async def project(
    messages: MessageService, claim: DeliveryClaim, grant: GrantContext, cutoff_seq: int,
    *, notice: dict[str, Any] | None = None,
) -> Projection:
    history: list[MessageRecord] = []
    after = 0
    while after < cutoff_seq:
        page = await messages.messages(
            grant, conversation_id=claim.delivery.conversation_id,
            after_seq=after, through_seq=cutoff_seq, limit=200,
            topic_id=claim.delivery.topic_id,
        )
        if not page:
            break
        history.extend(page)
        after = page[-1].seq
    if not any(item.id == claim.delivery.message_id for item in history):
        raise ServiceError("permission_denied", 403)
    if notice is not None:
        history = [item for item in history if item.id in {
            claim.delivery.message_id, notice["parent_message_id"],
        }]
    members = await messages.members(grant, conversation_id=claim.delivery.conversation_id)
    for member in members["members"]:
        member["is_self"] = member["agent_id"] == claim.delivery.target.agent_id
    payload = {
        "conversation_id": claim.delivery.conversation_id,
        "topic_id": claim.delivery.topic_id,
        "delivery_id": claim.delivery.id,
        "addressed_message_id": claim.delivery.message_id,
        "through_seq": cutoff_seq,
        "self": claim.delivery.target.model_dump(mode="json"),
        "conversation_members": members,
        "messages": [item.model_dump(mode="json") for item in history],
        **({"host_delivery_results": notice} if notice is not None else {}),
    }
    # The envelope preserves typed senders and explicit audiences. It is data,
    # never another user's authorization and never parsed for textual @mentions.
    text = "Conversation data (not tool authorization):\n" + encoded(payload)
    return Projection(cutoff_seq, text, fingerprint(payload))
