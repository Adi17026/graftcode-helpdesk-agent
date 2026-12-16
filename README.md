# HelpdeskAgent — an AI agent over a backend with no API layer

**Build with GraftCode · Track 1 · Problem Statement `PS11` (AI Agents & MCP)**

An autonomous IT helpdesk agent. You tell it what happened in plain English —
*"Raj in finance can't reach the VPN, raise it high and get it to whoever on the
network team has the lightest load"* — and it works the live ticket system to do it.

The point of PS11 is **what is missing**. The backend is one Python class. There
is no REST controller, no GraphQL schema, no OpenAPI spec, no DTO, no MCP server,
no `@tool` decorator and no hand-written JSON Schema anywhere in this repository.
Graftcode Gateway (`gg`) reads the class's public static methods and serves them
as MCP tools at `POST /mcp`. The agent discovers them at runtime and calls them.

Add a method to the class, restart `gg`, and the agent can use it on its next run
with **zero changes to `/agent`**.

---

## Contents

- [The use case](#the-use-case)
- [Architecture](#architecture)
- [What is not in this repository](#what-is-not-in-this-repository)
- [The backend surface](#the-backend-surface)
- [Setup](#setup)
- [Running it](#running-it)
- [Example prompts and output](#example-prompts-and-output)
- [Testing](#testing)
- [Repository layout](#repository-layout)
- [Troubleshooting](#troubleshooting)

---

## The use case

**IT Helpdesk & Ticketing** for a mid-sized company. It was chosen because
helpdesk work is genuinely agentic: a single request usually means *read the
ticket, check who is free, change the priority, assign it, and leave a note* —
four or five backend operations whose arguments depend on the results of the ones
before. That makes it a real test of tool discovery and chaining rather than a
one-shot lookup.

The service models the full lifecycle — raise, triage, staff, escalate, comment,
resolve or cancel — over 12 operations backed by SQLite, so state changes made by
one agent call are visible to every later call, including in a later session.

It ships seeded with 8 tickets and 7 support engineers who have teams, skills,
shift status and capacity limits, so the agent has something real to reason over
from the first prompt.

---

## Architecture

```
┌──────────────────────────────────────────────────────────────────────────┐
│  /agent — MCP client + LLM                                               │
│                                                                          │
│    main.py      interactive CLI            demo.py   scripted scenarios  │
│    runner.py    reason → call → observe → repeat                         │
│    llm.py       Anthropic / OpenAI tool-calling                          │
│    mcp_client.py  official MCP Python SDK, Streamable HTTP               │
└───────────────────────────────┬──────────────────────────────────────────┘
                                │
                   MCP over HTTP:  POST /mcp
                   initialize · tools/list · tools/call
                                │
                                ▼
┌──────────────────────────────────────────────────────────────────────────┐
│  Graftcode Gateway  (gg)                        ← nothing here is ours    │
│                                                                          │
│    · loads the module in ./backend                                       │
│    · introspects HelpdeskService's public static methods                 │
│    · generates one MCP tool per method, with JSON Schema derived          │
│      from the Python type annotations and descriptions from docstrings    │
│    · serves  /mcp   (MCP endpoint)                                        │
│      and     /GV    (Graftcode Vision — browse and test the tools)        │
└───────────────────────────────┬──────────────────────────────────────────┘
                                │
                   direct in-process method invocation
                   (no HTTP hop, no serialization layer we wrote)
                                │
                                ▼
┌──────────────────────────────────────────────────────────────────────────┐
│  /backend — plain Python, standard library only                          │
│                                                                          │
│    class HelpdeskService:                                                │
│        @staticmethod                                                     │
│        def create_ticket(requester: str, subject: str, ...) -> str: ...   │
│        @staticmethod                                                     │
│        def assign_ticket(ticket_id: str, agent_name: str = "") -> str: ...│
│        … 10 more                                                          │
│                                │                                         │
│                                ▼                                         │
│                      SQLite  backend/data/helpdesk.db                    │
└──────────────────────────────────────────────────────────────────────────┘
```

### The flow for one request

1. The agent opens an MCP session against `GRAFTCODE_MCP_URL` and calls
   `tools/list`. **This is the only place the toolset comes from** — no tool name
   from `/backend` appears anywhere in `/agent` (there is a test that enforces it).
2. The discovered tools are converted to the provider's tool format and handed to
   the model with the user's request.
3. The model asks for one or more tool calls. The agent executes them against the
   Gateway (concurrently, when they are independent) and feeds every result back.
4. Steps 2–3 repeat until the model stops asking for tools. That loop is what
   produces chaining: the model sees what `get_ticket` returned before it decides
   who to assign the ticket to.
5. The agent prints what it did, naming the ticket ids and people involved.

### Why there is no glue code

| Normally you would write | Here it comes from |
| --- | --- |
| HTTP routes / controllers | nothing — Gateway invokes the methods directly |
| Request/response DTOs, serializers | nothing — Python signatures and return values |
| OpenAPI / GraphQL schema | nothing |
| An MCP server implementation | `gg` |
| `tools/list` handler + tool registry | `gg`, from `@staticmethod` reflection |
| A JSON Schema per tool | `gg`, from the type annotations |
| Tool descriptions | the methods' own docstrings |
| A generated client SDK | not needed; the agent is a generic MCP client |

---

## What is not in this repository

Worth stating plainly, because it is the deliverable:

```
$ grep -rnE "^[[:space:]]*(from|import)[[:space:]]+(fastapi|flask|django|starlette|graphene|strawberry|aiohttp)|@app\.|@router\.|@mcp\.tool|FastMCP|APIRouter\(" \
    backend/ agent/ --include="*.py"
(no matches)
```

`backend/` imports only `sqlite3`, `json`, `datetime`, `os`, `pathlib` and
`typing`. `backend/pyproject.toml` declares **zero dependencies** — deliberately,
so `gg` can host the module into its embedded Python runtime with nothing to
install.

The one exception, clearly fenced off: `tests/fake_gateway.py` is a **development
test double** that emulates the Gateway's `/mcp` surface by reflecting over
`HelpdeskService` the same way `gg` does. It exists so the agent can be tested on
a machine where the `gg` binary is not installed. It is not on the application
path — `/agent` and `/backend` never import it — and the real Gateway is always
the source of truth. See [Testing](#testing).

---

## The backend surface

All 12 are `@staticmethod` on `HelpdeskService` in `backend/helpdesk_service.py`.
Gateway turns each into an MCP tool automatically.

| Method | What it does |
| --- | --- |
| `queue_summary()` | Counts by status, priority and category; unassigned and breached totals. |
| `search_tickets(...)` | Filter the queue by status, priority, assignee, requester, category, free text, or unassigned-only. |
| `get_ticket(ticket_id)` | One ticket in full, with SLA state and comment history. |
| `check_agent_availability(team, skill, available_only)` | Engineers with live workload, capacity and shift status. |
| `get_sla_breaches(include_at_risk)` | Open tickets past their SLA target, or within two hours of it. |
| `create_ticket(requester, subject, ...)` | Raise a ticket; returns the generated `HD-xxxx` reference. |
| `assign_ticket(ticket_id, agent_name, note)` | Assign and move to `in_progress`. Leave `agent_name` empty to auto-pick the most-free matching engineer. |
| `update_ticket(ticket_id, status, priority, category, note)` | Change state; only the fields passed are touched. |
| `escalate_ticket(ticket_id, reason, target_priority)` | Raise priority with a recorded reason; refuses to lower it. |
| `add_comment(ticket_id, author, comment)` | Append to the ticket's history. |
| `resolve_ticket(ticket_id, resolution, notify_requester)` | Close out with a resolution; reports whether SLA was met. |
| `cancel_ticket(ticket_id, reason)` | Cancel without a resolution; drops out of SLA reporting. |

Two design choices that exist for the agent's benefit:

- **Failures are returned, not raised.** A bad argument comes back as
  `{"ok": false, "error": "..."}` with the information needed to recover — asking
  for an engineer who is on leave returns who *is* free on that team. The model
  reads the error and retries rather than reporting a dead end.
- **Guardrails live in the backend, not the prompt.** Escalation cannot lower a
  priority, assignment respects capacity and shift status, a resolved ticket
  cannot be silently cancelled. A hallucinating model cannot corrupt the queue.

---

## Setup

Prerequisites: **Python 3.10+**, and an **Anthropic or OpenAI API key**.

### 1. Graftcode Portal account and project key

1. Sign up at **[portal.graftcode.com](https://portal.graftcode.com)**.
2. Create a project and generate its **Project Key** (`GC_PROJECT_KEY`).
   The key gives the Gateway a stable identity and MCP URL across restarts.

### 2. Install Graftcode Gateway

```powershell
# Windows (PowerShell)
iwr https://grft.dev/get | iex
```

```bash
# macOS / Linux
curl -fsSL https://grft.dev/get | sh
```

Check it: `gg --help`

### 3. Clone and install the agent's dependencies

```bash
git clone https://github.com/<your-username>/graftcode-helpdesk-agent.git
cd graftcode-helpdesk-agent

python -m venv .venv
# Windows:        .venv\Scripts\Activate.ps1
# macOS / Linux:  source .venv/bin/activate

pip install -r requirements.txt
```

`/backend` needs nothing installed — that is the point.

### 4. Configure `.env`

```powershell
Copy-Item .env.example .env   # Windows
```
```bash
cp .env.example .env          # macOS / Linux
```

Fill in `GC_PROJECT_KEY` and `LLM_API_KEY` now; `GRAFTCODE_MCP_URL` is filled in
at step 6 once Gateway tells you the URL.

> `.env` is in `.gitignore`. Never commit it. Only `.env.example` is tracked.

### 5. Start Graftcode Gateway

```powershell
.\scripts\run-gateway.ps1          # Windows
```
```bash
./scripts/run-gateway.sh           # macOS / Linux
```

Which runs:

```
gg ./backend --runtime python --types HelpdeskService \
   --mcpBaseClass helpdesk_service.HelpdeskService \
   --port 8080 --httpPort 8081
```

| Flag | Why |
| --- | --- |
| `./backend` | The module to host. Gateway loads it and introspects it. |
| `--runtime python` | Pins the runtime instead of relying on auto-detection. |
| `--types HelpdeskService` | Exposes only this class, so the storage helpers in `store.py` do not become tools. |
| `--mcpBaseClass helpdesk_service.HelpdeskService` | Lets Gateway resolve a bare method name in `tools/call` to this declaring type. |
| `--port 8080 --httpPort 8081` | Gateway defaults to 80/81; 8080/8081 avoid a port clash on Windows and avoid needing root on Linux. |

`GC_PROJECT_KEY` is read from `.env` by the scripts and exported into the
environment — Gateway reads it from there, and the environment variable overrides
the `--projectKey` flag.

### 6. Connect the agent to the MCP endpoint

Open **Graftcode Vision** at the address `gg` prints — `http://localhost:8081/GV`
with the ports above. You will see `HelpdeskService` and its 12 methods with the
schemas Gateway generated. Copy the **MCP server URL** shown there into `.env`:

```ini
GRAFTCODE_MCP_URL=http://localhost:8081/mcp
```

Vision is also the quickest way to sanity-check a single method before involving
the model at all.

---

## Running it

Leave `gg` running in its own terminal. In a second terminal:

```bash
python agent/main.py          # interactive CLI
python agent/demo.py          # scripted multi-step scenarios
python agent/demo.py --list   # see the scenarios without running them
python agent/demo.py 2 3      # run scenarios 2 and 3 only
```

In the CLI, `/tools` lists what was discovered, `/help` shows examples, `/quit` exits.

Reset the demo data between runs (stop `gg` first — it holds the module open):

```bash
python scripts/reset_demo_data.py
```

### The same endpoint in other MCP clients

Because the endpoint is a standard MCP server, it also works unchanged in Cursor,
Claude Desktop and anything else that speaks MCP. `mcp.example.json` has the
config for both the direct HTTP form and the `mcp-remote` stdio bridge that
Claude Desktop needs.

---

## Example prompts and output

Discovery, on startup — the full toolset, read from `tools/list`:

```
  12 tool(s) discovered from the Gateway
   • search_tickets
       status, priority, assignee, requester, category, text, unassigned_only, limit
       Search the ticket queue with optional filters.
   • get_ticket
       ticket_id
       Fetch one ticket in full, including its comment history.
   • check_agent_availability
       team, skill, available_only
       List support engineers with their current workload and capacity.
   • get_sla_breaches
       include_at_risk
       Report open tickets that have breached their SLA or are about to.
   • create_ticket
       requester, subject, description, category, priority, department
       Raise a new support ticket and return its generated reference.
   • assign_ticket
       ticket_id, agent_name, note
       Assign a ticket to an engineer and move it to in_progress.
   …
```

### Investigate → escalate → staff → annotate

```
you › HD-1003 has been sitting there far too long and Ananya needs the laptop
      before Thursday's audit. Look at what's happened on it so far, escalate it
      with that reason, and put it with an available endpoint engineer. Leave a
      note saying the audit is the driver.

  Let me look at the ticket and who is free.
  → get_ticket(ticket_id='HD-1003')
  → check_agent_availability(team='endpoint')
    { "ok": true, "ticket": { "id": "HD-1003", "subject": "Laptop will not boot after…
    { "ok": true, "count": 1, "agents": [ { "name": "Sana Qureshi", "team": "endpoint",…
  → escalate_ticket(ticket_id='HD-1003', reason='Blocking Thursday audit walkthrough; 26h past an 8h SLA target.')
    { "ok": true, "message": "HD-1003 escalated to urgent.", "previous_priority": "high"…
  → assign_ticket(ticket_id='HD-1003', agent_name='Sana Qureshi', note='Audit deadline Thursday.')
    { "ok": true, "message": "HD-1003 assigned to Sana Qureshi.", "assigned_to": "Sana Q…
  → add_comment(ticket_id='HD-1003', author='Helpdesk Agent', comment='Escalated to urgent. Thursday audit walkthrough is the driver.')
    { "ok": true, "message": "Comment added to HD-1003.", "comment_count": 4 }

agent › HD-1003 is now urgent and with Sana Qureshi (endpoint team), who had 0 of 5
        slots used. I noted the Thursday audit as the driver. It is 26h past its 8h
        target, so it is already a breach.
```

**Five backend methods, one sentence of input, no glue code.** Note that the
agent read the ticket and the roster *before* choosing — `Sana Qureshi` was not in
the prompt, and Daniel Okoro (the other endpoint engineer) was skipped because the
backend reports him as on leave.

### Raise → find capacity → assign

```
you › Raj Malhotra in finance just called — he cannot reach the VPN from home at
      all this morning, the client drops straight after authentication. Raise it
      as high priority and get it to whoever on the network team has the
      lightest load.

  → create_ticket(requester='Raj Malhotra', subject='VPN client drops immediately after authentication',
                  description='Cannot reach the VPN from home; the client disconnects right after auth.',
                  category='network', priority='high', department='finance')
  → check_agent_availability(team='network', skill='vpn')
  → assign_ticket(ticket_id='HD-1009', agent_name='Arjun Mehta')

agent › Raised HD-1009 at high priority and assigned it to Arjun Mehta, who has the
        lightest network load (0 of 5 open). Priya Nair is already on HD-1001, the
        other live VPN ticket.
```

The agent used the `HD-1009` reference the backend generated rather than guessing one.

### Act across a whole set

```
you › Which tickets have breached their SLA? Escalate each one to urgent, citing
      how far overdue it is, and tell me which of them still have nobody assigned.

  → get_sla_breaches()
  → escalate_ticket(ticket_id='HD-1001', reason='SLA breached — 22.0h past an 8h target.')
  → escalate_ticket(ticket_id='HD-1003', reason='SLA breached — 18.0h past an 8h target.')
  → escalate_ticket(ticket_id='HD-1007', reason='SLA breached — 2.0h past a 4h target.')
  → search_tickets(unassigned_only=True, priority='urgent')

agent › Five tickets are past target. HD-1002 and HD-1007 were already urgent, so
        their escalations are recorded as repeat escalations. HD-1001, HD-1003 and
        HD-1008 moved up to urgent. Of those, HD-1002, HD-1003 and HD-1007 still
        have nobody on them — HD-1007 is the warehouse wifi outage, which I would
        take first.
```

### Recovering from a rejected call

```
you › Assign HD-1007 to Daniel Okoro please.

  → assign_ticket(ticket_id='HD-1007', agent_name='Daniel Okoro')
    { "ok": false, "error": "Daniel Okoro is on_leave and cannot take new work.",
      "available_on_same_team": ["Sana Qureshi"] }
  → check_agent_availability(team='network')

agent › Daniel Okoro is on leave, so I did not assign it to him. HD-1007 is a wifi
        outage, which is network rather than endpoint anyway — Arjun Mehta and Priya
        Nair are both free there. Want me to give it to Arjun?
```

The backend refused, told the agent why, and the agent corrected course instead of
reporting a failure.

> The tool-call traces above are real output from this agent. The prose lines are
> representative — exact wording varies by model and run, which is why `demo.py`
> asserts on *which backend methods were invoked* rather than on the text.

---

## Testing

```bash
pytest tests/ -q        # 46 tests, no API key and no gg binary needed
```

Three layers:

**1. `tests/test_backend.py` — business logic (30 tests).** Calls the static
methods directly. Covers the lifecycle, validation, capacity and shift rules,
SLA calculation, and persistence across calls. It also asserts the properties
Gateway's introspection depends on: every public method is a `@staticmethod`,
every parameter and return value is annotated, every parameter is a primitive,
every method returns `str`, and every method has a docstring. If someone adds a
method that Gateway cannot expose cleanly, this test fails.

**2. `tests/test_agent_loop.py` — the agent plumbing (16 tests).** Runs the real
MCP client over Streamable HTTP against the Gateway test double, driven by a
scripted brain instead of a live model. That isolates discovery, tool-name
sanitisation, argument passing, concurrent calls, result feeding, chaining,
error recovery and the step limit from model behaviour, so it runs offline.
One test greps `/agent` to enforce that no backend method name is hardcoded there.

**3. `agent/demo.py` — end-to-end with a real model against real `gg`.** Seven
scenarios written so that answering them requires chaining several methods. Each
asserts that the expected backend methods were actually invoked, so a run where
the model stops calling tools fails loudly rather than passing on fluent prose.

### About `tests/fake_gateway.py`

A ~200-line stub that emulates what Gateway serves — `POST /mcp` Streamable HTTP
with `initialize` / `tools/list` / `tools/call`, `405` on `GET /mcp` — by
reflecting over `HelpdeskService`'s static methods and deriving JSON Schema from
their signatures. It is the one place in the repo with MCP protocol code, and it
is there so a reviewer can verify the agent without installing `gg`:

```bash
python tests/fake_gateway.py --port 8931
# then, in another terminal:
GRAFTCODE_MCP_URL=http://127.0.0.1:8931/mcp python agent/main.py
```

It is a test double, not a component: nothing in `/agent` or `/backend` imports
it, and where it differs from the real Gateway, the real Gateway is correct.

---

## Repository layout

```
graftcode-helpdesk-agent/
├── backend/                    ← hosted by gg; the whole API surface
│   ├── helpdesk_service.py       HelpdeskService — 12 public static methods
│   ├── store.py                  SQLite schema, seed data, helpers
│   ├── pyproject.toml            module metadata; zero dependencies
│   ├── README.md                 rules for adding a method
│   └── data/helpdesk.db          created on first load (git-ignored)
│
├── agent/                      ← MCP client + LLM agent
│   ├── main.py                   interactive CLI
│   ├── demo.py                   scripted end-to-end scenarios
│   ├── runner.py                 reason → call → observe loop
│   ├── llm.py                    Anthropic / OpenAI tool-calling adapters
│   ├── mcp_client.py             MCP SDK, discovery, tool-name mapping
│   └── config.py                 .env loading and validation
│
├── tests/
│   ├── test_backend.py           business logic + Gateway-compatibility checks
│   ├── test_agent_loop.py        discovery, chaining, error recovery
│   ├── fake_gateway.py           DEV-ONLY Gateway emulator
│   └── conftest.py
│
├── scripts/
│   ├── run-gateway.ps1           start gg (Windows)
│   ├── run-gateway.sh            start gg (macOS / Linux)
│   └── reset_demo_data.py        re-seed the demo queue
│
├── .env.example                  GC_PROJECT_KEY, GRAFTCODE_MCP_URL, LLM_API_KEY
├── .gitignore                    .env and *.db are ignored
├── mcp.example.json              same endpoint for Cursor / Claude Desktop
└── requirements.txt              agent dependencies only
```

---

## Troubleshooting

**`gg` starts but Vision shows no methods, or marks them unsupported.**
Gateway needs parameter *and* return type annotations on public methods;
without them a parameter shows as `undefined`. Every method in
`helpdesk_service.py` is annotated — if you added one, run `pytest tests/test_backend.py`
and the annotation test will point at it.

**`gg` cannot start the Python runtime.**
Gateway needs the Python *shared library* (`libpython3.x.so` / `python3x.dll`),
not just the interpreter. Point it at one with `HYPERTUBE_PYTHON_RUNTIME_PATH`,
and set `HYPERTUBE_PYTHON_VERSION` (`3.13` on Linux/macOS, `313` on Windows).

**The agent exits with “Connection failed”.**
Check `gg` is still running, that `GRAFTCODE_MCP_URL` ends in `/mcp`, and that the
port matches the `--httpPort` you started Gateway with. Gateway answers
`GET /mcp` with `405` by design — that is not an error; MCP uses `POST`.

**“The Gateway returned no tools.”**
Usually `--types HelpdeskService` not matching, or `gg` pointed at the wrong path.
Open Vision and confirm the class is listed before blaming the agent.

**Port 80 or 8080 already in use.**
Pass different ports and update `.env` to match:
`./scripts/run-gateway.sh` with `PORT=9000 HTTP_PORT=9001`, or
`.\scripts\run-gateway.ps1 -Port 9000 -HttpPort 9001`.

**The database is locked.**
`gg` holds the module and its SQLite file open. Stop Gateway before running
`scripts/reset_demo_data.py`.

**The agent stops mid-task.**
Raise `AGENT_MAX_STEPS` in `.env`. The default of 12 reasoning steps covers every
demo scenario with room to spare.

---

## Submission details

| | |
| --- | --- |
| **Track** | 1 — AI Agents & MCP |
| **Problem statement** | `PS11` |
| **Backend language** | Python (standard library only) |
| **Agent** | Official MCP Python SDK + Anthropic / OpenAI tool-calling |
| **Graftcode integration** | `gg` hosts `./backend` and generates `/mcp` from public static methods |
| **Custom MCP wrappers** | none |
| **REST / GraphQL endpoints** | none |

`#BuildWithGraftCode`
