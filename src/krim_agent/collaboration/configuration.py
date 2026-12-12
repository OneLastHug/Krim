"""Host feature switches and scheduling policy for peer collaboration.

No model, credential or workspace authority is defined here. Peer model choices
use the existing model gateway; grants and project bindings remain durable facts.
"""

from __future__ import annotations

from pydantic import Field, model_validator

from krim_agent.collaboration.contracts import RequestedWorkMode
from krim_agent.contracts import StrictModel


class CollaborationConfiguration(StrictModel):
    enabled: bool = True
    channels_enabled: bool = False
    default_work_mode: RequestedWorkMode = "adaptive"
    max_active_deliveries: int = Field(default=8, ge=1)
    delivery_lease_seconds: float = Field(default=30.0, gt=0, le=300)
    max_message_bytes: int = Field(default=262144, ge=256)

    @model_validator(mode="after")
    def channel_dependency(self) -> CollaborationConfiguration:
        if self.channels_enabled and not self.enabled:
            raise ValueError("channel admission requires collaboration to be enabled")
        return self
