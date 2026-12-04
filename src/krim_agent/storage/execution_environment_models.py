"""Environment preferences and immutable per-session execution bindings (schema26)."""
from sqlalchemy import JSON, Column, Float, ForeignKey, Integer, String, Table

from .models import metadata

project_execution_environments = Table(
    "project_execution_environments", metadata,
    Column("project_id", String(36), ForeignKey("sandbox_projects.project_id"), primary_key=True),
    Column("principal_id", String(64), ForeignKey("accounts.principal_id"), nullable=False),
    Column("mode", String(16), nullable=False),
    Column("revision", Integer, nullable=False),
    Column("updated_at", Float, nullable=False),
)
session_execution_environments = Table(
    "session_execution_environments", metadata,
    Column("session_id", String(36), ForeignKey("sessions.id"), primary_key=True),
    Column("snapshot", JSON, nullable=False),
    Column("fingerprint", String(64), nullable=False),
    Column("created_at", Float, nullable=False),
)
EXECUTION_ENVIRONMENT_TABLES = (
    project_execution_environments, session_execution_environments,
)
EXECUTION_ENVIRONMENT_TABLE_NAMES = frozenset(t.name for t in EXECUTION_ENVIRONMENT_TABLES)
