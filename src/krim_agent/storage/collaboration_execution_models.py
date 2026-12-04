"""Peer execution mappings; C0 registers these additive tables and migration."""

from sqlalchemy import (
    JSON,
    CheckConstraint,
    Column,
    Float,
    ForeignKey,
    Integer,
    String,
    Table,
    UniqueConstraint,
)
from sqlalchemy.ext.asyncio import AsyncConnection

from .models import metadata

execution_threads = Table(
    "collab_execution_threads", metadata,
    Column("id", String(128), primary_key=True),
    Column("conversation_id", String(128), ForeignKey("collab_conversations.id"), nullable=False),
    Column("agent_id", String(128), ForeignKey("collab_agents.id"), nullable=False),
    Column("topic_key", String(128), nullable=False),
    Column("generation", Integer, nullable=False),
    Column("current_segment_id", String(128)),
    Column("preparing_delivery_id", String(128)),
    Column("preparing_epoch", Integer),
    Column("preparing_until", Float),
    UniqueConstraint("conversation_id", "agent_id", "topic_key"),
    CheckConstraint("generation >= 1"),
)
execution_segments = Table(
    "collab_execution_segments", metadata,
    Column("id", String(128), primary_key=True),
    Column("thread_id", String(128), ForeignKey("collab_execution_threads.id"), nullable=False),
    Column("generation", Integer, nullable=False),
    Column("context_key", String(64), nullable=False),
    Column("grant", JSON, nullable=False),
    Column("agent", JSON, nullable=False),
    Column("workspace", JSON),
    Column("session_id", String(36), ForeignKey("sessions.id"), unique=True),
    Column("created_at", Float, nullable=False),
    UniqueConstraint("thread_id", "generation"),
)
execution_deliveries = Table(
    "collab_execution_deliveries", metadata,
    Column("delivery_id", String(128), ForeignKey("collab_deliveries.id"), primary_key=True),
    Column("segment_id", String(128), ForeignKey("collab_execution_segments.id"), nullable=False),
    Column("turn_id", String(36), ForeignKey("turns.id"), nullable=False, unique=True),
    Column("run_id", String(36), ForeignKey("runs.id"), unique=True),
    Column("claim", JSON, nullable=False),
    Column("agent_grant", JSON),
    Column("cutoff_seq", Integer, nullable=False),
    Column("projection_hash", String(64), nullable=False),
    Column("status", String(16), nullable=False),
    Column("reply_message_id", String(128), ForeignKey("collab_messages.id")),
    Column("cancel_applied", Integer, nullable=False),
    Column("created_at", Float, nullable=False),
    CheckConstraint("status IN ('active','completed','failed','cancelled')"),
    CheckConstraint("cancel_applied IN (0, 1)"),
)
execution_publications = Table(
    "collab_execution_publications", metadata,
    Column("delivery_id", String(128), ForeignKey("collab_execution_deliveries.delivery_id"),
           primary_key=True),
    Column("request_key", String(128), primary_key=True),
    Column("request", JSON, nullable=False),
    Column("run_id", String(36), ForeignKey("runs.id"), nullable=False),
    Column("grant_id", String(128), ForeignKey("collab_grants.id"), nullable=False),
    Column("epoch", Integer, nullable=False),
)

EXECUTION_TABLES = (
    execution_threads, execution_segments, execution_deliveries, execution_publications,
)
EXECUTION_TABLE_NAMES = frozenset(table.name for table in EXECUTION_TABLES)


async def migrate_collaboration_execution(connection: AsyncConnection) -> None:
    """Borrow the caller's migration transaction; assign no schema version here."""
    await connection.run_sync(lambda conn: metadata.create_all(conn, tables=list(EXECUTION_TABLES)))
