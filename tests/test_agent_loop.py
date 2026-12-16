"""Agent-loop tests: MCP discovery, tool execution and multi-step chaining.

These run the real MCP client (official SDK, Streamable HTTP) against the
Gateway test double in `fake_gateway.py`, driven by a scripted brain instead of
a live LLM. That isolates the plumbing -- discovery, alias mapping, argument
passing, result feeding, chaining and error recovery -- from model behaviour, so
these pass offline with no API key.

`agent/demo.py` is the companion test with a real model against real `gg`.
"""

from __future__ import annotations

import json
import socket
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent))

from llm import Step, ToolCall, ToolResult  # noqa: E402
from mcp_client import GatewayTools, _sanitise, connect  # noqa: E402
from runner import HelpdeskAgent  # noqa: E402


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


@pytest.fixture(scope="module")
def gateway_url(tmp_path_factory):
    """Start the Gateway test double on a free port for this module."""
    import os

    os.environ["HELPDESK_DB_PATH"] = str(tmp_path_factory.mktemp("db") / "loop.db")
    for name in ("store", "helpdesk_service", "fake_gateway"):
        sys.modules.pop(name, None)

    import fake_gateway

    port = free_port()
    httpd = fake_gateway.serve(port)
    yield f"http://127.0.0.1:{port}/mcp"
    httpd.shutdown()


class ScriptedBrain:
    """A Brain that replays a fixed plan, so the loop is what is under test."""

    def __init__(self, plan: list[Step]) -> None:
        self.plan = list(plan)
        self.system = ""
        self.user_messages: list[str] = []
        self.results: list[list[ToolResult]] = []

    def set_system(self, prompt: str) -> None:
        self.system = prompt

    def add_user(self, text: str) -> None:
        self.user_messages.append(text)

    def transcript_length(self) -> int:
        return len(self.user_messages)

    async def step(self, tools: GatewayTools) -> Step:
        self.seen_tools = tools
        return self.plan.pop(0) if self.plan else Step(text="done")

    def add_tool_results(self, results: list[ToolResult]) -> None:
        self.results.append(results)

    def last_payload(self, index: int = -1) -> dict:
        return json.loads(self.results[index][0].content)


# ------------------------------------------------------------- name mapping


@pytest.mark.parametrize(
    "raw,expected",
    [
        ("create_ticket", "create_ticket"),
        ("HelpdeskService.create_ticket", "HelpdeskService_create_ticket"),
        ("My\\Php\\Class::method", "My_Php_Class__method"),
        ("MyModule::HelpdeskService.get_ticket", "MyModule__HelpdeskService_get_ticket"),
    ],
)
def test_tool_names_are_sanitised_for_llm_providers(raw, expected):
    """Providers reject '.' and ':' in tool names; Gateway may emit both."""
    import re

    alias = _sanitise(raw)
    assert alias == expected
    assert re.fullmatch(r"[a-zA-Z0-9_-]{1,64}", alias)


def test_dotted_gateway_names_round_trip_through_the_agent():
    tools = GatewayTools()
    from mcp_client import DiscoveredTool

    tools.tools = [
        DiscoveredTool(
            mcp_name="HelpdeskService.get_ticket",
            alias=_sanitise("HelpdeskService.get_ticket"),
            description="d",
            input_schema={"type": "object", "properties": {}},
        )
    ]
    tools.reindex()
    resolved = tools.resolve("HelpdeskService_get_ticket")
    assert resolved is not None
    assert resolved.mcp_name == "HelpdeskService.get_ticket"
    assert resolved.was_renamed is True


# ---------------------------------------------------------------- discovery


@pytest.mark.anyio
async def test_discovery_finds_every_backend_method(gateway_url):
    async with connect(gateway_url) as gw:
        tools = await gw.discover()

    names = {t.mcp_name for t in tools.tools}
    for expected in (
        "search_tickets",
        "get_ticket",
        "create_ticket",
        "assign_ticket",
        "update_ticket",
        "escalate_ticket",
        "resolve_ticket",
        "check_agent_availability",
        "get_sla_breaches",
    ):
        assert expected in names, f"{expected} was not discovered over MCP"

    # Every tool must arrive with a usable schema and a description the model
    # can reason over -- that is what Gateway generates from the annotations.
    for tool in tools.tools:
        assert tool.input_schema["type"] == "object"
        assert isinstance(tool.input_schema["properties"], dict)
        assert len(tool.description) > 20


