"""Configuration loaded from the environment (and a .env file if present)."""

from __future__ import annotations

import os
import sys
from dataclasses import dataclass
from pathlib import Path

from dotenv import load_dotenv

REPO_ROOT = Path(__file__).resolve().parent.parent

# Load .env from the repo root regardless of where the agent is started from.
# override=True on purpose: .env is the source of truth. Without it, a variable
# left over in the shell silently wins and edits to .env appear to do nothing.
load_dotenv(REPO_ROOT / ".env", override=True)


DEFAULT_MODELS = {
    "anthropic": "claude-sonnet-4-5",
    "openai": "gpt-4.1",
}

# Any OpenAI-compatible endpoint works with LLM_PROVIDER=openai -- set
# LLM_BASE_URL and LLM_MODEL to match. Handy when you have no OpenAI credit.
KNOWN_BASE_URLS = {
    "groq": ("https://api.groq.com/openai/v1", "openai/gpt-oss-120b"),
    "gemini": ("https://generativelanguage.googleapis.com/v1beta/openai/", "gemini-2.5-flash"),
}


@dataclass(frozen=True)
class Settings:
    mcp_url: str
    provider: str
    model: str
    api_key: str
    base_url: str
    project_key: str
    max_steps: int
    verbose: bool

    @property
    def redacted_key(self) -> str:
        if not self.api_key:
            return "(missing)"
        return f"{self.api_key[:6]}...{self.api_key[-4:]}" if len(self.api_key) > 12 else "(set)"


def load_settings() -> Settings:
    provider = (os.environ.get("LLM_PROVIDER") or "anthropic").strip().lower()
    if provider not in DEFAULT_MODELS:
        raise SystemExit(
            f"LLM_PROVIDER must be one of {sorted(DEFAULT_MODELS)}, got {provider!r}. "
            f"Set it in .env"
        )

    mcp_url = (os.environ.get("GRAFTCODE_MCP_URL") or "").strip()
    if not mcp_url:
        raise SystemExit(
            "GRAFTCODE_MCP_URL is not set.\n"
            "  1. Start the gateway:  gg ./backend --runtime python --types HelpdeskService\n"
            "  2. Open Graftcode Vision at the address gg prints (default http://localhost:81/GV)\n"
            "  3. Copy the MCP server URL it shows into .env, e.g.\n"
            "       GRAFTCODE_MCP_URL=http://localhost:81/mcp"
        )
    if not mcp_url.rstrip("/").endswith("/mcp"):
        print(
            f"[warn] GRAFTCODE_MCP_URL does not end in /mcp ({mcp_url}). "
            f"Graftcode Gateway serves MCP at POST /mcp.",
            file=sys.stderr,
        )

    api_key = (os.environ.get("LLM_API_KEY") or "").strip()
    base_url = (os.environ.get("LLM_BASE_URL") or "").strip()
    model = (os.environ.get("LLM_MODEL") or "").strip()

    # Shorthand: LLM_BASE_URL=groq expands to the real URL and a tool-calling
    # model, so the common case is one word instead of a URL.
    if base_url.lower() in KNOWN_BASE_URLS:
        base_url, default_model = KNOWN_BASE_URLS[base_url.lower()]
        model = model or default_model
    model = model or DEFAULT_MODELS[provider]

    if base_url and provider != "openai":
        raise SystemExit(
            "LLM_BASE_URL only applies to LLM_PROVIDER=openai (it points the "
            "OpenAI client at an OpenAI-compatible endpoint). Set LLM_PROVIDER=openai."
        )

    return Settings(
        mcp_url=mcp_url,
        provider=provider,
        model=model,
        api_key=api_key,
        base_url=base_url,
        project_key=(os.environ.get("GC_PROJECT_KEY") or "").strip(),
        max_steps=int(os.environ.get("AGENT_MAX_STEPS") or 12),
        verbose=(os.environ.get("AGENT_VERBOSE") or "1").strip() not in ("0", "false", "no"),
    )
