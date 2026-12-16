"""SQLite persistence layer for the helpdesk backend.

Deliberately dependency-free (stdlib only) so that Graftcode Gateway can host
this module without installing anything into its embedded Python runtime.

This file contains NO business logic and NO transport code -- it is purely the
storage substrate used by `helpdesk_service.HelpdeskService`.
"""

from __future__ import annotations

import json
import os
import sqlite3
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

# The DB lives next to the module so the path is stable no matter what working
# directory `gg` is launched from. Override with HELPDESK_DB_PATH if needed.
DEFAULT_DB_PATH = Path(__file__).resolve().parent / "data" / "helpdesk.db"

# Hours before a ticket of each priority is considered to have breached SLA.
SLA_HOURS: dict[str, int] = {"urgent": 4, "high": 8, "medium": 24, "low": 72}

VALID_STATUSES = ("open", "in_progress", "waiting_on_user", "resolved", "cancelled")
VALID_PRIORITIES = ("low", "medium", "high", "urgent")


def db_path() -> Path:
    raw = os.environ.get("HELPDESK_DB_PATH")
    path = Path(raw).expanduser().resolve() if raw else DEFAULT_DB_PATH
    path.parent.mkdir(parents=True, exist_ok=True)
    return path


def utcnow() -> str:
    """Current UTC time as an ISO-8601 string (second precision)."""
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat()


def parse_ts(value: str) -> datetime:
    return datetime.fromisoformat(value)


def connect() -> sqlite3.Connection:
    """Open a short-lived connection with sane concurrency settings.

    Gateway may invoke hosted methods concurrently, so every call gets its own
    connection and WAL + a busy timeout keep writers from colliding.
    """
    conn = sqlite3.connect(str(db_path()), timeout=10.0, isolation_level=None)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA busy_timeout=5000")
    conn.execute("PRAGMA foreign_keys=ON")
    return conn


SCHEMA = """
CREATE TABLE IF NOT EXISTS tickets (
    id              TEXT PRIMARY KEY,
    subject         TEXT NOT NULL,
    description     TEXT NOT NULL DEFAULT '',
    requester       TEXT NOT NULL,
    department      TEXT NOT NULL DEFAULT 'general',
    category        TEXT NOT NULL DEFAULT 'general',
    priority        TEXT NOT NULL DEFAULT 'medium',
    status          TEXT NOT NULL DEFAULT 'open',
    assignee        TEXT,
    resolution      TEXT,
    created_at      TEXT NOT NULL,
    updated_at      TEXT NOT NULL,
    resolved_at     TEXT,
    escalation_count INTEGER NOT NULL DEFAULT 0
);

CREATE TABLE IF NOT EXISTS comments (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    ticket_id  TEXT NOT NULL REFERENCES tickets(id) ON DELETE CASCADE,
    author     TEXT NOT NULL,
    body       TEXT NOT NULL,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS agents (
    name          TEXT PRIMARY KEY,
    team          TEXT NOT NULL,
    skills        TEXT NOT NULL DEFAULT '',
    status        TEXT NOT NULL DEFAULT 'available',
    max_open      INTEGER NOT NULL DEFAULT 5,
    timezone      TEXT NOT NULL DEFAULT 'Asia/Kolkata'
);

CREATE TABLE IF NOT EXISTS counters (
    name  TEXT PRIMARY KEY,
    value INTEGER NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_tickets_status   ON tickets(status);
CREATE INDEX IF NOT EXISTS idx_tickets_assignee ON tickets(assignee);
CREATE INDEX IF NOT EXISTS idx_comments_ticket  ON comments(ticket_id);
"""

SEED_AGENTS: list[tuple[str, str, str, str, int]] = [
    ("Priya Nair",      "network",  "vpn,firewall,routing,wifi",        "available",   6),
    ("Arjun Mehta",     "network",  "vpn,dns,load-balancer",            "available",   5),
    ("Sana Qureshi",    "endpoint", "windows,laptop-hardware,imaging",  "available",   5),
    ("Daniel Okoro",    "endpoint", "macos,mdm,peripherals",            "on_leave",    5),
    ("Ritika Sharma",   "identity", "sso,mfa,active-directory,okta",    "available",   6),
    ("Vikram Iyer",     "apps",     "erp,crm,email,sharepoint",         "available",   5),
    ("Chen Wei",        "apps",     "database,reporting,bi",            "busy",        4),
]