@pytest.mark.anyio
async def test_nothing_in_the_agent_hardcodes_the_toolset():
    """The agent package must not name backend methods anywhere."""
    agent_dir = Path(__file__).resolve().parent.parent / "agent"
    offenders = []
    for path in agent_dir.glob("*.py"):
        if path.name == "demo.py":
            continue  # the demo asserts on names on purpose
        text = path.read_text()
        for method in ("create_ticket", "assign_ticket", "escalate_ticket", "resolve_ticket"):
            if method in text:
                offenders.append(f"{path.name} mentions {method}")
    assert not offenders, "tool names leaked into the agent: " + "; ".join(offenders)


# --------------------------------------------------------------- execution


@pytest.mark.anyio
async def test_single_tool_call_reaches_the_backend(gateway_url):
    async with connect(gateway_url) as gw:
        tools = await gw.discover()
        brain = ScriptedBrain(
            [
                Step(calls=[ToolCall("c1", "queue_summary", {})]),
                Step(text="There are open tickets in the queue."),
            ]
        )
        agent = HelpdeskAgent(gw, brain, tools, verbose=False)
        log = await agent.ask("how is the queue?")

    assert log.tool_calls == [("queue_summary", {})]
    assert log.answer == "There are open tickets in the queue."
    assert brain.last_payload()["ok"] is True
    assert brain.last_payload()["open_tickets"] >= 1


@pytest.mark.anyio
async def test_multi_step_chain_passes_state_between_calls(gateway_url):
    """create -> read the generated id -> assign, the way a real turn works."""
    async with connect(gateway_url) as gw:
        tools = await gw.discover()

        class ChainingBrain(ScriptedBrain):
            async def step(self, tools):
                if not self.results:
                    return Step(
                        calls=[
                            ToolCall(
                                "c1",
                                "create_ticket",
                                {
                                    "requester": "Raj Malhotra",
                                    "subject": "VPN drops after auth",
                                    "category": "network",
                                    "priority": "high",
                                },
                            )
                        ]
                    )
                if len(self.results) == 1:
                    # Use the id the backend generated, not a guessed one.
                    new_id = self.last_payload()["ticket"]["id"]
                    return Step(calls=[ToolCall("c2", "assign_ticket", {"ticket_id": new_id})])
                who = self.last_payload()["assigned_to"]
                return Step(text=f"Raised and assigned to {who}.")

        brain = ChainingBrain([])
        agent = HelpdeskAgent(gw, brain, tools, verbose=False)
        log = await agent.ask("Raj can't reach the VPN, raise it high and staff it")

    assert [name for name, _ in log.tool_calls] == ["create_ticket", "assign_ticket"]
    assert log.steps == 3
    assert "assigned to" in log.answer
    assert brain.last_payload()["ticket"]["status"] == "in_progress"


@pytest.mark.anyio
async def test_parallel_reads_in_one_step(gateway_url):
    async with connect(gateway_url) as gw:
        tools = await gw.discover()
        brain = ScriptedBrain(
            [
                Step(
                    calls=[
                        ToolCall("a", "queue_summary", {}),
                        ToolCall("b", "get_sla_breaches", {}),
                        ToolCall("c", "check_agent_availability", {"team": "network"}),
                    ]
                ),
                Step(text="ok"),
            ]
        )
        agent = HelpdeskAgent(gw, brain, tools, verbose=False)
        log = await agent.ask("full picture please")

    assert len(log.tool_calls) == 3
    returned = brain.results[0]
    assert [r.call_id for r in returned] == ["a", "b", "c"]  # order preserved
    assert all(json.loads(r.content)["ok"] is True for r in returned)


