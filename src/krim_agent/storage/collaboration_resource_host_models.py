"""Host stop evidence; C0 registers this additive table in the combined schema."""

from sqlalchemy import JSON, Column, Float, ForeignKey, String, Table
from sqlalchemy.ext.asyncio import AsyncConnection

from .models import metadata

collaboration_resource_stop_proofs = Table(
    "collaboration_resource_stop_proofs", metadata,
    Column("job_id", String(128), primary_key=True),
    Column("run_id", String(36), ForeignKey("runs.id"), nullable=False),
    Column("proof", JSON, nullable=False),
    Column("created_at", Float, nullable=False),
)

RESOURCE_HOST_TABLES = (collaboration_resource_stop_proofs,)
RESOURCE_HOST_TABLE_NAMES = frozenset(table.name for table in RESOURCE_HOST_TABLES)


async def migrate_resource_host(connection: AsyncConnection) -> None:
    await connection.run_sync(
        lambda sync: metadata.create_all(sync, tables=list(RESOURCE_HOST_TABLES)),
    )