# (id, subject, description, requester, department, category, priority, status,
#  assignee, age_hours)
SEED_TICKETS: list[tuple[str, str, str, str, str, str, str, str, str | None, int]] = [
    ("HD-1001", "VPN disconnects every few minutes",
     "Remote worker drops off the corporate VPN roughly every 5 minutes on the Mumbai gateway.",
     "Raj Malhotra", "finance", "network", "high", "in_progress", "Priya Nair", 30),

    ("HD-1002", "Cannot log in to the CRM after password reset",
     "SSO redirect loops back to the login page after resetting the account password.",
     "Fatima Sheikh", "sales", "identity", "urgent", "open", None, 9),

    ("HD-1003", "Laptop will not boot after the overnight update",
     "ThinkPad T14 shows a recovery screen following the latest Windows feature update.",
     "Ananya Rao", "operations", "endpoint", "high", "open", None, 26),

    ("HD-1004", "Request: second monitor for the new analyst",
     "New joiner in the reporting team needs a 27-inch monitor and a dock.",
     "Kabir Shah", "analytics", "hardware", "low", "open", None, 50),

    ("HD-1005", "Shared mailbox missing from Outlook",
     "The accounts-payable shared mailbox stopped appearing in Outlook for three users.",
     "Meera Joshi", "finance", "apps", "medium", "waiting_on_user", "Vikram Iyer", 14),

    ("HD-1006", "MFA prompts not arriving on the new handset",
     "Push notifications never reach the device after a phone upgrade.",
     "Tom Bennett", "legal", "identity", "medium", "resolved", "Ritika Sharma", 72),

    ("HD-1007", "Warehouse wifi dead in aisle 7",
     "Handheld scanners lose the access point in the rear half of the warehouse.",
     "Suresh Pillai", "logistics", "network", "urgent", "open", None, 6),

    ("HD-1008", "Reporting dashboard times out on large date ranges",
     "BI dashboard returns a gateway timeout for any range wider than 90 days.",
     "Nisha Verma", "analytics", "apps", "medium", "in_progress", "Chen Wei", 40),
]

SEED_COMMENTS: list[tuple[str, str, str, int]] = [
    ("HD-1001", "Priya Nair", "Replaced the IKE profile on the Mumbai gateway; asked the user to retest.", 20),
    ("HD-1001", "Raj Malhotra", "Still dropping, though less often than before.", 4),
    ("HD-1003", "Ananya Rao", "I need this back before Thursday's audit walkthrough.", 3),
    ("HD-1005", "Vikram Iyer", "Waiting on the user to confirm which three accounts are affected.", 10),
    ("HD-1008", "Chen Wei", "Found a missing index on fact_sales; testing the fix in staging.", 12),
]


def initialise(force_reseed: bool = False) -> dict[str, Any]:
    """Create the schema and, on a fresh database, load the demo dataset."""
    conn = connect()
    try:
        conn.executescript(SCHEMA)

        if force_reseed:
            conn.execute("DELETE FROM comments")
            conn.execute("DELETE FROM tickets")
            conn.execute("DELETE FROM agents")
            conn.execute("DELETE FROM counters")

        already = conn.execute("SELECT COUNT(*) AS n FROM tickets").fetchone()["n"]
        if already:
            return {"seeded": False, "tickets": already}

        now = datetime.now(timezone.utc).replace(microsecond=0)

        conn.executemany(
            "INSERT INTO agents (name, team, skills, status, max_open) VALUES (?,?,?,?,?)",
            SEED_AGENTS,
        )

        for (tid, subject, desc, requester, dept, cat, prio, status,
             assignee, age_hours) in SEED_TICKETS:
            created = (now - timedelta(hours=age_hours)).isoformat()
            updated = (now - timedelta(hours=max(0, age_hours - 2))).isoformat()
            resolved = updated if status == "resolved" else None
            conn.execute(
                """INSERT INTO tickets
                   (id, subject, description, requester, department, category,
                    priority, status, assignee, resolution, created_at,
                    updated_at, resolved_at, escalation_count)
                   VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,0)""",
                (tid, subject, desc, requester, dept, cat, prio, status, assignee,
                 "Re-enrolled the authenticator on the new handset." if status == "resolved" else None,
                 created, updated, resolved),
            )

        for ticket_id, author, body, age_hours in SEED_COMMENTS:
            conn.execute(
                "INSERT INTO comments (ticket_id, author, body, created_at) VALUES (?,?,?,?)",
                (ticket_id, author, body, (now - timedelta(hours=age_hours)).isoformat()),
            )

        conn.execute("INSERT INTO counters (name, value) VALUES ('ticket', 1008)")
        return {"seeded": True, "tickets": len(SEED_TICKETS), "agents": len(SEED_AGENTS)}
    finally:
        conn.close()


def next_ticket_id(conn: sqlite3.Connection) -> str:
    conn.execute(
        "INSERT INTO counters (name, value) VALUES ('ticket', 1000) "
        "ON CONFLICT(name) DO UPDATE SET value = value + 1"
    )
    value = conn.execute("SELECT value FROM counters WHERE name='ticket'").fetchone()["value"]
    return f"HD-{value}"


def row_to_dict(row: sqlite3.Row | None) -> dict[str, Any] | None:
    return dict(row) if row is not None else None


def ok(**payload: Any) -> str:
    """Serialise a successful result as JSON text."""
    return json.dumps({"ok": True, **payload}, indent=2, default=str)


def err(message: str, **payload: Any) -> str:
    """Serialise a failure as JSON text.

    Returned (not raised) so the agent receives a readable, actionable message
    through MCP instead of an opaque transport-level error.
    """
    return json.dumps({"ok": False, "error": message, **payload}, indent=2, default=str)


def sla_deadline(created_at: str, priority: str) -> datetime:
    return parse_ts(created_at) + timedelta(hours=SLA_HOURS.get(priority, 24))