@pytest.mark.anyio
async def test_backend_errors_come_back_as_data_the_model_can_recover_from(gateway_url):
    async with connect(gateway_url) as gw:
        tools = await gw.discover()

        class RecoveringBrain(ScriptedBrain):
            async def step(self, tools):
                if not self.results:
                    return Step(calls=[ToolCall("x", "get_ticket", {"ticket_id": "HD-404"})])
                payload = self.last_payload()
                assert payload["ok"] is False
                return Step(text=f"Recovered: {payload['error']}")

        brain = RecoveringBrain([])
        agent = HelpdeskAgent(gw, brain, tools, verbose=False)
        log = await agent.ask("what's on HD-404?")

    assert "HD-404" in log.answer
    assert log.steps == 2  # the loop did not abort on the error


@pytest.mark.anyio
async def test_unknown_tool_is_reported_without_a_gateway_round_trip(gateway_url):
    async with connect(gateway_url) as gw:
        tools = await gw.discover()
        brain = ScriptedBrain(
            [Step(calls=[ToolCall("z", "delete_everything", {})]), Step(text="handled")]
        )
        agent = HelpdeskAgent(gw, brain, tools, verbose=False)
        await agent.ask("delete everything")

    payload = brain.last_payload()
    assert payload["ok"] is False
    assert "No such tool" in payload["error"]
    assert "queue_summary" in payload["error"]  # the available set is offered back


@pytest.mark.anyio
async def test_loop_stops_at_max_steps(gateway_url):
    async with connect(gateway_url) as gw:
        tools = await gw.discover()

        class LoopingBrain(ScriptedBrain):
            async def step(self, tools):
                return Step(calls=[ToolCall("r", "queue_summary", {})])

        agent = HelpdeskAgent(gw, LoopingBrain([]), tools, max_steps=4, verbose=False)
        log = await agent.ask("spin forever")

    assert log.steps == 4
    assert "Stopped after 4" in log.answer


@pytest.fixture
def anyio_backend():
    return "asyncio"


# -------------------------------------------------- provider tool schemas


@pytest.mark.anyio
async def test_discovered_tools_convert_to_valid_provider_schemas(gateway_url):
    """Whatever Gateway advertises must be acceptable to both providers."""
    import re

    from llm import AnthropicBrain, OpenAIBrain

    async with connect(gateway_url) as gw:
        tools = await gw.discover()

    anthropic_specs = AnthropicBrain._tool_specs(tools)
    assert len(anthropic_specs) == len(tools.tools)
    for spec in anthropic_specs:
        assert set(spec) == {"name", "description", "input_schema"}
        assert re.fullmatch(r"[a-zA-Z0-9_-]{1,64}", spec["name"])
        assert spec["input_schema"]["type"] == "object"
        assert isinstance(spec["input_schema"]["properties"], dict)
        assert spec["description"]

    openai_specs = OpenAIBrain._tool_specs(tools)
    assert len(openai_specs) == len(tools.tools)
    for spec in openai_specs:
        assert spec["type"] == "function"
        fn = spec["function"]
        assert set(fn) == {"name", "description", "parameters"}
        assert re.fullmatch(r"[a-zA-Z0-9_-]{1,64}", fn["name"])
        assert fn["parameters"]["type"] == "object"


def test_zero_parameter_tools_still_get_a_properties_object():
    """A no-argument method must not produce a schema providers reject."""
    from mcp_client import _normalise_schema

    assert _normalise_schema(None) == {"type": "object", "properties": {}}
    assert _normalise_schema({"type": "object"}) == {"type": "object", "properties": {}}
    assert _normalise_schema({"properties": "nonsense"})["properties"] == {}
    kept = _normalise_schema({"type": "object", "properties": {"a": {"type": "string"}}, "required": ["a"]})
    assert kept["required"] == ["a"]


def test_argument_parsing_tolerates_provider_quirks():
    """OpenAI sends arguments as a JSON string; malformed ones must not crash."""
    from llm import _parse_arguments

    assert _parse_arguments({"a": 1}) == {"a": 1}
    assert _parse_arguments('{"ticket_id": "HD-1001"}') == {"ticket_id": "HD-1001"}
    assert _parse_arguments("") == {}
    assert _parse_arguments("not json") == {}
    assert _parse_arguments(None) == {}
    assert _parse_arguments("[1,2]") == {"value": [1, 2]}
