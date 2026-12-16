"""Provider-agnostic LLM tool-calling.

Two thin adapters (Anthropic, OpenAI) behind one interface, so the agent loop in
`runner.py` does not care which model is driving it. Both adapters are fed the
tool schemas that came back from the Gateway's `tools/list` -- neither of them
contains any knowledge of the helpdesk domain.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from typing import Any, Protocol

from mcp_client import GatewayTools


@dataclass
class ToolCall:
    call_id: str
    alias: str
    arguments: dict[str, Any]


@dataclass
class ToolResult:
    call_id: str
    alias: str
    content: str


@dataclass
class Step:
    """One assistant turn: optional prose plus any tool calls it wants made."""

    text: str = ""
    calls: list[ToolCall] = field(default_factory=list)

    @property
    def wants_tools(self) -> bool:
        return bool(self.calls)


class Brain(Protocol):
    """What the agent loop needs from a model."""

    def set_system(self, prompt: str) -> None: ...
    def add_user(self, text: str) -> None: ...
    async def step(self, tools: GatewayTools) -> Step: ...
    def add_tool_results(self, results: list[ToolResult]) -> None: ...
    def transcript_length(self) -> int: ...


def _parse_arguments(raw: Any) -> dict[str, Any]:
    if isinstance(raw, dict):
        return raw
    if isinstance(raw, str) and raw.strip():
        try:
            parsed = json.loads(raw)
            return parsed if isinstance(parsed, dict) else {"value": parsed}
        except json.JSONDecodeError:
            return {}
    return {}


class AnthropicBrain:
    def __init__(self, api_key: str, model: str, max_tokens: int = 4096) -> None:
        from anthropic import AsyncAnthropic

        self._client = AsyncAnthropic(api_key=api_key)
        self._model = model
        self._max_tokens = max_tokens
        self._system = ""
        self._messages: list[dict[str, Any]] = []

    def set_system(self, prompt: str) -> None:
        self._system = prompt

    def add_user(self, text: str) -> None:
        self._messages.append({"role": "user", "content": text})

    def transcript_length(self) -> int:
        return len(self._messages)

    @staticmethod
    def _tool_specs(tools: GatewayTools) -> list[dict[str, Any]]:
        return [
            {
                "name": tool.alias,
                "description": tool.description,
                "input_schema": tool.input_schema,
            }
            for tool in tools.tools
        ]

    async def step(self, tools: GatewayTools) -> Step:
        response = await self._client.messages.create(
            model=self._model,
            max_tokens=self._max_tokens,
            system=self._system,
            messages=self._messages,
            tools=self._tool_specs(tools),
        )

        text_parts: list[str] = []
        calls: list[ToolCall] = []
        assistant_content: list[dict[str, Any]] = []

        for block in response.content:
            if block.type == "text":
                text_parts.append(block.text)
                assistant_content.append({"type": "text", "text": block.text})
            elif block.type == "tool_use":
                calls.append(
                    ToolCall(call_id=block.id, alias=block.name, arguments=_parse_arguments(block.input))
                )
                assistant_content.append(
                    {"type": "tool_use", "id": block.id, "name": block.name, "input": block.input}
                )

        if assistant_content:
            self._messages.append({"role": "assistant", "content": assistant_content})

        return Step(text="\n".join(p for p in text_parts if p.strip()).strip(), calls=calls)

    def add_tool_results(self, results: list[ToolResult]) -> None:
        self._messages.append(
            {
                "role": "user",
                "content": [
                    {"type": "tool_result", "tool_use_id": r.call_id, "content": r.content}
                    for r in results
                ],
            }
        )


class OpenAIBrain:
    """OpenAI, or any OpenAI-compatible endpoint (Groq, Gemini, vLLM, ...).

    Only the base URL changes; the tool-calling wire format is identical.
    """

    def __init__(self, api_key: str, model: str, base_url: str = "") -> None:
        from openai import AsyncOpenAI

        self._client = AsyncOpenAI(api_key=api_key, base_url=base_url or None)
        self._model = model
        self._messages: list[dict[str, Any]] = []

    def set_system(self, prompt: str) -> None:
        self._messages = [m for m in self._messages if m.get("role") != "system"]
        self._messages.insert(0, {"role": "system", "content": prompt})

    def add_user(self, text: str) -> None:
        self._messages.append({"role": "user", "content": text})

    def transcript_length(self) -> int:
        return len(self._messages)

    @staticmethod
    def _tool_specs(tools: GatewayTools) -> list[dict[str, Any]]:
        return [
            {
                "type": "function",
                "function": {
                    "name": tool.alias,
                    "description": tool.description,
                    "parameters": tool.input_schema,
                },
            }
            for tool in tools.tools
        ]

    async def step(self, tools: GatewayTools) -> Step:
        response = await self._client.chat.completions.create(
            model=self._model,
            messages=self._messages,
            tools=self._tool_specs(tools),
            tool_choice="auto",
        )
        message = response.choices[0].message

        calls = [
            ToolCall(
                call_id=tc.id,
                alias=tc.function.name,
                arguments=_parse_arguments(tc.function.arguments),
            )
            for tc in (message.tool_calls or [])
        ]

        self._messages.append(
            {
                "role": "assistant",
                "content": message.content or "",
                **(
                    {
                        "tool_calls": [
                            {
                                "id": tc.id,
                                "type": "function",
                                "function": {
                                    "name": tc.function.name,
                                    "arguments": tc.function.arguments,
                                },
                            }
                            for tc in message.tool_calls
                        ]
                    }
                    if message.tool_calls
                    else {}
                ),
            }
        )
        return Step(text=(message.content or "").strip(), calls=calls)

    def add_tool_results(self, results: list[ToolResult]) -> None:
        for r in results:
            self._messages.append(
                {"role": "tool", "tool_call_id": r.call_id, "content": r.content}
            )


def build_brain(provider: str, api_key: str, model: str, base_url: str = "") -> Brain:
    if not api_key:
        raise SystemExit(
            "LLM_API_KEY is not set. Put your Anthropic or OpenAI key in .env "
            "(see .env.example) and set LLM_PROVIDER to match."
        )
    if provider == "anthropic":
        return AnthropicBrain(api_key=api_key, model=model)
    if provider == "openai":
        return OpenAIBrain(api_key=api_key, model=model, base_url=base_url)
    raise SystemExit(f"Unsupported LLM_PROVIDER {provider!r}.")
