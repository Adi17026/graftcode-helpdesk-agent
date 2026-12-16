"""Business-logic tests for the Gateway-hosted backend.

These call HelpdeskService's static methods directly -- no Gateway, no MCP, no
agent -- so a failure here is a backend bug and nothing else. Each test gets a
fresh SQLite file via the HELPDESK_DB_PATH override.
"""

from __future__ import annotations

import importlib
import json
import sys

import pytest


@pytest.fixture()
def svc(tmp_path, monkeypatch):
    monkeypatch.setenv("HELPDESK_DB_PATH", str(tmp_path / "test.db"))
    for name in ("store", "helpdesk_service"):
        sys.modules.pop(name, None)
    module = importlib.import_module("helpdesk_service")
    return module.HelpdeskService


def j(payload: str) -> dict:
    return json.loads(payload)


# ------------------------------------------------------------------ seeding


def test_fresh_database_is_seeded(svc):
    summary = j(svc.queue_summary())
    assert summary["ok"] is True
    assert summary["total_tickets"] == 8
    assert summary["open_tickets"] == 7


def test_every_public_method_is_a_static_method(svc):
    """Gateway exposes static methods; an instance method would silently vanish."""
    public = [n for n in vars(svc) if not n.startswith("_") and callable(getattr(svc, n))]
    assert len(public) >= 5, "PS11 asks for at least 4-5 business operations"
    for name in public:
        assert isinstance(vars(svc)[name], staticmethod), f"{name} must be a @staticmethod"


def test_every_public_method_is_fully_annotated(svc):
    """Gateway marks methods with unannotated parameters as unsupported."""
    import inspect
    import typing

    for name, member in vars(svc).items():
        if name.startswith("_") or not isinstance(member, staticmethod):
            continue
        func = member.__func__
        hints = typing.get_type_hints(func)
        assert "return" in hints, f"{name} is missing a return annotation"
        assert hints["return"] is str, f"{name} must return str (JSON text), got {hints['return']}"
        for param in inspect.signature(func).parameters:
            assert param in hints, f"{name}({param}) is missing a type annotation"
            assert hints[param] in (str, int, float, bool), (
                f"{name}({param}) should be a primitive for a flat MCP schema, "
                f"got {hints[param]}"
            )
        assert inspect.getdoc(func), f"{name} needs a docstring -- it becomes the tool description"


# -------------------------------------------------------------------- reads


def test_search_filters_combine(svc):
    urgent = j(svc.search_tickets(priority="urgent"))
    assert urgent["count"] == 2
    assert {t["id"] for t in urgent["tickets"]} == {"HD-1002", "HD-1007"}

    network = j(svc.search_tickets(category="network", status="open"))
    assert all(t["category"] == "network" and t["status"] == "open" for t in network["tickets"])

    empty = j(svc.search_tickets(requester="Nobody At All"))
    assert empty["count"] == 0


def test_search_orders_urgent_first(svc):
    ranks = {"urgent": 0, "high": 1, "medium": 2, "low": 3}
    found = [ranks[t["priority"]] for t in j(svc.search_tickets(limit=100))["tickets"]]
    assert found == sorted(found)


def test_unassigned_only_excludes_closed_tickets(svc):
    svc.resolve_ticket("HD-1004", "Monitor issued from stock.")
    ids = {t["id"] for t in j(svc.search_tickets(unassigned_only=True))["tickets"]}
    assert "HD-1004" not in ids


def test_get_ticket_includes_history_and_sla(svc):
    ticket = j(svc.get_ticket("hd-1001"))["ticket"]
    assert ticket["id"] == "HD-1001"
    assert len(ticket["comments"]) == 2
    assert ticket["sla"]["state"] in ("on_track", "at_risk", "breached")


def test_get_ticket_unknown_id_returns_error_not_exception(svc):
    result = j(svc.get_ticket("HD-404"))
    assert result["ok"] is False
    assert "HD-404" in result["error"]


def test_sla_breaches_are_detected(svc):
    breaches = j(svc.get_sla_breaches())
    assert breaches["breached_count"] >= 1
    assert all(t["hours_overdue"] > 0 for t in breaches["breached"])
    # HD-1001 is high priority (8h target) seeded 30h old.
    assert "HD-1001" in {t["id"] for t in breaches["breached"]}


