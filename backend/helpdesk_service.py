"""HelpdeskService -- the entire backend surface of this application.

This is a plain Python class. There are no HTTP controllers, no FastAPI or
Flask routes, no GraphQL schema, no MCP tool definitions and no hand-written
adapters anywhere in this repository's application code.

Graftcode Gateway (`gg`) loads this module, introspects the public static
methods below and publishes each one as an MCP tool at POST /mcp, generating
the JSON Schema for every tool from these Python type annotations. The
docstrings become the tool descriptions the agent reasons over, so they are
written for a model reader as much as a human one.

Conventions that exist specifically so Gateway can introspect cleanly:

  * Every public method is a @staticmethod -- static methods are what Gateway
    exposes as MCP tools.
  * Every parameter and return value carries an explicit type annotation.
    Gateway marks methods with unannotated parameters as unsupported.
  * Parameters are primitives (str / int / bool) with defaults rather than
    nested objects, so the generated schema stays flat and easy for an LLM to
    fill in correctly.
  * Every method returns a JSON string. Gateway returns method results to MCP
    clients as text, so emitting JSON text keeps the contract explicit and
    machine-parseable on the agent side.
  * Failures are returned as JSON with "ok": false rather than raised, so the
    agent gets an actionable message it can recover from instead of a
    transport-level error.

Helper functions that are not part of the public surface are prefixed with an
underscore and live outside the class.
"""

from __future__ import annotations

import sqlite3
from datetime import datetime, timezone

from store import (  # type: ignore[import-not-found]
    SLA_HOURS,
    VALID_PRIORITIES,
    VALID_STATUSES,
    connect,
    err,
    initialise,
    next_ticket_id,
    ok,
    parse_ts,
    row_to_dict,
    sla_deadline,
    utcnow,
)

# Make sure the schema exists the first time the module is loaded by Gateway.
initialise()

_PRIORITY_RANK = {"low": 0, "medium": 1, "high": 2, "urgent": 3}
_OPEN_STATUSES = ("open", "in_progress", "waiting_on_user")


def _fetch_ticket(conn: sqlite3.Connection, ticket_id: str) -> dict | None:
    row = conn.execute("SELECT * FROM tickets WHERE id = ?", (ticket_id.strip().upper(),)).fetchone()
    return row_to_dict(row)


def _comments(conn: sqlite3.Connection, ticket_id: str) -> list[dict]:
    rows = conn.execute(
        "SELECT author, body, created_at FROM comments WHERE ticket_id = ? ORDER BY id",
        (ticket_id,),
    ).fetchall()
    return [dict(r) for r in rows]


def _open_load(conn: sqlite3.Connection, agent_name: str) -> int:
    row = conn.execute(
        f"SELECT COUNT(*) AS n FROM tickets WHERE assignee = ? "
        f"AND status IN ({','.join('?' * len(_OPEN_STATUSES))})",
        (agent_name, *_OPEN_STATUSES),
    ).fetchone()
    return int(row["n"])


def _log(conn: sqlite3.Connection, ticket_id: str, author: str, body: str) -> None:
    conn.execute(
        "INSERT INTO comments (ticket_id, author, body, created_at) VALUES (?,?,?,?)",
        (ticket_id, author, body, utcnow()),
    )


def _touch(conn: sqlite3.Connection, ticket_id: str) -> None:
    conn.execute("UPDATE tickets SET updated_at = ? WHERE id = ?", (utcnow(), ticket_id))


def _sla_view(ticket: dict) -> dict:
    """Attach SLA status to a ticket dict without mutating the stored row."""
    if ticket["status"] in ("resolved", "cancelled"):
        return {"state": "closed", "hours_remaining": None}
    deadline = sla_deadline(ticket["created_at"], ticket["priority"])
    remaining = (deadline - datetime.now(timezone.utc)).total_seconds() / 3600.0
    return {
        "target_hours": SLA_HOURS.get(ticket["priority"], 24),
        "deadline": deadline.isoformat(),
        "hours_remaining": round(remaining, 1),
        "state": "breached" if remaining < 0 else ("at_risk" if remaining < 2 else "on_track"),
    }


