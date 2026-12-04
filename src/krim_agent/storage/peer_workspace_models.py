"""Schema 27: peer workspace choices, preparation receipts and artifact actions."""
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

peer_workspace_selections = Table(
    "collab_peer_workspace_selections", metadata,
    Column("id", String(128), primary_key=True),
    Column("authority_key", String(64), nullable=False),
    Column("conversation_id", String(128), ForeignKey("collab_conversations.id"), nullable=False),
    Column("agent_id", String(128), ForeignKey("collab_agents.id"), nullable=False),
    Column("revision", Integer, nullable=False),
    Column("request_key", String(128), nullable=False),
    Column("request_hash", String(64), nullable=False),
    Column("request", JSON, nullable=False),
    Column("created_at", Float, nullable=False),
    UniqueConstraint("authority_key", "conversation_id", "agent_id", "revision"),
    UniqueConstraint("authority_key", "request_key"),
    CheckConstraint("revision >= 1"),
)
peer_workspace_preparations = Table(
    "collab_peer_workspace_preparations", metadata,
    Column("id", String(128), primary_key=True),
    Column("segment_id", String(128), ForeignKey("collab_execution_segments.id"),
           nullable=False, unique=True),
    Column("selection_id", String(128), ForeignKey("collab_peer_workspace_selections.id")),
    Column("selection_revision", Integer, nullable=False),
    Column("agent_id", String(128), ForeignKey("collab_agents.id"), nullable=False),
    Column("workspace_agent_id", String(64), nullable=False, unique=True),
    Column("authority_key", String(64), nullable=False),
    Column("grant", JSON, nullable=False),
    Column("intent", JSON, nullable=False),
    Column("state", String(16), nullable=False),
    Column("workspace_binding", JSON),
    Column("run_id", String(36), ForeignKey("runs.id"), unique=True),
    Column("receipt", JSON),
    Column("revision", Integer, nullable=False),
    Column("last_write_revision", Integer, nullable=False),
    Column("clean_write_revision", Integer),
    Column("active_action_id", String(128)),
    Column("created_at", Float, nullable=False),
    Column("updated_at", Float, nullable=False),
    CheckConstraint("state IN ('pending','ready','failed','unknown','retired')"),
    CheckConstraint("revision >= 1 AND selection_revision >= 0 AND last_write_revision >= 0"),
    CheckConstraint("clean_write_revision IS NULL OR clean_write_revision <= last_write_revision"),
)
peer_workspace_artifacts = Table(
    "collab_peer_workspace_artifacts", metadata,
    Column("id", String(128), primary_key=True),
    Column("preparation_id", String(128),
           ForeignKey("collab_peer_workspace_preparations.id"), nullable=False),
    Column("segment_id", String(128), ForeignKey("collab_execution_segments.id"), nullable=False),
    Column("source_run_id", String(36), ForeignKey("runs.id"), nullable=False),
    Column("write_revision", Integer, nullable=False),
    Column("request_key", String(128), nullable=False),
    Column("request_hash", String(64), nullable=False),
    Column("patch", JSON, nullable=False),
    Column("patch_fingerprint", String(64), nullable=False),
    Column("created_at", Float, nullable=False),
    UniqueConstraint("preparation_id", "request_key"),
    CheckConstraint("write_revision >= 0"),
)
peer_workspace_actions = Table(
    "collab_peer_workspace_actions", metadata,
    Column("id", String(128), primary_key=True),
    Column("preparation_id", String(128),
           ForeignKey("collab_peer_workspace_preparations.id"), nullable=False),
    Column("artifact_id", String(128), ForeignKey("collab_peer_workspace_artifacts.id"),
           nullable=False),
    Column("kind", String(16), nullable=False),
    Column("request_key", String(128), nullable=False),
    Column("request_hash", String(64), nullable=False),
    Column("request", JSON, nullable=False),
    Column("state", String(16), nullable=False),
    Column("grant", JSON, nullable=False),
    Column("operation_session_id", String(36), ForeignKey("sessions.id"), unique=True),
    Column("operation_turn_id", String(36), ForeignKey("turns.id"), unique=True),
    Column("operation_run_id", String(36), ForeignKey("runs.id"), unique=True),
    Column("outcome", JSON),
    Column("removed_files", Integer),
    Column("created_at", Float, nullable=False),
    Column("updated_at", Float, nullable=False),
    UniqueConstraint("preparation_id", "request_key"),
    CheckConstraint("kind IN ('integrate','discard')"),
    CheckConstraint("state IN ('accepted','completed','failed','unknown')"),
    CheckConstraint("removed_files IS NULL OR removed_files >= 0"),
)

PEER_WORKSPACE_TABLES = (
    peer_workspace_selections, peer_workspace_preparations,
    peer_workspace_artifacts, peer_workspace_actions,
)
PEER_WORKSPACE_TABLE_NAMES = frozenset(table.name for table in PEER_WORKSPACE_TABLES)


async def migrate_peer_workspaces(connection: AsyncConnection) -> None:
    await connection.run_sync(
        lambda conn: metadata.create_all(conn, tables=list(PEER_WORKSPACE_TABLES)),
    )