def test_agent_availability_reports_live_load(svc):
    agents = j(svc.check_agent_availability(team="network"))["agents"]
    by_name = {a["name"]: a for a in agents}
    assert by_name["Priya Nair"]["open_tickets"] == 1  # HD-1001
    assert by_name["Arjun Mehta"]["open_tickets"] == 0
    assert agents[0]["spare_capacity"] >= agents[-1]["spare_capacity"]


def test_availability_excludes_unavailable_agents_by_default(svc):
    names = {a["name"] for a in j(svc.check_agent_availability())["agents"]}
    assert "Daniel Okoro" not in names  # on leave
    assert "Chen Wei" not in names  # busy
    all_names = {a["name"] for a in j(svc.check_agent_availability(available_only=False))["agents"]}
    assert "Daniel Okoro" in all_names


def test_skill_filter(svc):
    vpn = j(svc.check_agent_availability(skill="vpn"))["agents"]
    assert {a["name"] for a in vpn} == {"Priya Nair", "Arjun Mehta"}


# ------------------------------------------------------------------- writes


def test_create_ticket_allocates_sequential_ids(svc):
    first = j(svc.create_ticket(requester="A Person", subject="One"))
    second = j(svc.create_ticket(requester="A Person", subject="Two"))
    assert first["ticket"]["id"] == "HD-1009"
    assert second["ticket"]["id"] == "HD-1010"
    assert first["ticket"]["status"] == "open"
    assert first["ticket"]["assignee"] is None


def test_create_ticket_validates_input(svc):
    assert j(svc.create_ticket(requester="", subject="x"))["ok"] is False
    assert j(svc.create_ticket(requester="x", subject=""))["ok"] is False
    bad = j(svc.create_ticket(requester="x", subject="y", priority="catastrophic"))
    assert bad["ok"] is False and "priority" in bad["error"]


def test_auto_assign_picks_the_most_free_matching_engineer(svc):
    created = j(svc.create_ticket(requester="X", subject="VPN down", category="network"))
    result = j(svc.assign_ticket(created["ticket"]["id"]))
    assert result["ok"] is True
    assert result["auto_selected"] is True
    assert result["assigned_to"] == "Arjun Mehta"  # 0 open vs Priya's 1
    assert result["team"] == "network"
    assert result["ticket"]["status"] == "in_progress"


def test_assign_refuses_unavailable_engineer_and_names_alternatives(svc):
    result = j(svc.assign_ticket("HD-1003", "Daniel Okoro"))
    assert result["ok"] is False
    assert "on_leave" in result["error"]
    assert "Sana Qureshi" in result["available_on_same_team"]


def test_assign_refuses_unknown_engineer_and_lists_known_ones(svc):
    result = j(svc.assign_ticket("HD-1003", "Nobody Here"))
    assert result["ok"] is False
    assert "Priya Nair" in result["known_agents"]


def test_assign_refuses_closed_ticket(svc):
    svc.resolve_ticket("HD-1007", "AP replaced.")
    assert j(svc.assign_ticket("HD-1007", "Priya Nair"))["ok"] is False


def test_assign_respects_capacity(svc):
    for n in range(6):  # Priya's max_open is 6, and HD-1001 already counts
        created = j(svc.create_ticket(requester="X", subject=f"load {n}", category="network"))
        svc.assign_ticket(created["ticket"]["id"], "Priya Nair")
    result = j(svc.create_ticket(requester="X", subject="one too many", category="network"))
    at_capacity = j(svc.assign_ticket(result["ticket"]["id"], "Priya Nair"))
    assert at_capacity["ok"] is False
    assert "capacity" in at_capacity["error"]


def test_escalation_cannot_lower_priority(svc):
    result = j(svc.escalate_ticket("HD-1002", "test", "low"))
    assert result["ok"] is False
    assert "cannot lower priority" in result["error"]


def test_escalation_raises_priority_and_counts(svc):
    result = j(svc.escalate_ticket("HD-1003", "Audit on Thursday is blocked"))
    assert result["ok"] is True
    assert result["previous_priority"] == "high"
    assert result["ticket"]["priority"] == "urgent"
    assert result["escalation_count"] == 1
    again = j(svc.escalate_ticket("HD-1003", "Still nothing"))
    assert again["escalation_count"] == 2


