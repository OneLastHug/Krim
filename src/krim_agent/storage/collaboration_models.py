"""S1 collaboration tables. C0 registers these in the shared schema migration."""

from sqlalchemy import (
    JSON,
    Boolean,
    CheckConstraint,
    Column,
    Float,
    ForeignKey,
    ForeignKeyConstraint,
    Index,
    Integer,
    String,
    Table,
    UniqueConstraint,
)
from sqlalchemy.ext.asyncio import AsyncConnection

from .models import metadata

collab_agents = Table(
    "collab_agents",
    metadata,
    Column("id", String(128), primary_key=True),
    Column("workspace_id", String(128), nullable=False),
    Column("owner_id", String(128), nullable=False),
    Column("current_version", Integer, nullable=False),
    Column("status", String(16), nullable=False),
    Column("created_at", Float, nullable=False),
    CheckConstraint("current_version >= 1"),
    CheckConstraint("status IN ('active', 'paused', 'archived')"),
)
collab_agent_versions = Table(
    "collab_agent_versions",
    metadata,
    Column("agent_id", String(128), ForeignKey("collab_agents.id"), primary_key=True),
    Column("version", Integer, primary_key=True),
    Column("body", JSON, nullable=False),
    Column("created_at", Float, nullable=False),
    CheckConstraint("version >= 1"),
)
collab_conversations = Table(
    "collab_conversations",
    metadata,
    Column("id", String(128), primary_key=True),
    Column("workspace_id", String(128), nullable=False),
    Column("owner_id", String(128), nullable=False),
    Column("project_id", String(128)),
    Column("kind", String(16), nullable=False),
    Column("title", String(256), nullable=False),
    Column("revision", Integer, nullable=False),
    Column("membership_revision", Integer, nullable=False),
    Column("visibility_revision", Integer, nullable=False),
    Column("message_seq", Integer, nullable=False),
    Column("event_seq", Integer, nullable=False),
    Column("created_at", Float, nullable=False),
    CheckConstraint("kind IN ('group', 'direct')"),
    CheckConstraint("revision >= 1 AND membership_revision >= 1 AND visibility_revision >= 1"),
)
collab_members = Table(
    "collab_members",
    metadata,
    Column("conversation_id", String(128), ForeignKey("collab_conversations.id"), primary_key=True),
    Column("participant_key", String(64), primary_key=True),
    Column("participant", JSON, nullable=False),
    Column("kind", String(16), nullable=False),
    Column("participant_id", String(512), nullable=False),
    Column("status", String(16), nullable=False),
    Column("role", String(16), nullable=False),
    Column("joined_visibility_revision", Integer, nullable=False),
    Column("created_at", Float, nullable=False),
    CheckConstraint("status IN ('active', 'paused', 'left')"),
    CheckConstraint("role IN ('manager', 'member')"),
)
collab_topics = Table(
    "collab_topics",
    metadata,
    Column("id", String(128), primary_key=True),
    Column("conversation_id", String(128), ForeignKey("collab_conversations.id"), nullable=False),
    Column("title", String(256), nullable=False),
    Column("created_at", Float, nullable=False),
)
collab_grants = Table(
    "collab_grants",
    metadata,
    Column("id", String(128), primary_key=True),
    Column("conversation_id", String(128), ForeignKey("collab_conversations.id"), nullable=False),
    Column("revision", Integer, nullable=False),
    Column("context", JSON, nullable=False),
    Column("allowed_agent_ids", JSON),
    Column("revoked", Boolean, nullable=False),
    Column("updated_at", Float, nullable=False),
)
collab_messages = Table(
    "collab_messages",
    metadata,
    Column("id", String(128), primary_key=True),
    Column("conversation_id", String(128), ForeignKey("collab_conversations.id"), nullable=False),
    Column("topic_id", String(128), ForeignKey("collab_topics.id")),
    Column("sender_key", String(64), nullable=False),
    Column("request_key", String(128), nullable=False),
    Column("request_hash", String(64), nullable=False),
    Column("seq", Integer, nullable=False),
    Column("revision", Integer, nullable=False),
    Column("body", JSON, nullable=False),
    Column("accepted", JSON, nullable=False),
    Column("created_at", Float, nullable=False),
    UniqueConstraint("conversation_id", "sender_key", "request_key"),
    UniqueConstraint("conversation_id", "seq"),
)
collab_message_revisions = Table(
    "collab_message_revisions",
    metadata,
    Column("message_id", String(128), ForeignKey("collab_messages.id"), primary_key=True),
    Column("revision", Integer, primary_key=True),
    Column("request_key", String(128), nullable=False),
    Column("request_hash", String(64), nullable=False),
    Column("body", JSON, nullable=False),
    UniqueConstraint("message_id", "request_key"),
)
collab_deliveries = Table(
    "collab_deliveries",
    metadata,
    Column("id", String(128), primary_key=True),
    Column("message_id", String(128), ForeignKey("collab_messages.id"), nullable=False),
    Column("conversation_id", String(128), ForeignKey("collab_conversations.id"), nullable=False),
    Column("target_agent_id", String(128), nullable=False),
    Column("target_version", Integer, nullable=False),
    Column("intent", JSON, nullable=False),
    Column("status", String(32), nullable=False),
    Column("worker_id", String(128)),
    Column("epoch", Integer, nullable=False),
    Column("expires_at", Float),
    Column("launch", JSON),
    Column("launch_turn_id", String(36), ForeignKey("turns.id"), unique=True),
    Column("code", String(64)),
    Column("reply_message_id", String(128), ForeignKey("collab_messages.id")),
    Column("created_at", Float, nullable=False),
    UniqueConstraint("message_id", "target_agent_id"),
    ForeignKeyConstraint(
        ["target_agent_id", "target_version"],
        ["collab_agent_versions.agent_id", "collab_agent_versions.version"],
    ),
    CheckConstraint("epoch >= 0"),
    CheckConstraint(
        "status IN ('queued','held','running','waiting_input','waiting_child',"
        "'waiting_resource','completed','failed','cancelled')"
    ),
)
Index("ix_collab_delivery_claim", collab_deliveries.c.status, collab_deliveries.c.created_at)
collab_events = Table(
    "collab_events",
    metadata,
    Column("id", String(128), primary_key=True),
    Column("conversation_id", String(128), ForeignKey("collab_conversations.id"), nullable=False),
    Column("seq", Integer, nullable=False),
    Column("body", JSON, nullable=False),
    Column("visibility_revision", Integer, nullable=False),
    UniqueConstraint("conversation_id", "seq"),
)

COLLABORATION_TABLES = (
    collab_agents,
    collab_agent_versions,
    collab_conversations,
    collab_members,
    collab_topics,
    collab_grants,
    collab_messages,
    collab_message_revisions,
    collab_deliveries,
    collab_events,
)
COLLABORATION_TABLE_NAMES = {table.name for table in COLLABORATION_TABLES}


async def migrate_collaboration(connection: AsyncConnection) -> None:
    """Append-only DDL; C0 invokes inside its versioned migration transaction."""
    await connection.run_sync(
        lambda conn: metadata.create_all(conn, tables=list(COLLABORATION_TABLES)),
    )
