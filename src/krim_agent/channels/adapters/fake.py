"""Deterministic fake transport for loss, rate limits, echo and recovery tests.

This adapter has no credentials, sockets or default background workers. Its
simulated remote receipts can be retained in a SQLite file independently of
Krim's database, so restarting the app does not erase the remote-side effect.
"""

from __future__ import annotations

import asyncio
import sqlite3
from collections import deque
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Literal

from krim_agent.collaboration.channel_contracts import (
    ChannelCapabilities,
    InstallationRef,
    OutboundAttempt,
    SendReceipt,
    VerifiedChannelEvent,
)
from krim_agent.collaboration.contracts import AudienceRequest, TextBlock
from krim_agent.contracts import fingerprint

FakeOutcome = Literal["sent", "rate_limit", "lost_receipt", "timeout_before", "failed"]


class FakeChannelAdapter:
    def __init__(
        self,
        remote_database: Path,
        *,
        retry_after: float = 5,
        on_echo: Callable[[VerifiedChannelEvent], Awaitable[object]] | None = None,
    ) -> None:
        self.path = remote_database
        self.retry_after, self.on_echo = retry_after, on_echo
        self.outcomes: deque[FakeOutcome] = deque()
        self.calls: list[OutboundAttempt] = []
        self.lookups: list[OutboundAttempt] = []
        self.entered = asyncio.Event()
        self.release: asyncio.Event | None = None
        with self._connect() as conn:
            conn.execute(
                "CREATE TABLE IF NOT EXISTS remote_messages ("
                "installation TEXT NOT NULL, send_key TEXT NOT NULL, "
                "message_id TEXT NOT NULL, payload_hash TEXT NOT NULL, "
                "PRIMARY KEY(installation,send_key))"
            )

    def _connect(self) -> sqlite3.Connection:
        return sqlite3.connect(self.path)

    def queue(self, *outcomes: FakeOutcome) -> None:
        self.outcomes.extend(outcomes)

    def count(self) -> int:
        with self._connect() as conn:
            return int(conn.execute("SELECT count(*) FROM remote_messages").fetchone()[0])

    async def capabilities(self, installation: InstallationRef) -> ChannelCapabilities:
        return ChannelCapabilities(
            installation_id=installation.id,
            revision=installation.revision,
            features={
                "group": "supported",
                "direct": "supported",
                "send": "supported",
                "proactive_send": "supported",
                "query_send": "supported",
                "idempotent_send": "supported",
                "receive_unmentioned": "supported",
            },
        )

    async def send(self, attempt: OutboundAttempt) -> SendReceipt:
        self.calls.append(attempt)
        self.entered.set()
        if self.release is not None:
            await self.release.wait()
        outcome = self.outcomes.popleft() if self.outcomes else "sent"
        if outcome == "timeout_before":
            raise TimeoutError("simulated transport failure before confirmation")
        if outcome == "rate_limit":
            return SendReceipt(
                attempt_id=attempt.id,
                installation_id=attempt.installation.id,
                state="retry_wait",
                retry_after=self.retry_after,
            )
        if outcome == "failed":
            return SendReceipt(
                attempt_id=attempt.id,
                installation_id=attempt.installation.id,
                state="failed",
                code="provider_auth",
            )
        digest = fingerprint(
            {"endpoint": attempt.endpoint.model_dump(mode="json"), "text": attempt.text}
        )
        native_id = (
            "native-"
            + fingerprint(
                {"installation": attempt.installation.id, "key": attempt.idempotency_key}
            )[:32]
        )
        with self._connect() as conn:
            existing = conn.execute(
                "SELECT message_id,payload_hash FROM remote_messages WHERE installation=? "
                "AND send_key=?",
                (attempt.installation.id, attempt.idempotency_key),
            ).fetchone()
            if existing is not None:
                if existing[1] != digest:
                    raise ValueError("fake remote idempotency key conflict")
                native_id = existing[0]
            else:
                conn.execute(
                    "INSERT INTO remote_messages VALUES (?,?,?,?)",
                    (
                        attempt.installation.id,
                        attempt.idempotency_key,
                        native_id,
                        digest,
                    ),
                )
        # Echo deliberately arrives before send returns / external ref commits.
        if self.on_echo is not None:
            await self.on_echo(
                VerifiedChannelEvent(
                    installation_id=attempt.installation.id,
                    event_id="echo:" + native_id,
                    kind="message",
                    endpoint=attempt.endpoint,
                    author_id=attempt.installation.account_id,
                    author_kind="bot",
                    external_message_id=native_id,
                    content=(TextBlock(text=attempt.text),),
                    audience=AudienceRequest(),
                )
            )
        if outcome == "lost_receipt":
            raise TimeoutError("simulated receipt loss after durable remote send")
        return SendReceipt(
            attempt_id=attempt.id,
            installation_id=attempt.installation.id,
            state="sent",
            external_message_ids=(native_id,),
        )

    async def reconcile(self, attempt: OutboundAttempt) -> SendReceipt:
        self.lookups.append(attempt)
        with self._connect() as conn:
            row = conn.execute(
                "SELECT message_id FROM remote_messages WHERE installation=? AND send_key=?",
                (attempt.installation.id, attempt.idempotency_key),
            ).fetchone()
        return SendReceipt(
            attempt_id=attempt.id,
            installation_id=attempt.installation.id,
            state="sent" if row else "unknown",
            external_message_ids=(row[0],) if row else (),
        )
