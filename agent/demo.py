"""End-to-end demo: scripted multi-step prompts against the live Gateway.

    python agent/demo.py                 # run every scenario
    python agent/demo.py 2 5             # run scenarios 2 and 5 only
    python agent/demo.py --list          # show the scenarios without running

Each scenario is written so that answering it *requires* chaining several
Gateway-hosted methods, which is what makes this a test of tool discovery and
execution rather than of the model's prose.

The script asserts that the backend methods it expected were actually invoked,
so a run that silently stops calling tools fails loudly.
"""

from __future__ import annotations

import asyncio
import sys
from dataclasses import dataclass
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from config import load_settings  # noqa: E402
from llm import build_brain  # noqa: E402
from mcp_client import connect, root_cause  # noqa: E402
from runner import HelpdeskAgent  # noqa: E402


@dataclass
class Scenario:
    title: str
    prompt: str
    expect_any_of: tuple[str, ...]
    min_tool_calls: int = 1


SCENARIOS: list[Scenario] = [
    Scenario(
        title="Queue triage from a cold start",
        prompt=(
            "Give me the state of the queue this morning, and tell me which single "
            "ticket you'd put someone on first and why."
        ),
        expect_any_of=("queue_summary", "search_tickets", "get_sla_breaches"),
    ),
    Scenario(
        title="Raise, prioritise and staff a new ticket",
        prompt=(
            "Raj Malhotra in finance just called — he cannot reach the VPN from home "
            "at all this morning, the client drops straight after authentication. "
            "Raise it as high priority and get it to whoever on the network team has "
            "the lightest load."
        ),
        expect_any_of=("create_ticket",),
        min_tool_calls=3,
    ),
    Scenario(
        title="Investigate, escalate and reassign",
        prompt=(
            "HD-1003 has been sitting there far too long and Ananya needs the laptop "
            "before Thursday's audit. Look at what's happened on it so far, escalate "
            "it with that reason, and put it with an available endpoint engineer. "
            "Leave a note on the ticket saying the audit is the driver."
        ),
        expect_any_of=("escalate_ticket",),
        min_tool_calls=3,
    ),
    Scenario(
        title="Act across every breached ticket",
        prompt=(
            "Which tickets have breached their SLA? Escalate each one to urgent, "
            "citing how far overdue it is, and tell me which of them still have "
            "nobody assigned."
        ),
        expect_any_of=("get_sla_breaches",),
        min_tool_calls=2,
    ),
    Scenario(
        title="Resolve with a real resolution",
        prompt=(
            "Priya finished HD-1001 — the Mumbai gateway IKE profile was rebuilt and "
            "Raj confirmed the tunnel has been stable for 24 hours. Close it out and "
            "tell me whether it made its SLA."
        ),
        expect_any_of=("resolve_ticket",),
    ),
    Scenario(
        # Daniel Okoro is on leave in the seed data, so the Gateway returns
        # ok:false here. The agent is expected to read that error and recover
        # rather than reporting a dead end.
        title="Recover from a rejected call",
        prompt="Assign HD-1007 to Daniel Okoro please.",
        expect_any_of=("assign_ticket",),
    ),
    Scenario(
        title="Follow-up that depends on earlier state",
        prompt=(
            "Now show me everything that is still unassigned and open, and give me a "
            "one-line read on whether the queue is in better shape than when we started."
        ),
        expect_any_of=("search_tickets", "queue_summary"),
    ),
]


def show_list() -> None:
    print("\n  Demo scenarios\n")
    for i, s in enumerate(SCENARIOS, 1):
        print(f"  {i}. \033[1m{s.title}\033[0m")
        print(f"     \033[90m{' '.join(s.prompt.split())}\033[0m\n")


async def run(selected: list[int]) -> int:
    settings = load_settings()
    chosen = [SCENARIOS[i - 1] for i in selected] if selected else SCENARIOS

    print("\n\033[1m  Graftcode PS11 — end-to-end agent demo\033[0m")
    print(f"  Gateway : {settings.mcp_url}")
    print(f"  Model   : {settings.provider}/{settings.model}\n")

    passed = 0
    failures: list[str] = []

    async with connect(settings.mcp_url) as gateway:
        tools = await gateway.discover()
        names = sorted(t.mcp_name for t in tools.tools)
        print(f"  Discovered {len(names)} tool(s) via tools/list:")
        print(f"    \033[36m{', '.join(names)}\033[0m\n")
        if not names:
            print("  No tools discovered — is gg hosting ./backend?", file=sys.stderr)
            return 1

        brain = build_brain(settings.provider, settings.api_key, settings.model, settings.base_url)
        agent = HelpdeskAgent(
            gateway, brain, tools, max_steps=settings.max_steps, verbose=True
        )

        for n, scenario in enumerate(chosen, 1):
            print("\033[1m" + "─" * 78 + "\033[0m")
            print(f"\033[1m  {n}/{len(chosen)}  {scenario.title}\033[0m")
            print(f"  \033[90m{' '.join(scenario.prompt.split())}\033[0m\n")

            log = await agent.ask(scenario.prompt)
            called = [name for name, _ in log.tool_calls]

            print(f"\n  \033[1manswer ›\033[0m {log.answer}\n")

            problems = []
            if len(called) < scenario.min_tool_calls:
                problems.append(
                    f"expected at least {scenario.min_tool_calls} tool call(s), saw {len(called)}"
                )
            if not any(any(e in c for c in called) for e in scenario.expect_any_of):
                problems.append(
                    f"expected one of {list(scenario.expect_any_of)} to be called, saw {called or 'none'}"
                )

            if problems:
                failures.append(f"{scenario.title}: " + "; ".join(problems))
                print(f"  \033[31mFAIL\033[0m  {'; '.join(problems)}\n")
            else:
                passed += 1
                print(
                    f"  \033[32mPASS\033[0m  {len(called)} backend call(s) over "
                    f"{log.steps} reasoning step(s)\n"
                )

    print("\033[1m" + "─" * 78 + "\033[0m")
    print(f"  {passed}/{len(chosen)} scenario(s) passed")
    for failure in failures:
        print(f"    \033[31m·\033[0m {failure}")
    print()
    return 0 if not failures else 1


def main() -> int:
    args = sys.argv[1:]
    if "--list" in args or "-l" in args:
        show_list()
        return 0
    try:
        selected = [int(a) for a in args]
    except ValueError:
        print(f"Usage: python agent/demo.py [--list] [scenario numbers 1-{len(SCENARIOS)}]")
        return 2
    if any(i < 1 or i > len(SCENARIOS) for i in selected):
        print(f"Scenario numbers must be between 1 and {len(SCENARIOS)}.")
        return 2

    settings = load_settings()
    try:
        return asyncio.run(run(selected))
    except KeyboardInterrupt:
        return 130
    except BaseException as exc:  # noqa: BLE001
        inner = root_cause(exc)
        if isinstance(inner, SystemExit):
            raise
        print(f"\n  \033[31mDemo failed:\033[0m {type(inner).__name__}: {inner}", file=sys.stderr)
        print(f"  Is gg running and serving {settings.mcp_url} ?", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
