"""The agent loop: reason, call Gateway-hosted methods, repeat, then answer.

The loop itself knows nothing about helpdesks. It knows how to:
  1. hand the model whatever tools the Gateway advertised,
  2. execute every tool call the model asks for, against the Gateway,
  3. feed the results back and let the model decide what to do next,
  4. stop when the model stops asking for tools.

Chaining several backend methods in one request falls out of step 3 -- the
model sees the result of `get_ticket` before it decides who to assign the
ticket to.
"""

from __future__ import annotations

import asyncio
import json
import textwrap
from dataclasses import dataclass, field

from llm import Brain, Step, ToolResult
from mcp_client import GatewayTools, GraftcodeMCP

SYSTEM_PROMPT = textwrap.dedent(
    """
    You are the operations agent for an IT helpdesk. You act on the live ticket
    system through the tools you have been given. Those tools are backend
    methods discovered at runtime -- read their descriptions and use them.

    How to work:
      - Read before you write. Fetch a ticket's current state before changing it,
        and check who is actually free before assigning work to them.
      - Chain tools without asking permission for each step. If a request means
        "look it up, escalate it, and give it to someone", do all three.
      - Every tool returns JSON. When it comes back with "ok": false, read the
        error, fix the arguments or pick a different approach, and try again.
        Do not report a failure you have not tried to recover from.
      - Never invent ticket ids, engineer names, statuses or history. If you need
        a value you do not have, look it up with a tool first.
      - When a request is ambiguous in a way that changes what you would do
        (which of two tickets, which engineer), ask one short question instead of
        guessing.

    How to reply:
      - State what you did and what is now true, in plain prose. Name the ticket
        ids and people involved so the user can verify it.
      - Be brief. No preamble, no restating the request, no bullet lists unless
        you are genuinely listing several tickets.
    """
).strip()


@dataclass
class TurnLog:
    """What happened during one user request -- used by the demo script."""

    tool_calls: list[tuple[str, dict]] = field(default_factory=list)
    steps: int = 0
    answer: str = ""


class HelpdeskAgent:
    def __init__(
        self,
        gateway: GraftcodeMCP,
        brain: Brain,
        tools: GatewayTools,
        max_steps: int = 12,
        verbose: bool = True,
    ) -> None:
        self.gateway = gateway
        self.brain = brain
        self.tools = tools
        self.max_steps = max_steps
        self.verbose = verbose
        self.brain.set_system(SYSTEM_PROMPT)

    # ------------------------------------------------------------ plumbing

    def _say(self, message: str) -> None:
        if self.verbose:
            print(message, flush=True)

    @staticmethod
    def _preview(payload: str, limit: int = 220) -> str:
        flat = " ".join(payload.split())
        return flat if len(flat) <= limit else flat[: limit - 1] + "…"

    async def _execute(self, step: Step, log: TurnLog) -> list[ToolResult]:
        async def run_one(call) -> ToolResult:
            tool = self.tools.resolve(call.alias)
            if tool is None:
                known = ", ".join(sorted(t.alias for t in self.tools.tools))
                return ToolResult(
                    call_id=call.call_id,
                    alias=call.alias,
                    content=json.dumps(
                        {"ok": False, "error": f"No such tool {call.alias!r}. Available: {known}"}
                    ),
                )

            shown = ", ".join(f"{k}={v!r}" for k, v in call.arguments.items())
            self._say(f"  \033[36m→ {tool.mcp_name}\033[0m({shown})")
            log.tool_calls.append((tool.mcp_name, call.arguments))

            try:
                payload = await self.gateway.call(tool.mcp_name, call.arguments)
            except Exception as exc:  # surfaced to the model, not fatal
                payload = json.dumps(
                    {"ok": False, "error": f"Gateway call failed: {type(exc).__name__}: {exc}"}
                )
            self._say(f"    \033[90m{self._preview(payload)}\033[0m")
            return ToolResult(call_id=call.call_id, alias=call.alias, content=payload)

        # Gateway handles concurrent calls, and the model often asks for several
        # independent reads at once.
        return list(await asyncio.gather(*(run_one(c) for c in step.calls)))

    # ----------------------------------------------------------------- api

    async def ask(self, user_message: str) -> TurnLog:
        """Run one user request to completion and return what happened."""
        log = TurnLog()
        self.brain.add_user(user_message)

        for _ in range(self.max_steps):
            log.steps += 1
            step = await self.brain.step(self.tools)

            if step.text and step.wants_tools:
                self._say(f"  \033[90m{self._preview(step.text, 160)}\033[0m")

            if not step.wants_tools:
                log.answer = step.text or "(the model returned no text)"
                return log

            results = await self._execute(step, log)
            self.brain.add_tool_results(results)

        log.answer = (
            f"Stopped after {self.max_steps} reasoning steps without settling on an answer. "
            f"Raise AGENT_MAX_STEPS in .env if this request genuinely needs more."
        )
        return log
