"""Explicit, single-use external identity binding; names never identify accounts."""

from __future__ import annotations

import hashlib
import secrets
import time
from collections.abc import Callable

from sqlalchemy import insert, select, update
from sqlalchemy.ext.asyncio import AsyncConnection

from krim_agent.collaboration.channel_contracts import VerifiedChannelEvent
from krim_agent.collaboration.contracts import ParticipantRef
from krim_agent.contracts import ServiceError
from krim_agent.security import PrincipalContext
from krim_agent.storage.channel_models import channel_identities, channel_identity_challenges

from .contracts import ChannelHost, ChannelStore, ExternalIdentity, IdentityChallenge
from .installations import InstallationService


def token_hash(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


class IdentityService:
    def __init__(
        self,
        store: ChannelStore,
        host: ChannelHost,
        installations: InstallationService,
        *,
        clock: Callable[[], float] = time.time,
    ) -> None:
        self.store, self.host, self.installations, self.clock = store, host, installations, clock

    async def resolve(
        self,
        conn: AsyncConnection,
        installation_id: str,
        external_user_id: str,
    ) -> ExternalIdentity | None:
        row = (
            (
                await conn.execute(
                    select(channel_identities).where(
                        channel_identities.c.installation_id == installation_id,
                        channel_identities.c.external_user_id == external_user_id,
                    )
                )
            )
            .mappings()
            .first()
        )
        if row is None or not row["active"]:
            return None
        return ExternalIdentity(
            sender=ParticipantRef(
                kind="external", id=external_user_id, installation_id=installation_id
            ),
            principal_id=row["principal_id"],
            revision=row["revision"],
            active=True,
        )

    async def challenge(
        self,
        actor: PrincipalContext,
        installation_id: str,
        external_user_id: str,
        *,
        lifetime: float = 300,
    ) -> IdentityChallenge:
        if not external_user_id.strip() or len(external_user_id) > 512 or not 0 < lifetime <= 600:
            raise ServiceError("invalid_input", 422)
        token = secrets.token_urlsafe(32)
        identity = secrets.token_hex(16)
        expires = self.clock() + lifetime

        async def operation(conn: AsyncConnection) -> IdentityChallenge:
            await self.host.principal(actor, connection=conn)
            installation = await self.installations.resolve(conn, installation_id)
            actor.member(installation.workspace_id)
            await conn.execute(
                insert(channel_identity_challenges).values(
                    id=identity,
                    token_hash=token_hash(token),
                    installation_id=installation_id,
                    principal_id=actor.principal_id,
                    principal_generation=actor.generation,
                    external_user_id=external_user_id,
                    expires_at=expires,
                )
            )
            return IdentityChallenge(id=identity, token=token, expires_at=expires)

        async def confirm() -> IdentityChallenge | None:
            async def read(conn: AsyncConnection) -> IdentityChallenge | None:
                found = await conn.scalar(
                    select(channel_identity_challenges.c.id).where(
                        channel_identity_challenges.c.id == identity,
                    )
                )
                return (
                    IdentityChallenge(id=identity, token=token, expires_at=expires)
                    if found
                    else None
                )

            return await self.store.work_read(read)

        return await self.store.work_write(operation, confirm)

    async def confirm_verified(
        self,
        event: VerifiedChannelEvent,
        token: str,
    ) -> ExternalIdentity:
        """Host transport only, after verifying who actually sent this challenge.

        This is deliberately absent from the ordinary Krim HTTP management API.
        The provider receiver, never request JSON, establishes event.author_id.
        """
        if event.author_kind != "human" or event.author_id is None:
            raise ServiceError("permission_denied", 403)

        async def operation(conn: AsyncConnection) -> ExternalIdentity:
            await self.installations.resolve(conn, event.installation_id)
            row = (
                (
                    await conn.execute(
                        select(channel_identity_challenges).where(
                            channel_identity_challenges.c.token_hash == token_hash(token),
                        )
                    )
                )
                .mappings()
                .first()
            )
            if (
                row is None
                or row["used_at"] is not None
                or row["expires_at"] <= self.clock()
                or row["installation_id"] != event.installation_id
                or row["external_user_id"] != event.author_id
            ):
                raise ServiceError("permission_denied", 403)
            generation = await self.host.identity_generation(row["principal_id"], connection=conn)
            if generation != row["principal_generation"]:
                raise ServiceError("permission_denied", 403)
            existing = (
                (
                    await conn.execute(
                        select(channel_identities).where(
                            channel_identities.c.installation_id == event.installation_id,
                            channel_identities.c.external_user_id == event.author_id,
                        )
                    )
                )
                .mappings()
                .first()
            )
            # An already linked external account is not transferable by guessing its ID.
            if existing is not None and existing["principal_id"] != row["principal_id"]:
                raise ServiceError("key_conflict", 409)
            revision = existing["revision"] + 1 if existing else 1
            values = dict(
                principal_id=row["principal_id"], revision=revision, active=1, bound_at=self.clock()
            )
            if existing:
                await conn.execute(
                    update(channel_identities)
                    .where(
                        channel_identities.c.installation_id == event.installation_id,
                        channel_identities.c.external_user_id == event.author_id,
                    )
                    .values(**values)
                )
            else:
                await conn.execute(
                    insert(channel_identities).values(
                        installation_id=event.installation_id,
                        external_user_id=event.author_id,
                        **values,
                    )
                )
            await conn.execute(
                update(channel_identity_challenges)
                .where(
                    channel_identity_challenges.c.id == row["id"],
                )
                .values(used_at=self.clock())
            )
            return ExternalIdentity(
                sender=event.sender(),
                principal_id=row["principal_id"],
                revision=revision,
                active=True,
            )

        async def confirm() -> ExternalIdentity | None:
            # A lost return is uncertain, not permission to consume another challenge.
            return None

        return await self.store.work_write(operation, confirm)

    async def revoke(
        self,
        actor: PrincipalContext,
        installation_id: str,
        external_user_id: str,
    ) -> None:
        async def operation(conn: AsyncConnection) -> bool:
            await self.host.principal(actor, connection=conn)
            installation = await self.installations.resolve(conn, installation_id, active=False)
            identity = await self.resolve(conn, installation_id, external_user_id)
            if identity is None:
                raise ServiceError("not_found", 404)
            if actor.principal_id != identity.principal_id:
                actor.owns(installation.workspace_id, installation.owner_id, write=True)
            await conn.execute(
                update(channel_identities)
                .where(
                    channel_identities.c.installation_id == installation_id,
                    channel_identities.c.external_user_id == external_user_id,
                )
                .values(active=0, revision=identity.revision + 1)
            )
            return True

        async def confirm() -> bool | None:
            return None

        await self.store.work_write(operation, confirm)
