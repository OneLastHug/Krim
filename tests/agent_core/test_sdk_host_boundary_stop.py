"""A host can complete a closed SDK step without sampling or cancelling again."""

from krim_agent.agent_sdk.adapter import HostBoundaryStop
from tests.agent_core.test_subagent_sdk_boundary import generic_adapter, run
from tests.coding_agent.sdk_fixtures import Scripted, done, turn


async def test_host_boundary_stop_returns_closed_history_without_second_sampling():
    seen = []
    decision = HostBoundaryStop("delivery", 2, "a" * 64)

    async def stop(boundary):
        seen.append(boundary)
        return decision

    harness = generic_adapter(step_boundary=stop)
    provider = Scripted([turn(("read", "r1", 1)), done()])
    result = await run(harness, provider)
    assert result.status == "host_completed"
    assert result.boundary_stop == decision
    assert harness.ran == [1]
    assert len(seen) == 1
    assert [message.role for message in result.messages] == ["user", "assistant", "tool"]
    assert len(provider._seen) == 1


async def test_host_boundary_none_preserves_normal_completed_response():
    async def keep_running(boundary):
        return None

    harness = generic_adapter(step_boundary=keep_running)
    provider = Scripted([turn(("read", "r1", 1)), done()])
    result = await run(harness, provider)
    assert result.status == "completed"
    assert result.boundary_stop is None
    assert harness.ran == [1]
    assert len(provider._seen) == 2
