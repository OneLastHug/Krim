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

# The original execution mapping is immutable history. A planner can admit one
# subsequent execution Turn without overwriting its original source or Run.
execution_continuations = Table(
    "collab_execution_continuations", metadata,
    Column("delivery_id", String(128), ForeignKey("collab_execution_deliveries.delivery_id"),
           primary_key=True),
    Column("revision", Integer, nullable=False),
    Column("state", String(32), nullable=False),
    Column("planner", JSON, nullable=False),
    Column("proposal", JSON),
    Column("request_key", String(128)),
    Column("request_hash", String(64)),
    Column("boundary", JSON),
    Column("next_segment_id", String(128), ForeignKey("collab_execution_segments.id"), unique=True),
    Column("next_session_id", String(36), ForeignKey("sessions.id"), unique=True),
    Column("next_turn_id", String(36), ForeignKey("turns.id"), unique=True),
    Column("next_run_id", String(36), ForeignKey("runs.id"), unique=True),
    Column("next_launch", JSON),
    Column("next_agent_grant", JSON),
    Column("next_projection_hash", String(64)),
    Column("consumer_state", String(16)),
    Column("consumer_record", JSON),
    Column("consumer_revision", Integer),
    Column("consumer_segment_id", String(128), ForeignKey("collab_execution_segments.id"),
           unique=True),
    Column("consumer_session_id", String(36), ForeignKey("sessions.id"), unique=True),
    Column("consumer_turn_id", String(36), ForeignKey("turns.id"), unique=True),
    Column("consumer_run_id", String(36), ForeignKey("runs.id"), unique=True),
    Column("consumer_launch", JSON),
    Column("consumer_agent_grant", JSON),
    Column("consumer_projection_hash", String(64)),
    Column("code", String(64)),
    Column("created_at", Float, nullable=False),
    Column("updated_at", Float, nullable=False),
    CheckConstraint("revision >= 1"),
    CheckConstraint("state IN ('planning','proposed','boundary_closed','continued',"
                    "'execution','blocked','cancelled')"),
    CheckConstraint("consumer_state IS NULL OR consumer_state IN "
                    "('reserved','admitted','waiting','completed','blocked','cancelled')"),
    CheckConstraint("consumer_revision IS NULL OR consumer_revision >= 1"),
    CheckConstraint("consumer_turn_id IS NULL OR (consumer_segment_id IS NOT NULL AND "
                    "consumer_session_id IS NOT NULL AND consumer_launch IS NOT NULL AND "
                    "consumer_record IS NOT NULL)"),
    CheckConstraint("consumer_run_id IS NULL OR consumer_turn_id IS NOT NULL"),
    CheckConstraint("(proposal IS NULL AND request_key IS NULL AND request_hash IS NULL) OR "
                    "(proposal IS NOT NULL AND request_key IS NOT NULL "
                    "AND request_hash IS NOT NULL)"),
    CheckConstraint("state NOT IN ('boundary_closed','continued') OR "
                    "(boundary IS NOT NULL AND proposal IS NOT NULL)"),
    CheckConstraint("state != 'continued' OR (next_segment_id IS NOT NULL AND "
                    "next_session_id IS NOT NULL AND next_turn_id IS NOT NULL AND "
                    "next_launch IS NOT NULL)"),
    CheckConstraint("next_run_id IS NULL OR next_turn_id IS NOT NULL"),
)
CONTINUATION_TABLE_NAMES = frozenset({execution_continuations.name})
EXECUTION_TABLES = (
    execution_threads, execution_segments, execution_deliveries, execution_publications,
    execution_continuations,
)
EXECUTION_TABLE_NAMES = frozenset(table.name for table in EXECUTION_TABLES)


async def migrate_collaboration_execution(connection: AsyncConnection) -> None:
    """Borrow the caller's migration transaction; assign no schema version here."""
    await connection.run_sync(lambda conn: metadata.create_all(conn, tables=list(EXECUTION_TABLES)))
