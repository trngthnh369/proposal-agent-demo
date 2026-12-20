"""Graph wiring guards that need no database."""

from __future__ import annotations

from typing import Any, cast

import pytest

from proposal_agent.api.test_hooks import TestPauseController
from proposal_agent.graph.barrier import NodeBarrier
from proposal_agent.graph.build import GraphDeps, build_graph
from proposal_agent.runs.transitions import Outcome, RunStatus, status_for_outcome


def _deps(
    barrier: NodeBarrier | None = None,
    pause: TestPauseController | None = None,
) -> GraphDeps:
    unused = cast(Any, None)
    return GraphDeps(
        pool=unused,
        drafter=unused,
        retriever=unused,
        delivery=unused,
        barrier=barrier,
        pause=pause,
    )


def test_the_barrier_is_refused_outside_test_configuration() -> None:
    with pytest.raises(ValueError, match="TESTING_ENABLED"):
        build_graph(_deps(NodeBarrier("draft")), checkpointer=None, testing_enabled=False)


def test_the_pause_hook_is_refused_outside_test_configuration() -> None:
    with pytest.raises(ValueError, match="TESTING_ENABLED"):
        build_graph(_deps(pause=TestPauseController()), checkpointer=None, testing_enabled=False)


@pytest.mark.parametrize("node", ["nope", "review"])
def test_the_barrier_rejects_unknown_nodes_and_the_bare_review_node(node: str) -> None:
    with pytest.raises(ValueError, match="not a graph node the barrier can pause before"):
        NodeBarrier(node)


def test_the_graph_compiles_with_the_planned_nodes() -> None:
    graph = build_graph(_deps(None), checkpointer=None, testing_enabled=False)
    assert set(graph.get_graph().nodes) >= {
        "intake",
        "retrieve",
        "draft",
        "validate",
        "gates",
        "review",
        "apply_edits",
        "create_tasks",
    }


def test_every_outcome_maps_to_a_run_status() -> None:
    assert {status_for_outcome(o) for o in Outcome} == {
        RunStatus.AWAITING_REVIEW,
        RunStatus.COMPLETED,
        RunStatus.REJECTED,
        RunStatus.FAILED,
        RunStatus.DELIVERY_FAILED,
    }
