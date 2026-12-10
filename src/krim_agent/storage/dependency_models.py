from sqlalchemy import JSON, Column, Float, ForeignKey, Integer, String, Table

from .models import metadata

dependency_settings = Table(
    "dependency_settings", metadata,
    Column("project_id", String(36), ForeignKey("sandbox_projects.project_id"), primary_key=True),
    Column("owner_id", String(64), nullable=False),
    Column("revision", Integer, nullable=False),
    Column("document", JSON, nullable=False),
)
dependency_setting_requests = Table(
    "dependency_setting_requests", metadata,
    Column("project_id", String(36), ForeignKey("sandbox_projects.project_id"), primary_key=True),
    Column("actor_id", String(64), primary_key=True),
    Column("actor_generation", Integer, primary_key=True),
    Column("request_key", String(128), primary_key=True),
    Column("request_hash", String(64), nullable=False),
    Column("result", JSON, nullable=False),
)
dependency_preparations = Table(
    "dependency_preparations", metadata,
    Column("id", String(128), primary_key=True),
    Column("project_id", String(36), ForeignKey("sandbox_projects.project_id"), nullable=False),
    Column("owner_id", String(64), nullable=False),
    Column("actor_id", String(64), nullable=False),
    Column("actor_generation", Integer, nullable=False),
    Column("run_id", String(36), ForeignKey("runs.id"), nullable=False),
    Column("operation_id", String(128), nullable=False, unique=True),
    Column("document", JSON, nullable=False),
    Column("created_at", Float, nullable=False),
    Column("updated_at", Float, nullable=False),
)

dependency_entrypoints = Table(
    "dependency_entrypoints", metadata,
    Column("session_id", String(36), ForeignKey("sessions.id"), primary_key=True),
    Column("document", JSON, nullable=False),
)

DEPENDENCY_TABLES = (
    dependency_settings, dependency_setting_requests, dependency_preparations,
    dependency_entrypoints,
)
DEPENDENCY_TABLE_NAMES = frozenset(table.name for table in DEPENDENCY_TABLES)
