"""Spike 3: LangGraph human-in-the-loop with the Postgres checkpointer.

A three-node graph (draft -> review -> finalize) pauses in `review` via `interrupt()`.
The run is resumed with `Command(resume=...)` through a NEW saver and a newly compiled
graph, the way the API resumes a run after a process restart (CC1).
Records: whether the interrupted node re-runs from its top, and what the checkpoint
exposes for the reconciler (next tasks, pending interrupts).
"""

from __future__ import annotations

import uuid
from collections import Counter
from typing import TypedDict

from langgraph.checkpoint.postgres.aio import AsyncPostgresSaver
from langgraph.graph import END, START, StateGraph
from langgraph.types import Command, interrupt


class RunState(TypedDict, total=False):
    brief: str
    draft: str
    decision: str
    result: str


def build_graph(entries: Counter[str]) -> StateGraph:
    def draft(state: RunState) -> RunState:
        entries["draft"] += 1
        return {"draft": f"proposal for: {state['brief']}"}

    def review(state: RunState) -> RunState:
        entries["review"] += 1  # counts entries: a re-run on resume shows up here
        answer = interrupt({"draft": state["draft"], "question": "approve or reject"})
        return {"decision": answer["decision"]}

    def finalize(state: RunState) -> RunState:
        entries["finalize"] += 1
        return {"result": f"{state['decision']}: {state['draft']}"}

    graph = StateGraph(RunState)
    graph.add_node("draft", draft)
    graph.add_node("review", review)
    graph.add_node("finalize", finalize)
    graph.add_edge(START, "draft")
    graph.add_edge("draft", "review")
    graph.add_edge("review", "finalize")
    graph.add_edge("finalize", END)
    return graph


async def test_interrupt_persists_and_resumes_through_a_new_saver(pg_dsn: str) -> None:
    entries: Counter[str] = Counter()
    config = {"configurable": {"thread_id": str(uuid.uuid4())}}

    async with AsyncPostgresSaver.from_conn_string(pg_dsn) as saver:
        await saver.setup()
        app = build_graph(entries).compile(checkpointer=saver)
        first = await app.ainvoke({"brief": "Replatform a store"}, config)

        assert "__interrupt__" in first
        snapshot = await app.aget_state(config)
        # What the reconciler can read from the checkpoint alone:
        assert snapshot.next == ("review",)
        assert len(snapshot.interrupts) == 1
        assert snapshot.interrupts[0].value["question"] == "approve or reject"
        assert snapshot.tasks[0].name == "review"
        assert snapshot.tasks[0].interrupts[0].id == snapshot.interrupts[0].id

    # Simulated restart: a fresh saver and a freshly compiled graph, same thread id.
    async with AsyncPostgresSaver.from_conn_string(pg_dsn) as saver:
        app = build_graph(entries).compile(checkpointer=saver)
        final = await app.ainvoke(Command(resume={"decision": "approved"}), config)
        done = await app.aget_state(config)

    assert final["result"] == "approved: proposal for: Replatform a store"
    assert done.next == ()
    assert done.interrupts == ()
    # The interrupted node re-runs from its top on resume; nodes before it do not.
    assert entries == Counter({"draft": 1, "review": 2, "finalize": 1})


async def test_unknown_thread_has_no_pending_work(pg_dsn: str) -> None:
    async with AsyncPostgresSaver.from_conn_string(pg_dsn) as saver:
        await saver.setup()
        app = build_graph(Counter()).compile(checkpointer=saver)
        snapshot = await app.aget_state({"configurable": {"thread_id": str(uuid.uuid4())}})

    assert snapshot.next == ()
    assert snapshot.values == {}
