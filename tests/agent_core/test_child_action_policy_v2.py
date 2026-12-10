"""Mapped native action arguments remain bound to the approved child patch."""
from __future__ import annotations

from types import SimpleNamespace

import pytest

from krim_agent.collaboration.workspaces.action_execution import PeerWorkspaceActionExecution
from krim_agent.contracts import encoded
from krim_agent.tools.core import Invocation

PARENT = ".krim/subagent-workspaces/parent"
CHILD = ".krim/subagent-workspaces/child"


def allowed(name, path, *, kind="integrate", **arguments):
    action = SimpleNamespace(
        action_id="action", kind=kind,
        patch=SimpleNamespace(changes=(SimpleNamespace(
            path="value.txt", kind="modified", content="approved", base_sha256="a" * 64,
            result_sha256="b" * 64,
        ),)),
        assignment=SimpleNamespace(directory=CHILD),
        baseline=SimpleNamespace(manifest=()),
    )
    facts = SimpleNamespace(source_view=SimpleNamespace(directory=PARENT),
                            target_view=SimpleNamespace(directory=CHILD))
    invocation = Invocation(
        run_id="control", call_id="op-wsfile-action-1", span_id="span", step_index=0,
        name=name, tool_hash="c" * 64, arguments_json=encoded({"path": path, **arguments}),
    )
    return PeerWorkspaceActionExecution._arguments_allowed(
        action, invocation, child_workspace=facts,
    )


@pytest.mark.parametrize("path", [PARENT, CHILD, PARENT + "/value.txt", CHILD + "/value.txt"])
def test_child_action_reads_only_own_two_views(path):
    assert allowed("read", path)


@pytest.mark.parametrize("path", ["value.txt", ".krim/subagent-workspaces/other/value.txt",
                                  PARENT + "/../outside", PARENT + "/.git/config",
                                  CHILD + "/.krim/other", PARENT + "/a\\b"])
def test_child_action_read_cannot_escape_into_shared_or_nested_managed_paths(path):
    assert not allowed("read", path)


def test_child_integrate_writes_exact_parent_path_content_and_cas_only():
    values = {"content": "approved", "expected_sha256": "a" * 64}
    assert allowed("write", PARENT + "/value.txt", **values)
    assert not allowed("write", CHILD + "/value.txt", **values)
    assert not allowed("write", "value.txt", **values)
    assert not allowed("write", PARENT + "/value.txt", content="changed", expected_sha256="a" * 64)
    assert not allowed("write", PARENT + "/value.txt", content="approved", expected_sha256="d" * 64)


def test_child_discard_removes_child_result_not_parent_baseline():
    assert allowed("remove", CHILD + "/value.txt", kind="discard", expected_sha256="b" * 64)
    assert not allowed("remove", PARENT + "/value.txt", kind="discard", expected_sha256="b" * 64)
    assert not allowed("remove", CHILD + "/value.txt", kind="discard", expected_sha256="a" * 64)
