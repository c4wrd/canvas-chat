"""Regression tests for the Canvas Agent's scoped branch action."""

import asyncio
import json

import pytest
from langchain_core.messages import AIMessage
from pydantic import ValidationError

from canvas_chat.agents import runtime
from canvas_chat.agents.canvas_actions import build_branch_tool
from canvas_chat.agents.models import AgentRunRequest, CanvasContext


def make_request(prompt):
    return AgentRunRequest(
        agent={
            "name": "Canvas Agent",
            "slug": "canvas-agent",
            "system_prompt": "",
            "model": "test-model",
        },
        input=prompt,
        canvas_context={
            "nodes": [
                {
                    "id": "feedback",
                    "title": "Feedback",
                    "content": "Users need export.",
                },
                {
                    "id": "roadmap",
                    "title": "Roadmap",
                    "content": "Build three features.",
                },
            ],
            "branch_parent_id": "roadmap",
        },
    )


def test_branch_parent_must_be_selected():
    request = make_request("Break this into branches")
    context = request.canvas_context.model_dump()
    with pytest.raises(ValidationError, match="parent in the selection"):
        CanvasContext.model_validate({**context, "branch_parent_id": "another-node"})
    with pytest.raises(ValidationError, match="distinct canvas nodes"):
        CanvasContext.model_validate({**context, "nodes": context["nodes"] * 2})


def test_branch_tool_stages_one_validated_batch():
    async def run():
        staged = []
        tool = build_branch_tool(staged)
        with pytest.raises(ValidationError):
            await tool.ainvoke({"branches": [{"title": "Export", "body": " "}]})
        assert staged == []
        await tool.ainvoke({"branches": [{"title": "Export", "body": "Add export."}]})
        await tool.ainvoke({"branches": [{"title": "Import", "body": "Add import."}]})
        assert [branch.title for branch in staged[0].branches] == ["Export"]
        assert len(staged) == 1

    asyncio.run(run())


@pytest.mark.parametrize(
    ("prompt", "intent", "terminal", "expected_events"),
    [
        ("What should we prioritize?", "READ", "done", ["done"]),
        ("What branches would you suggest?", "READ", "done", ["done"]),
        ("Create three branches", "CREATE", "done", ["canvas_branches", "done"]),
        ("Create three branches", "CREATE", "error", ["error"]),
    ],
)
def test_canvas_runtime_scopes_and_publishes_the_action(
    monkeypatch, prompt, intent, terminal, expected_events
):
    class Classifier:
        async def ainvoke(self, messages):
            assert messages[-1] == {"role": "user", "content": prompt}
            assert "Users need export" not in str(messages)
            return AIMessage(content=intent)

    def build_agent(_request, *, chat_model, staged_branches):
        assert isinstance(chat_model, Classifier)
        if intent == "CREATE":
            return build_branch_tool(staged_branches)
        assert staged_branches is None
        return None

    async def stream(tool, graph_input, _state):
        if tool:
            await tool.ainvoke(
                {
                    "branches": [
                        {"title": title, "body": f"Work on {title.lower()}."}
                        for title in ("Export", "Import", "Search")
                    ]
                }
            )
        messages = graph_input["messages"]
        context = json.loads(messages[0]["content"].split("\n", 1)[1])
        assert context["branch_parent_id"] == "roadmap"
        assert [node["id"] for node in context["nodes"]] == ["feedback", "roadmap"]
        assert messages[-1]["content"] == prompt
        yield {"event": terminal, "data": ""}

    monkeypatch.setattr(runtime, "_agent_tasks", {})
    monkeypatch.setattr(runtime, "build_agent", build_agent)
    monkeypatch.setattr(runtime, "build_chat_model", lambda _request: Classifier())
    monkeypatch.setattr(runtime, "astream_events_to_sse", stream)

    async def run():
        task_id = runtime.start_run(make_request(prompt))
        return [event async for event in runtime.stream_events(task_id)]

    events = asyncio.run(run())
    assert [event["event"] for event in events] == expected_events
    if "canvas_branches" in expected_events:
        batches = json.loads(events[0]["data"])["branches"]
        assert [branch["title"] for branch in batches] == ["Export", "Import", "Search"]
