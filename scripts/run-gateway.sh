#!/usr/bin/env bash
# Start Graftcode Gateway over the helpdesk backend (macOS / Linux).
#
# Hosts ./backend on `gg`, which inspects HelpdeskService's public static
# methods and serves them as MCP tools at POST /mcp. Nothing in this repo
# defines those tools -- Gateway generates them.
#
# Ports 8080/8081 are used instead of the Gateway defaults (80/81) so this does
# not need root to bind.
#
#   ./scripts/run-gateway.sh              # default ports
#   PORT=9000 HTTP_PORT=9001 ./scripts/run-gateway.sh
set -euo pipefail

PORT="${PORT:-8080}"
HTTP_PORT="${HTTP_PORT:-8081}"

REPO="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$REPO"

if ! command -v gg >/dev/null 2>&1; then
  echo "Graftcode Gateway (gg) is not on PATH." >&2
  echo "Install it with:" >&2
  echo "    curl -fsSL https://grft.dev/get | sh" >&2
  exit 1
fi

# .env is the source of truth, re-read on every run. Do NOT skip this when the
# variable is already exported: a previous run in the same shell would otherwise
# pin a stale value and silently ignore edits to .env.
if [[ ! -f .env ]]; then
  echo "No .env found. Copy it from the template first:" >&2
  echo "    cp .env.example .env" >&2
  exit 1
fi

GC_PROJECT_KEY="$(grep -E '^[[:space:]]*GC_PROJECT_KEY[[:space:]]*=' .env | head -1 | cut -d= -f2- | tr -d '"'"'" | xargs || true)"
export GC_PROJECT_KEY

if [[ -z "${GC_PROJECT_KEY}" || "${GC_PROJECT_KEY}" == "your_graftcode_project_key_here" ]]; then
  echo "GC_PROJECT_KEY is missing from .env, or is still the placeholder." >&2
  echo "Get a key from https://portal.graftcode.com and put it in .env (not .env.example)." >&2
  exit 1
fi

if [[ ! "${GC_PROJECT_KEY}" =~ ^[^:[:space:]]+:[^[:space:]]+$ ]]; then
  echo "GC_PROJECT_KEY is not in username:token form." >&2
  echo "Gateway will reject it with: Invalid projectKey format. Expected username:token." >&2
  echo "  current value starts: ${GC_PROJECT_KEY:0:24}..." >&2
  echo "  check for a stray line break or quotes around the value in .env" >&2
  exit 1
fi

cat <<EOF

  Starting Graftcode Gateway over ./backend
  Vision : http://localhost:${HTTP_PORT}/GV
  MCP    : http://localhost:${HTTP_PORT}/mcp   <- put this in .env as GRAFTCODE_MCP_URL

EOF

# gg reads GC_PROJECT_KEY from the environment; it overrides --projectKey.
exec gg ./backend \
  --runtime python \
  --types HelpdeskService \
  --mcpBaseClass helpdesk_service.HelpdeskService \
  --port "${PORT}" \
  --httpPort "${HTTP_PORT}"
