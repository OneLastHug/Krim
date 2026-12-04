"""S2 resource/workspace tables; C0 registers migration and schema version.

Importing this module defines tables against the existing metadata only. It does
not upgrade a database, mutate the legacy sandbox lease, or assign a new schema
version. The migration below borrows C0's existing transaction.
"""

from sqlalchemy import (
    JSON,
    CheckConstraint,
    Column,
    Float,
    ForeignKey,
    Index,
    Integer,
    String,
    Table,
    UniqueConstraint,
)
from sqlalchemy.ext.asyncio import AsyncConnection

from .models import metadata

collaboration_resource_owners = Table(
    "collaboration_resource_owners", metadata,
    Column("run_id", String(128), ForeignKey("runs.id"), primary_key=True),
    Column("producer_epoch", Integer, nullable=False),
    Column("cancelled", Integer, nullable=False),
    Column("updated_at", Float, nullable=False),
    CheckConstraint("producer_epoch >= 1"),
    CheckConstraint("cancelled IN (0, 1)"),
)

collaboration_resource_requests = Table(
    "collaboration_resource_requests", metadata,
    Column("ticket", Integer, primary_key=True, autoincrement=True),
    Column("id", String(128), nullable=False, unique=True),
    Column("owner_run_id", String(128), ForeignKey("runs.id"), nullable=False),
    Column("request_key", String(128), nullable=False),
    Column("request_hash", String(64), nullable=False),
    Column("claim", JSON, nullable=False),
    Column("checks", JSON, nullable=False),
    Column("status", String(16), nullable=False),
    Column("lease_epoch", Integer, nullable=False),
    Column("expires_at", Float),
    Column("wait_expires_at", Float),
    Column("job_id", String(128)),
    Column("created_at", Float, nullable=False),
    Column("updated_at", Float, nullable=False),
    UniqueConstraint("owner_run_id", "request_key"),
    CheckConstraint("lease_epoch >= 1"),
    CheckConstraint(
        "status IN ('waiting', 'held', 'job', 'quarantined', 'released', 'cancelled')"
    ),
)
Index("ix_collaboration_resource_status_ticket", collaboration_resource_requests.c.status,
      collaboration_resource_requests.c.ticket)
Index("ix_collaboration_resource_owner", collaboration_resource_requests.c.owner_run_id)

# One row per canonical lock, allowing indexed namespace/identity selection.
collaboration_resource_locks = Table(
    "collaboration_resource_locks", metadata,
    Column("request_id", String(128), ForeignKey("collaboration_resource_requests.id"),
           primary_key=True),
    Column("ordinal", Integer, primary_key=True),
    Column("namespace", String(32), nullable=False),
    Column("resource_id", String(512), nullable=False),
    Column("path", String(1024), nullable=False),
    Column("mode", String(16), nullable=False),
    CheckConstraint("ordinal >= 0"),
    CheckConstraint("mode IN ('shared', 'exclusive')"),
)
Index("ix_collaboration_resource_identity", collaboration_resource_locks.c.namespace,
      collaboration_resource_locks.c.resource_id)

collaboration_workspace_bindings = Table(
    "collaboration_workspace_bindings", metadata,
    Column("binding_id", String(128), primary_key=True),
    Column("agent_id", String(128), nullable=False),
    Column("authority_key", String(64), nullable=False),
    Column("grant", JSON, nullable=False),
    Column("binding", JSON, nullable=False),
    Column("project_id", String(128), nullable=False),
    Column("project_workspace_id", String(128), nullable=False),
    Column("directory", String(1024), nullable=False),
    Column("mode", String(16), nullable=False),
    Column("access", String(8), nullable=False),
    Column("project_generation", Integer, nullable=False),
    Column("project_access_revision", Integer, nullable=False),
    Column("assignment", JSON),
    Column("baseline", JSON),
    Column("operation_id", String(128)),
    Column("status", String(16), nullable=False),
    Column("revision", Integer, nullable=False),
    Column("created_at", Float, nullable=False),
    CheckConstraint("mode IN ('shared', 'isolated')"),
    CheckConstraint("access IN ('read', 'write')"),
    CheckConstraint("status IN ('ready', 'retired')"),
    CheckConstraint("revision >= 1"),
)
Index("ix_collaboration_workspace_authority", collaboration_workspace_bindings.c.authority_key,
      collaboration_workspace_bindings.c.agent_id)

collaboration_workspace_decisions = Table(
    "collaboration_workspace_decisions", metadata,
    Column("authority_key", String(64), primary_key=True),
    Column("request_key", String(128), primary_key=True),
    Column("request_hash", String(64), nullable=False),
    Column("decision", JSON, nullable=False),
    Column("created_at", Float, nullable=False),
)

collaboration_workspace_current = Table(
    "collaboration_workspace_current", metadata,
    Column("authority_key", String(64), primary_key=True),
    Column("agent_id", String(128), primary_key=True),
    Column("binding_id", String(128), ForeignKey("collaboration_workspace_bindings.binding_id"),
           nullable=False),
    Column("revision", Integer, nullable=False),
    CheckConstraint("revision >= 1"),
)

COLLABORATION_RESOURCE_TABLES = (
    collaboration_resource_owners,
    collaboration_resource_requests,
    collaboration_resource_locks,
    collaboration_workspace_bindings,
    collaboration_workspace_decisions,
    collaboration_workspace_current,
)
COLLABORATION_RESOURCE_TABLE_NAMES = frozenset(t.name for t in COLLABORATION_RESOURCE_TABLES)


async def migrate_collaboration_resources(connection: AsyncConnection) -> None:
    """Idempotent additive migration, using the caller's schema transaction."""
    await connection.run_sync(
        lambda sync: metadata.create_all(sync, tables=list(COLLABORATION_RESOURCE_TABLES)),
    )
