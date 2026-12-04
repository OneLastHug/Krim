"""Installation capability checks: unknown and permission-required fail closed."""

from krim_agent.collaboration.channel_contracts import ChannelCapabilities, ChannelFeature
from krim_agent.contracts import ServiceError


def require_capability(capabilities: ChannelCapabilities, feature: ChannelFeature) -> None:
    if capabilities.state(feature) != "supported":
        raise ServiceError("permission_denied", 403)