def test_escalation_requires_a_reason(svc):
    assert j(svc.escalate_ticket("HD-1003", "   "))["ok"] is False


def test_update_validates_and_reports_changes(svc):
    result = j(svc.update_ticket("HD-1004", status="in_progress", priority="medium"))
    assert result["ok"] is True
    assert "status -> in_progress" in result["changed"]
    assert "priority -> medium" in result["changed"]
    assert j(svc.update_ticket("HD-1004", status="frozen"))["ok"] is False
    assert j(svc.update_ticket("HD-1004"))["ok"] is False


def test_comments_append_in_order(svc):
    svc.add_comment("HD-1002", "Fatima Sheikh", "Still locked out.")
    svc.add_comment("HD-1002", "Ritika Sharma", "Clearing the stale SSO session.")
    comments = j(svc.get_ticket("HD-1002"))["ticket"]["comments"]
    assert [c["author"] for c in comments[-2:]] == ["Fatima Sheikh", "Ritika Sharma"]
    assert j(svc.add_comment("HD-1002", "", "x"))["ok"] is False


def test_resolve_records_resolution_and_sla_outcome(svc):
    result = j(svc.resolve_ticket("HD-1001", "Rebuilt the IKE profile on the Mumbai gateway."))
    assert result["ok"] is True
    assert result["met_sla"] is False  # 30h old against an 8h target
    assert result["hours_open"] > 8
    assert result["ticket"]["status"] == "resolved"
    assert result["ticket"]["resolution"].startswith("Rebuilt")
    assert j(svc.resolve_ticket("HD-1001", "again"))["ok"] is False


def test_resolve_requires_resolution_text(svc):
    assert j(svc.resolve_ticket("HD-1001", ""))["ok"] is False


def test_cancel_excludes_ticket_from_the_open_queue(svc):
    before = j(svc.queue_summary())["open_tickets"]
    assert j(svc.cancel_ticket("HD-1004", "Bought directly by the team."))["ok"] is True
    assert j(svc.queue_summary())["open_tickets"] == before - 1
    assert j(svc.cancel_ticket("HD-1004", ""))["ok"] is False


def test_cancel_refuses_a_resolved_ticket(svc):
    svc.resolve_ticket("HD-1002", "Cleared the stale SSO session.")
    assert j(svc.cancel_ticket("HD-1002", "oops"))["ok"] is False


# ------------------------------------------------------------- persistence


def test_state_persists_across_calls(svc):
    created = j(svc.create_ticket(requester="Persist Test", subject="Still here?"))
    ticket_id = created["ticket"]["id"]
    svc.escalate_ticket(ticket_id, "needs attention")
    svc.add_comment(ticket_id, "Someone", "a note")

    reread = j(svc.get_ticket(ticket_id))["ticket"]
    assert reread["priority"] == "urgent"
    assert reread["escalation_count"] == 1
    assert any(c["body"] == "a note" for c in reread["comments"])


def test_a_full_lifecycle_chain(svc):
    """The exact sequence an agent walks for 'raise it and staff it'."""
    created = j(
        svc.create_ticket(
            requester="Raj Malhotra",
            subject="VPN drops after authentication",
            description="Tunnel establishes then dies within seconds.",
            category="network",
            priority="high",
            department="finance",
        )
    )
    ticket_id = created["ticket"]["id"]

    free = j(svc.check_agent_availability(team="network", skill="vpn"))["agents"]
    assert free and free[0]["has_capacity"]

    assigned = j(svc.assign_ticket(ticket_id, free[0]["name"], note="Reported by phone."))
    assert assigned["assigned_to"] == free[0]["name"]

    svc.add_comment(ticket_id, free[0]["name"], "Reproduced on the Mumbai gateway.")
    resolved = j(svc.resolve_ticket(ticket_id, "Rebuilt the IKE profile; tunnel stable for 24h."))

    assert resolved["ok"] is True
    assert resolved["met_sla"] is True
    final = j(svc.get_ticket(ticket_id))["ticket"]
    assert final["status"] == "resolved"
    assert len(final["comments"]) >= 4
