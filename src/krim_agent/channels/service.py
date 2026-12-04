"""One channel facade assembled by C0; no implicit workers or provider clients."""

from __future__ import annotations

import time
from collections.abc import Callable, Mapping

from krim_agent.collaboration.ports import ChannelAdapter, MessageAcceptor

from .contracts import ChannelHost, ChannelStore
from .identities import IdentityService
from .inbox import InboxService
from .installations import InstallationService
from .outbox import OutboxService


class ChannelService:
    def __init__(
        self,
        store: ChannelStore,
        host: ChannelHost,
        acceptor: MessageAcceptor,
        adapters: Mapping[str, ChannelAdapter],
        *,
        clock: Callable[[], float] = time.time,
        max_chars: int = 4000,
    ) -> None:
        self.installations = InstallationService(store, host, clock=clock)
        self.identities = IdentityService(store, host, self.installations, clock=clock)
        self.inbox = InboxService(
            store, host, self.installations, self.identities, acceptor, clock=clock
        )
        self.outbox = OutboxService(
            store, host, self.installations, adapters, clock=clock, max_chars=max_chars
        )
