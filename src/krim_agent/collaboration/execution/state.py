"""Typed service dependencies shared by the execution adapters."""

from __future__ import annotations

from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from krim_agent.collaboration.application import CollaborationApplication
    from krim_agent.collaboration.authority import HostCollaborationAuthorizer
    from krim_agent.collaboration.deliveries import DeliveryService
    from krim_agent.collaboration.messages import MessageService
    from krim_agent.composition import Application
    from krim_agent.storage.sqlite import SQLiteStore

    from .workspace_ports import PeerWorkspaceHost


class ExecutionState:
    collaboration: CollaborationApplication
    application: Application
    store: SQLiteStore
    authorizer: HostCollaborationAuthorizer
    deliveries: DeliveryService
    messages: MessageService
    workspace_host: PeerWorkspaceHost | None