class HelpdeskService:
    """IT helpdesk and ticketing operations for a mid-sized company.

    Covers the full lifecycle of a support ticket: raising it, triaging it,
    finding a qualified engineer, assigning it, escalating it when it slips,
    and resolving or cancelling it. All state is persisted in SQLite, so
    changes made by one call are visible to every later call.
    """

    # ---------------------------------------------------------------- reads

    @staticmethod
    def search_tickets(
        status: str = "",
        priority: str = "",
        assignee: str = "",
        requester: str = "",
        category: str = "",
        text: str = "",
        unassigned_only: bool = False,
        limit: int = 20,
    ) -> str:
        """Search the ticket queue with optional filters.

        Use this to answer questions like "what is still open", "what is
        assigned to Priya" or "show me urgent network tickets". Every filter is
        optional; leave a filter as an empty string to ignore it. Results are
        ordered most urgent first, then oldest first.

        Args:
            status: One of open, in_progress, waiting_on_user, resolved,
                cancelled. Empty means any status.
            priority: One of low, medium, high, urgent. Empty means any.
            assignee: Full name of the assigned engineer. Empty means any.
            requester: Full name of the person who raised the ticket.
            category: Ticket category, e.g. network, identity, endpoint, apps,
                hardware.
            text: Free-text fragment matched against subject and description.
            unassigned_only: When true, return only tickets that are still
                open and have nobody assigned -- the triage backlog.
            limit: Maximum number of tickets to return (1-100).

        Returns:
            JSON text with a "count" and a "tickets" array; each ticket
            includes its SLA state.
        """
        clauses: list[str] = []
        params: list[object] = []

        if status.strip():
            clauses.append("status = ?")
            params.append(status.strip().lower())
        if priority.strip():
            clauses.append("priority = ?")
            params.append(priority.strip().lower())
        if assignee.strip():
            clauses.append("assignee LIKE ?")
            params.append(f"%{assignee.strip()}%")
        if requester.strip():
            clauses.append("requester LIKE ?")
            params.append(f"%{requester.strip()}%")
        if category.strip():
            clauses.append("category = ?")
            params.append(category.strip().lower())
        if text.strip():
            clauses.append("(subject LIKE ? OR description LIKE ?)")
            params.extend([f"%{text.strip()}%", f"%{text.strip()}%"])
        if unassigned_only:
            # "Unassigned" only means something for live tickets, so this also
            # excludes resolved and cancelled ones unless an explicit status
            # filter was given.
            clauses.append("(assignee IS NULL OR assignee = '')")
            if not status.strip():
                clauses.append(f"status IN ({','.join('?' * len(_OPEN_STATUSES))})")
                params.extend(_OPEN_STATUSES)

        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        capped = max(1, min(int(limit), 100))

        conn = connect()
        try:
            rows = conn.execute(
                f"""SELECT * FROM tickets {where}
                    ORDER BY CASE priority
                        WHEN 'urgent' THEN 0 WHEN 'high' THEN 1
                        WHEN 'medium' THEN 2 ELSE 3 END,
                        created_at ASC
                    LIMIT ?""",
                (*params, capped),
            ).fetchall()
        finally:
            conn.close()

        tickets = []
        for row in rows:
            ticket = dict(row)
            tickets.append(
                {
                    "id": ticket["id"],
                    "subject": ticket["subject"],
                    "requester": ticket["requester"],
                    "department": ticket["department"],
                    "category": ticket["category"],
                    "priority": ticket["priority"],
                    "status": ticket["status"],
                    "assignee": ticket["assignee"] or None,
                    "created_at": ticket["created_at"],
                    "sla": _sla_view(ticket),
                }
            )
        return ok(count=len(tickets), tickets=tickets)

    @staticmethod
    def get_ticket(ticket_id: str) -> str:
        """Fetch one ticket in full, including its comment history.

        Call this before acting on a ticket so the decision is based on the
        current status, priority, assignee and conversation rather than on a
        stale search result.

        Args:
            ticket_id: Ticket reference such as HD-1003. Case-insensitive.

        Returns:
            JSON text with the ticket, its SLA state and all comments, or an
            error when no such ticket exists.
        """
        conn = connect()
        try:
            ticket = _fetch_ticket(conn, ticket_id)
            if ticket is None:
                return err(f"No ticket found with id {ticket_id!r}.", ticket_id=ticket_id)
            ticket["sla"] = _sla_view(ticket)
            ticket["comments"] = _comments(conn, ticket["id"])
        finally:
            conn.close()
        return ok(ticket=ticket)

    @staticmethod
    def check_agent_availability(team: str = "", skill: str = "", available_only: bool = True) -> str:
        """List support engineers with their current workload and capacity.

        Use this before assigning work so the ticket goes to someone who is on
        shift, has the right skills and is not already at capacity. The
        "has_capacity" flag and "open_tickets" count are computed live from the
        ticket table.

        Args:
            team: Filter by team, e.g. network, endpoint, identity, apps.
                Empty means all teams.
            skill: Filter by a single skill tag, e.g. vpn, sso, macos, erp.
            available_only: When true, exclude engineers who are busy or on
                leave.

        Returns:
            JSON text with an "agents" array ordered by spare capacity,
            most-free first.
        """
        clauses: list[str] = []
        params: list[object] = []
        if team.strip():
            clauses.append("team = ?")
            params.append(team.strip().lower())
        if skill.strip():
            clauses.append("skills LIKE ?")
            params.append(f"%{skill.strip().lower()}%")
        if available_only:
            clauses.append("status = 'available'")
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""

        conn = connect()
        try:
            rows = conn.execute(f"SELECT * FROM agents {where} ORDER BY name", tuple(params)).fetchall()
            agents = []
            for row in rows:
                agent = dict(row)
                load = _open_load(conn, agent["name"])
                agents.append(
                    {
                        "name": agent["name"],
                        "team": agent["team"],
                        "skills": [s for s in agent["skills"].split(",") if s],
                        "status": agent["status"],
                        "open_tickets": load,
                        "max_open": agent["max_open"],
                        "spare_capacity": agent["max_open"] - load,
                        "has_capacity": load < agent["max_open"] and agent["status"] == "available",
                    }
                )
        finally:
            conn.close()

        agents.sort(key=lambda a: (-a["spare_capacity"], a["name"]))
        return ok(count=len(agents), agents=agents)

    @staticmethod
    def get_sla_breaches(include_at_risk: bool = True) -> str:
        """Report open tickets that have breached their SLA or are about to.

        SLA targets are 4h for urgent, 8h for high, 24h for medium and 72h for
        low, measured from the time the ticket was created. Use this for
        queue-health questions such as "what is overdue" or "what needs
        attention today".

        Args:
            include_at_risk: When true, also return tickets with under two
                hours left before they breach.

        Returns:
            JSON text with "breached" and "at_risk" arrays, each ordered by how
            far past the deadline the ticket is.
        """
        conn = connect()
        try:
            rows = conn.execute(
                f"SELECT * FROM tickets WHERE status IN ({','.join('?' * len(_OPEN_STATUSES))})",
                _OPEN_STATUSES,
            ).fetchall()
        finally:
            conn.close()

        breached: list[dict] = []
        at_risk: list[dict] = []
        for row in rows:
            ticket = dict(row)
            sla = _sla_view(ticket)
            entry = {
                "id": ticket["id"],
                "subject": ticket["subject"],
                "priority": ticket["priority"],
                "status": ticket["status"],
                "assignee": ticket["assignee"] or None,
                "requester": ticket["requester"],
                "hours_remaining": sla["hours_remaining"],
                "hours_overdue": round(-sla["hours_remaining"], 1) if sla["hours_remaining"] < 0 else 0.0,
            }
            if sla["state"] == "breached":
                breached.append(entry)
            elif sla["state"] == "at_risk":
                at_risk.append(entry)

        breached.sort(key=lambda t: -t["hours_overdue"])
        at_risk.sort(key=lambda t: t["hours_remaining"])
        return ok(
            breached_count=len(breached),
            breached=breached,
            at_risk_count=len(at_risk) if include_at_risk else 0,
            at_risk=at_risk if include_at_risk else [],
            sla_targets_hours=SLA_HOURS,
        )

    # --------------------------------------------------------------- writes

    @staticmethod
    def create_ticket(
        requester: str,
        subject: str,
        description: str = "",
        category: str = "general",
        priority: str = "medium",
        department: str = "general",
    ) -> str:
        """Raise a new support ticket and return its generated reference.

        The ticket starts unassigned with status "open". Pair this with
        check_agent_availability and assign_ticket to get it onto someone's
        queue in the same conversation.

        Args:
            requester: Full name of the person reporting the problem.
            subject: One-line summary of the problem.
            description: Fuller detail, including any error text or steps
                already tried.
            category: network, identity, endpoint, apps, hardware or general.
            priority: low, medium, high or urgent. Defaults to medium.
            department: The requester's department, e.g. finance, sales.

        Returns:
            JSON text with the created ticket, including its new id.
        """
        if not requester.strip():
            return err("requester is required.")
        if not subject.strip():
            return err("subject is required.")

        prio = priority.strip().lower() or "medium"
        if prio not in VALID_PRIORITIES:
            return err(f"priority must be one of {list(VALID_PRIORITIES)}, got {priority!r}.")

        conn = connect()
        try:
            conn.execute("BEGIN IMMEDIATE")
            ticket_id = next_ticket_id(conn)
            now = utcnow()
            conn.execute(
                """INSERT INTO tickets
                   (id, subject, description, requester, department, category,
                    priority, status, assignee, resolution, created_at,
                    updated_at, resolved_at, escalation_count)
                   VALUES (?,?,?,?,?,?,?,'open',NULL,NULL,?,?,NULL,0)""",
                (ticket_id, subject.strip(), description.strip(), requester.strip(),
                 (department.strip().lower() or "general"),
                 (category.strip().lower() or "general"), prio, now, now),
            )
            _log(conn, ticket_id, "system", f"Ticket raised by {requester.strip()} at {prio} priority.")
            conn.execute("COMMIT")
            ticket = _fetch_ticket(conn, ticket_id)
        finally:
            conn.close()

        ticket["sla"] = _sla_view(ticket)
        return ok(message=f"Created {ticket_id}.", ticket=ticket)

    @staticmethod
    def assign_ticket(ticket_id: str, agent_name: str = "", note: str = "") -> str:
        """Assign a ticket to an engineer and move it to in_progress.

        Leave agent_name empty to let the backend pick the best-matched
        engineer automatically: it prefers someone on the team matching the
        ticket's category who is available and has the most spare capacity.
        Assigning an engineer who is on leave, busy or at capacity is refused,
        and the error names who is free instead.

        Args:
            ticket_id: Ticket reference such as HD-1003.
            agent_name: Full name of the engineer. Empty means auto-assign.
            note: Optional handover note added to the ticket's history.

        Returns:
            JSON text with the updated ticket and who it went to.
        """
        conn = connect()
        try:
            ticket = _fetch_ticket(conn, ticket_id)
            if ticket is None:
                return err(f"No ticket found with id {ticket_id!r}.", ticket_id=ticket_id)
            if ticket["status"] in ("resolved", "cancelled"):
                return err(
                    f"{ticket['id']} is {ticket['status']} and cannot be assigned. "
                    f"Reopen it first with update_ticket.",
                    ticket_id=ticket["id"],
                )

            chosen = agent_name.strip()
            if chosen:
                row = conn.execute(
                    "SELECT * FROM agents WHERE name LIKE ?", (f"%{chosen}%",)
                ).fetchone()
                if row is None:
                    names = [r["name"] for r in conn.execute("SELECT name FROM agents").fetchall()]
                    return err(f"No engineer named {chosen!r}.", known_agents=names)
                agent = dict(row)
                load = _open_load(conn, agent["name"])
                if agent["status"] != "available":
                    free = [
                        r["name"]
                        for r in conn.execute(
                            "SELECT name FROM agents WHERE team = ? AND status = 'available'",
                            (agent["team"],),
                        ).fetchall()
                    ]
                    return err(
                        f"{agent['name']} is {agent['status']} and cannot take new work.",
                        available_on_same_team=free,
                    )
                if load >= agent["max_open"]:
                    return err(
                        f"{agent['name']} is at capacity ({load}/{agent['max_open']} open tickets).",
                        agent=agent["name"],
                    )
            else:
                candidates = conn.execute(
                    "SELECT * FROM agents WHERE status = 'available' AND (team = ? OR ? = '')",
                    (ticket["category"], ticket["category"]),
                ).fetchall()
                if not candidates:
                    candidates = conn.execute(
                        "SELECT * FROM agents WHERE status = 'available'"
                    ).fetchall()
                scored = [
                    (dict(c), dict(c)["max_open"] - _open_load(conn, dict(c)["name"]))
                    for c in candidates
                ]
                scored = [(a, spare) for a, spare in scored if spare > 0]
                if not scored:
                    return err("Every available engineer is at capacity right now.")
                scored.sort(key=lambda pair: (-pair[1], pair[0]["name"]))
                agent = scored[0][0]

            conn.execute(
                "UPDATE tickets SET assignee = ?, status = 'in_progress', updated_at = ? WHERE id = ?",
                (agent["name"], utcnow(), ticket["id"]),
            )
            body = f"Assigned to {agent['name']} ({agent['team']} team)."
            if note.strip():
                body += f" Note: {note.strip()}"
            _log(conn, ticket["id"], "system", body)
            updated = _fetch_ticket(conn, ticket["id"])
            updated["sla"] = _sla_view(updated)
            open_after = _open_load(conn, agent["name"])
        finally:
            conn.close()

        return ok(
            message=f"{updated['id']} assigned to {agent['name']}.",
            assigned_to=agent["name"],
            team=agent["team"],
            auto_selected=not agent_name.strip(),
            agent_open_tickets=open_after,
            ticket=updated,
        )

    @staticmethod
    def update_ticket(
        ticket_id: str,
        status: str = "",
        priority: str = "",
        category: str = "",
        note: str = "",
    ) -> str:
        """Change a ticket's status, priority or category.

        Only the fields you pass are changed; leave the rest as empty strings.
        Use resolve_ticket rather than this method when closing a ticket out,
        so the resolution text is captured.

        Args:
            ticket_id: Ticket reference such as HD-1003.
            status: open, in_progress, waiting_on_user, resolved or cancelled.
            priority: low, medium, high or urgent.
            category: network, identity, endpoint, apps, hardware or general.
            note: Optional note explaining the change, added to the history.

        Returns:
            JSON text with the updated ticket and the list of fields changed.
        """
        sets: list[str] = []
        params: list[object] = []
        changed: list[str] = []

        if status.strip():
            value = status.strip().lower()
            if value not in VALID_STATUSES:
                return err(f"status must be one of {list(VALID_STATUSES)}, got {status!r}.")
            sets.append("status = ?")
            params.append(value)
            changed.append(f"status -> {value}")
        if priority.strip():
            value = priority.strip().lower()
            if value not in VALID_PRIORITIES:
                return err(f"priority must be one of {list(VALID_PRIORITIES)}, got {priority!r}.")
            sets.append("priority = ?")
            params.append(value)
            changed.append(f"priority -> {value}")
        if category.strip():
            sets.append("category = ?")
            params.append(category.strip().lower())
            changed.append(f"category -> {category.strip().lower()}")

        if not sets and not note.strip():
            return err("Nothing to update: pass at least one of status, priority, category or note.")

        conn = connect()
        try:
            ticket = _fetch_ticket(conn, ticket_id)
            if ticket is None:
                return err(f"No ticket found with id {ticket_id!r}.", ticket_id=ticket_id)

            if sets:
                sets.append("updated_at = ?")
                params.append(utcnow())
                conn.execute(
                    f"UPDATE tickets SET {', '.join(sets)} WHERE id = ?",
                    (*params, ticket["id"]),
                )
            if note.strip():
                _log(conn, ticket["id"], "system", note.strip())
            else:
                _log(conn, ticket["id"], "system", "Updated: " + "; ".join(changed))
            _touch(conn, ticket["id"])

            updated = _fetch_ticket(conn, ticket["id"])
            updated["sla"] = _sla_view(updated)
        finally:
            conn.close()

        return ok(message=f"{updated['id']} updated.", changed=changed, ticket=updated)

    @staticmethod
    def escalate_ticket(ticket_id: str, reason: str, target_priority: str = "urgent") -> str:
        """Raise a ticket's priority and record why it was escalated.

        Refuses to lower a priority -- use update_ticket for that. Escalating
        an already-urgent ticket still records the reason and increments the
        escalation count, which is useful when a ticket needs management
        visibility.

        Args:
            ticket_id: Ticket reference such as HD-1003.
            reason: Why this needs escalating, e.g. "SLA breached by 18h" or
                "blocking Thursday's audit".
            target_priority: The priority to move to. Defaults to urgent.

        Returns:
            JSON text with the updated ticket and its escalation count.
        """
        if not reason.strip():
            return err("reason is required when escalating a ticket.")
        target = target_priority.strip().lower() or "urgent"
        if target not in VALID_PRIORITIES:
            return err(f"target_priority must be one of {list(VALID_PRIORITIES)}, got {target_priority!r}.")

        conn = connect()
        try:
            ticket = _fetch_ticket(conn, ticket_id)
            if ticket is None:
                return err(f"No ticket found with id {ticket_id!r}.", ticket_id=ticket_id)
            if ticket["status"] in ("resolved", "cancelled"):
                return err(
                    f"{ticket['id']} is already {ticket['status']}; nothing to escalate.",
                    ticket_id=ticket["id"],
                )
            if _PRIORITY_RANK[target] < _PRIORITY_RANK[ticket["priority"]]:
                return err(
                    f"{ticket['id']} is already {ticket['priority']}; escalation cannot lower "
                    f"priority to {target}. Use update_ticket to de-prioritise.",
                    ticket_id=ticket["id"],
                )

            conn.execute(
                """UPDATE tickets
                   SET priority = ?, escalation_count = escalation_count + 1, updated_at = ?
                   WHERE id = ?""",
                (target, utcnow(), ticket["id"]),
            )
            _log(
                conn,
                ticket["id"],
                "system",
                f"Escalated {ticket['priority']} -> {target}. Reason: {reason.strip()}",
            )
            updated = _fetch_ticket(conn, ticket["id"])
            updated["sla"] = _sla_view(updated)
        finally:
            conn.close()

        return ok(
            message=f"{updated['id']} escalated to {target}.",
            previous_priority=ticket["priority"],
            escalation_count=updated["escalation_count"],
            ticket=updated,
        )

    @staticmethod
    def add_comment(ticket_id: str, author: str, comment: str) -> str:
        """Append a comment to a ticket's history.

        Use this to record what was communicated to the requester, or to leave
        context for the next engineer, without changing the ticket's state.

        Args:
            ticket_id: Ticket reference such as HD-1003.
            author: Who is speaking, e.g. the engineer's or requester's name.
            comment: The comment text.

        Returns:
            JSON text confirming the comment and the new comment count.
        """
        if not author.strip():
            return err("author is required.")
        if not comment.strip():
            return err("comment text is required.")

        conn = connect()
        try:
            ticket = _fetch_ticket(conn, ticket_id)
            if ticket is None:
                return err(f"No ticket found with id {ticket_id!r}.", ticket_id=ticket_id)
            _log(conn, ticket["id"], author.strip(), comment.strip())
            _touch(conn, ticket["id"])
            total = len(_comments(conn, ticket["id"]))
        finally:
            conn.close()

        return ok(message=f"Comment added to {ticket['id']}.", ticket_id=ticket["id"], comment_count=total)

    @staticmethod
    def resolve_ticket(ticket_id: str, resolution: str, notify_requester: bool = True) -> str:
        """Close a ticket out with a resolution summary.

        Sets status to resolved, stamps the resolution time and records the
        summary in the history. Reports whether the ticket was closed inside
        its SLA, which is what queue reporting is measured on.

        Args:
            ticket_id: Ticket reference such as HD-1003.
            resolution: What actually fixed the problem. Required.
            notify_requester: When true, record that the requester was told.

        Returns:
            JSON text with the resolved ticket and whether it met its SLA.
        """
        if not resolution.strip():
            return err("resolution text is required when resolving a ticket.")

        conn = connect()
        try:
            ticket = _fetch_ticket(conn, ticket_id)
            if ticket is None:
                return err(f"No ticket found with id {ticket_id!r}.", ticket_id=ticket_id)
            if ticket["status"] == "resolved":
                return err(f"{ticket['id']} is already resolved.", ticket_id=ticket["id"])

            sla_before = _sla_view(ticket)
            now = utcnow()
            conn.execute(
                """UPDATE tickets
                   SET status = 'resolved', resolution = ?, resolved_at = ?, updated_at = ?
                   WHERE id = ?""",
                (resolution.strip(), now, now, ticket["id"]),
            )
            _log(conn, ticket["id"], "system", f"Resolved: {resolution.strip()}")
            if notify_requester:
                _log(
                    conn,
                    ticket["id"],
                    "system",
                    f"Resolution notice sent to {ticket['requester']}.",
                )
            updated = _fetch_ticket(conn, ticket["id"])
        finally:
            conn.close()

        hours_open = round(
            (parse_ts(now) - parse_ts(ticket["created_at"])).total_seconds() / 3600.0, 1
        )
        return ok(
            message=f"{updated['id']} resolved.",
            hours_open=hours_open,
            sla_target_hours=SLA_HOURS.get(ticket["priority"], 24),
            met_sla=sla_before["state"] != "breached",
            requester_notified=notify_requester,
            ticket=updated,
        )

    @staticmethod
    def cancel_ticket(ticket_id: str, reason: str) -> str:
        """Cancel a ticket that should not have been raised or is no longer needed.

        Distinct from resolve_ticket: cancellation means no work was done and
        the ticket is excluded from SLA reporting.

        Args:
            ticket_id: Ticket reference such as HD-1004.
            reason: Why the ticket is being cancelled. Required.

        Returns:
            JSON text with the cancelled ticket.
        """
        if not reason.strip():
            return err("reason is required when cancelling a ticket.")

        conn = connect()
        try:
            ticket = _fetch_ticket(conn, ticket_id)
            if ticket is None:
                return err(f"No ticket found with id {ticket_id!r}.", ticket_id=ticket_id)
            if ticket["status"] == "resolved":
                return err(
                    f"{ticket['id']} is already resolved; cancelling it would lose the resolution.",
                    ticket_id=ticket["id"],
                )
            conn.execute(
                "UPDATE tickets SET status = 'cancelled', updated_at = ? WHERE id = ?",
                (utcnow(), ticket["id"]),
            )
            _log(conn, ticket["id"], "system", f"Cancelled. Reason: {reason.strip()}")
            updated = _fetch_ticket(conn, ticket["id"])
        finally:
            conn.close()

        return ok(message=f"{updated['id']} cancelled.", ticket=updated)

    @staticmethod
    def queue_summary() -> str:
        """Give a one-shot overview of the whole queue.

        Returns counts by status, by priority and by team, plus the number of
        unassigned and SLA-breached tickets. Useful as a first call when the
        user asks an open-ended question like "how are we doing today".

        Returns:
            JSON text with aggregate counts across the ticket queue.
        """
        conn = connect()
        try:
            by_status = {
                r["status"]: r["n"]
                for r in conn.execute(
                    "SELECT status, COUNT(*) AS n FROM tickets GROUP BY status"
                ).fetchall()
            }
            by_priority = {
                r["priority"]: r["n"]
                for r in conn.execute(
                    f"SELECT priority, COUNT(*) AS n FROM tickets "
                    f"WHERE status IN ({','.join('?' * len(_OPEN_STATUSES))}) GROUP BY priority",
                    _OPEN_STATUSES,
                ).fetchall()
            }
            by_category = {
                r["category"]: r["n"]
                for r in conn.execute(
                    f"SELECT category, COUNT(*) AS n FROM tickets "
                    f"WHERE status IN ({','.join('?' * len(_OPEN_STATUSES))}) GROUP BY category",
                    _OPEN_STATUSES,
                ).fetchall()
            }
            unassigned = conn.execute(
                f"SELECT COUNT(*) AS n FROM tickets "
                f"WHERE (assignee IS NULL OR assignee = '') "
                f"AND status IN ({','.join('?' * len(_OPEN_STATUSES))})",
                _OPEN_STATUSES,
            ).fetchone()["n"]
            rows = conn.execute(
                f"SELECT * FROM tickets WHERE status IN ({','.join('?' * len(_OPEN_STATUSES))})",
                _OPEN_STATUSES,
            ).fetchall()
            total = conn.execute("SELECT COUNT(*) AS n FROM tickets").fetchone()["n"]
        finally:
            conn.close()

        breached = sum(1 for r in rows if _sla_view(dict(r))["state"] == "breached")
        return ok(
            total_tickets=total,
            open_tickets=len(rows),
            unassigned_open=unassigned,
            sla_breached_open=breached,
            by_status=by_status,
            open_by_priority=by_priority,
            open_by_category=by_category,
        )
