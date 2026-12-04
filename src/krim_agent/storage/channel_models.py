"""Channel-owned durable state; registered by C0 with the application's metadata.

No schema version is assigned here. ``migrate`` is idempotent and only creates
these tables inside the caller's transaction. Provider credentials are references
into the existing vault, never plaintext or provider payloads in public views.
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

channel_installations = Table(
    "channel_installations",
    metadata,
    Column("id", String(128), primary_key=True),
    Column("workspace_id", String(128), nullable=False),
    Column("owner_id", String(128), nullable=False),
    Column("provider", String(128), nullable=False),
    Column("tenant_id", String(512), nullable=False),
    Column("account_id", String(512), nullable=False),
    Column("revision", Integer, nullable=False),
    Column("active", Integer, nullable=False),
    Column("credential_ref", String(128)),
    Column("credential_revision", Integer),
    Column("capabilities", JSON, nullable=False),
    Column("created_at", Float, nullable=False),
    Column("updated_at", Float, nullable=False),
    UniqueConstraint("provider", "tenant_id", "account_id"),
    CheckConstraint("revision >= 1"),
    CheckConstraint("active IN (0, 1)"),
)
channel_mutations = Table(
    "channel_mutations",
    metadata,
    Column("owner_id", String(128), primary_key=True),
    Column("request_key", String(128), primary_key=True),
    Column("request_hash", String(64), nullable=False),
    Column("result", JSON, nullable=False),
)
channel_endpoint_bindings = Table(
    "channel_endpoint_bindings",
    metadata,
    Column("id", String(128), primary_key=True),
    Column("installation_id", String(128), ForeignKey("channel_installations.id"), nullable=False),
    Column("room_id", String(512), nullable=False),
    # Empty string is the canonical no-thread value, avoiding SQLite NULL uniqueness.
    Column("thread_id", String(512), nullable=False),
    Column("kind", String(16), nullable=False),
    Column("conversation_id", String(128), nullable=False),
    Column("topic_id", String(128)),
    Column("revision", Integer, nullable=False),
    Column("visibility_revision", Integer, nullable=False),
    Column("inbound", Integer, nullable=False),
    Column("outbound", Integer, nullable=False),
    Column("active", Integer, nullable=False),
    Column("created_at", Float, nullable=False),
    UniqueConstraint("installation_id", "room_id", "thread_id"),
    CheckConstraint("kind IN ('group', 'direct')"),
    CheckConstraint("revision >= 1 AND visibility_revision >= 1"),
)
channel_identities = Table(
    "channel_identities",
    metadata,
    Column(
        "installation_id", String(128), ForeignKey("channel_installations.id"), primary_key=True
    ),
    Column("external_user_id", String(512), primary_key=True),
    Column("principal_id", String(128), nullable=False),
    Column("revision", Integer, nullable=False),
    Column("active", Integer, nullable=False),
    Column("bound_at", Float, nullable=False),
)
channel_identity_challenges = Table(
    "channel_identity_challenges",
    metadata,
    Column("id", String(128), primary_key=True),
    Column("token_hash", String(64), unique=True, nullable=False),
    Column("installation_id", String(128), ForeignKey("channel_installations.id"), nullable=False),
    Column("principal_id", String(128), nullable=False),
    Column("principal_generation", Integer, nullable=False),
    Column("external_user_id", String(512), nullable=False),
    Column("expires_at", Float, nullable=False),
    Column("used_at", Float),
)
channel_inbox = Table(
    "channel_inbox",
    metadata,
    Column("id", String(128), primary_key=True),
    Column("installation_id", String(128), ForeignKey("channel_installations.id"), nullable=False),
    Column("installation_revision", Integer, nullable=False),
    Column("external_event_id", String(512), nullable=False),
    Column("event_hash", String(64), nullable=False),
    Column("business_key", String(64), unique=True),
    Column("business_hash", String(64)),
    Column("event", JSON, nullable=False),
    Column("status", String(20), nullable=False),
    Column("code", String(64)),
    Column("worker_id", String(128)),
    Column("epoch", Integer, nullable=False),
    Column("lease_expires_at", Float),
    Column("accepted_message_id", String(128)),
    Column("created_at", Float, nullable=False),
    Column("updated_at", Float, nullable=False),
    UniqueConstraint("installation_id", "external_event_id"),
    CheckConstraint("status IN ('pending', 'processing', 'accepted', 'ignored', 'failed')"),
)
Index("ix_channel_inbox_pending", channel_inbox.c.status, channel_inbox.c.created_at)
channel_outbox = Table(
    "channel_outbox",
    metadata,
    Column("id", String(128), primary_key=True),
    Column("installation_id", String(128), ForeignKey("channel_installations.id"), nullable=False),
    Column("installation_revision", Integer, nullable=False),
    Column("binding_id", String(128), ForeignKey("channel_endpoint_bindings.id"), nullable=False),
    Column("binding_revision", Integer, nullable=False),
    Column("message_id", String(128), nullable=False),
    Column("message_revision", Integer, nullable=False),
    Column("message_hash", String(64), nullable=False),
    Column("message", JSON, nullable=False),
    Column("part_index", Integer, nullable=False),
    Column("text", String, nullable=False),
    Column("reply_to_external_id", String(512)),
    Column("reply_expires_at", Float),
    Column("status", String(20), nullable=False),
    Column("code", String(64)),
    Column("attempt_number", Integer, nullable=False),
    Column("current_attempt_id", String(128)),
    Column("worker_id", String(128)),
    Column("epoch", Integer, nullable=False),
    Column("lease_expires_at", Float),
    Column("io_epoch", Integer),
    Column("next_attempt_at", Float, nullable=False),
    Column("created_at", Float, nullable=False),
    Column("updated_at", Float, nullable=False),
    UniqueConstraint("message_id", "message_revision", "binding_id", "part_index"),
    CheckConstraint(
        "status IN ('pending', 'sending', 'retry_wait', 'sent', 'unknown', 'failed', 'cancelled')"
    ),
    CheckConstraint("part_index >= 0 AND attempt_number >= 0 AND epoch >= 0"),
)
Index("ix_channel_outbox_pending", channel_outbox.c.status, channel_outbox.c.next_attempt_at)
channel_attempts = Table(
    "channel_attempts",
    metadata,
    Column("id", String(128), primary_key=True),
    Column("outbox_id", String(128), ForeignKey("channel_outbox.id"), nullable=False),
    Column("epoch", Integer, nullable=False),
    Column("payload", JSON, nullable=False),
    Column("io_started_at", Float),
    Column("receipt", JSON),
    Column("created_at", Float, nullable=False),
)
channel_message_refs = Table(
    "channel_message_refs",
    metadata,
    Column("binding_id", String(128), ForeignKey("channel_endpoint_bindings.id"), primary_key=True),
    Column("external_message_id", String(512), primary_key=True),
    Column("message_id", String(128), nullable=False),
    Column("message_revision", Integer, nullable=False),
    Column("part_index", Integer, nullable=False),
    Column("direction", String(16), nullable=False),
    Column("reply_expires_at", Float),
)
channel_rate_limits = Table(
    "channel_rate_limits",
    metadata,
    Column(
        "installation_id", String(128), ForeignKey("channel_installations.id"), primary_key=True
    ),
    # Conservative installation-wide cooldown until adapters supply route buckets.
    Column("not_before", Float, nullable=False),
)

CHANNEL_TABLES = (
    channel_installations,
    channel_mutations,
    channel_endpoint_bindings,
    channel_identities,
    channel_identity_challenges,
    channel_inbox,
    channel_outbox,
    channel_attempts,
    channel_message_refs,
    channel_rate_limits,
)
CHANNEL_TABLE_NAMES = frozenset(table.name for table in CHANNEL_TABLES)


async def migrate(connection: AsyncConnection) -> None:
    """Called by the integrator's schema migration, without committing or changing user_version."""
    await connection.run_sync(lambda sync: metadata.create_all(sync, tables=list(CHANNEL_TABLES)))
