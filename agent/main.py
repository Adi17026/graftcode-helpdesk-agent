"""Interactive CLI agent.

    python agent/main.py

Connects to the Graftcode Gateway's /mcp endpoint, discovers whatever backend
methods it exposes, and then takes natural-language requests at a prompt.
"""

from __future__ import annotations

import asyncio
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from config import load_settings  # noqa: E402

from llm import build_brain  # noqa: E402
from mcp_client import GatewayTools, connect, root_cause  # noqa: E402
from runner import HelpdeskAgent  # noqa: E402

BANNER = """\033[1m
  IT Helpdesk Agent  ·  Build with GraftCode — Track 1 / PS11
\033[0m"""

HELP = """
  Type a request in plain English. Examples:

    what's the state of the queue right now?
    HD-1002 is blocking a deal — escalate it and get it to someone on identity
    Raj in finance can't reach the VPN. Raise it, mark it high, assign it.
    which tickets have breached SLA? escalate every one of them.

  Commands:  /tools   list the methods discovered from the Gateway
             /help    this message
             /quit    exit
"""


def print_tools(tools: GatewayTools) -> None:
    print(f"\n  \033[1m{len(tools.tools)} tool(s) discovered from the Gateway\033[0m")
    for tool in tools.tools:
        params = ", ".join((tool.input_schema.get("properties") or {}).keys()) or "no parameters"
        label = tool.mcp_name + (f"  \033[90m(exposed to model as {tool.alias})\033[0m" if tool.was_renamed else "")
        print(f"   \033[36m•\033[0m {label}")
        print(f"       \033[90m{params}\033[0m")
        first_line = (tool.description or "").strip().splitlines()[0] if tool.description else ""
        if first_line:
            print(f"       {first_line}")
    print()


async def session(settings) -> int:
    async with connect(settings.mcp_url) as gateway:
        print(
            f"  Connected   : {gateway.server_name}"
            + (f" {gateway.server_version}" if gateway.server_version else "")
            + (f"  ·  MCP {gateway.protocol_version}" if gateway.protocol_version else "")
        )
        tools = await gateway.discover()
        if not tools.tools:
            print(
                "\n  The Gateway returned no tools. Check that gg was started with the "
                "backend module and that the methods are public and annotated:\n"
                "    gg ./backend --runtime python --types HelpdeskService\n",
                file=sys.stderr,
            )
            return 1
        print_tools(tools)

        brain = build_brain(settings.provider, settings.api_key, settings.model, settings.base_url)
        agent = HelpdeskAgent(
            gateway, brain, tools, max_steps=settings.max_steps, verbose=settings.verbose
        )
        print(HELP)

        while True:
            try:
                # Read on a worker thread so the MCP session keeps breathing
                # while we wait on the user.
                line = (await asyncio.to_thread(input, "\033[1myou ›\033[0m ")).strip()
            except (EOFError, KeyboardInterrupt):
                print("\n  bye")
                return 0

            if not line:
                continue
            if line in ("/quit", "/exit", "/q"):
                print("  bye")
                return 0
            if line == "/help":
                print(HELP)
                continue
            if line == "/tools":
                print_tools(tools)
                continue

            log = await agent.ask(line)
            print(f"\n\033[1magent ›\033[0m {log.answer}\n")


def main() -> int:
    settings = load_settings()
    print(BANNER)
    print(f"  Gateway MCP : {settings.mcp_url}")
    print(f"  Model       : {settings.provider}/{settings.model}  (key {settings.redacted_key})")
    try:
        return asyncio.run(session(settings))
    except KeyboardInterrupt:
        print("\n  bye")
        return 0
    except BaseException as exc:  # noqa: BLE001 - report, do not traceback at the user
        inner = root_cause(exc)
        if isinstance(inner, SystemExit):
            raise
        print(f"\n  \033[31mConnection failed:\033[0m {type(inner).__name__}: {inner}", file=sys.stderr)
        print(
            "\n  Checks:\n"
            f"    \u00b7 is gg running and serving {settings.mcp_url} ?\n"
            "    \u00b7 does GRAFTCODE_MCP_URL end in /mcp ?\n"
            "    \u00b7 open Graftcode Vision (default http://localhost:81/GV) and re-copy the MCP URL\n",
            file=sys.stderr,
        )
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
