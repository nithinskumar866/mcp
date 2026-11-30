"""Support domain: synthetic helpdesk ground truth -> analytics -> MCP protocol."""

from __future__ import annotations

from datetime import datetime

import pytest
from mcp import Client

from worktrace.analytics.common import Window
from worktrace.analytics.cycle_time import get_cycle_time
from worktrace.analytics.flow import find_bottlenecks
from worktrace.analytics.repetition import find_repetition
from worktrace.config import load_settings
from worktrace.db import connect
from worktrace.ingest.synthetic_support import SupportConfig, generate_support
from worktrace.server import build_server

END = datetime(2026, 11, 16)
WINDOW = Window(datetime(2026, 9, 16), END)
TENANT = "demo-support"
KEY = b"test-key"


@pytest.fixture(scope="module")
def db(tmp_path_factory):
    path = tmp_path_factory.mktemp("support") / "s.duckdb"
    con = connect(path)
    generate_support(con, SupportConfig(days=90, seed=3, end=END, tenant_id=TENANT), KEY)
    con.close()
    con = connect(path, read_only=True)
    yield path, con
    con.close()


def test_team_controlled_bottleneck_is_tech_queue_not_customer_wait(db):
    _, con = db
    tech = find_bottlenecks(con, TENANT, WINDOW, entity="support_ticket", teams=["tech"])["data"]
    assert tech["summary"]["largest_stage_team_controlled"] == "open"
    assert tech["summary"]["largest_stage_share"] > 0.5
    stages = {s["stage"]: s["category"] for s in tech["stages"]}
    assert stages["pending"] == "waiting" and stages["hold"] == "waiting"
    # customer replies (pending -> open) are normal flow, not rework
    backward = tech["rework"]["top_backward_transitions"]
    assert all(t["from"] not in ("pending", "hold") for t in backward)
    # rework for tickets = reopens and bounce-backs to a group that already had the ticket
    assert {"from": "solved", "to": "open"} in [{k: t[k] for k in ("from", "to")} for t in backward]
    assert any(t["from"].startswith("group ") for t in backward)

    ct = get_cycle_time(con, TENANT, WINDOW, entity="support_ticket", group_by_team=True)["data"]
    lead = {g["team"]: g["metrics"]["lead_time"]["p50_h"] for g in ct["groups"]}
    assert lead["tech"] > 3 * lead["tier1"]
    first = {g["team"]: g["metrics"]["time_to_first_response"]["p50_h"] for g in ct["groups"]}
    assert first["billing"] > first["tier1"]  # manual routing delays billing's first response
    assert 0 < ct["bounced_back_ratio"] < 0.2


def test_planted_manual_steps_are_found(db):
    _, con = db
    found = {p["pattern"]: p for p in find_repetition(con, TENANT, WINDOW)["data"]}
    tag = found["ticket_group_changed[to=tech] -> ticket_tag_added[tag=escalated]"]
    assert tag["consistency"] > 0.8 and tag["follow_up_coverage"] == 1.0 and tag["gap_minutes"]["p50"] < 3
    route = found["ticket_status_changed[to=open] (when tagged billing) -> ticket_group_changed[to=billing]"]
    assert route["condition"] == {"has_tag": "billing"} and route["follow_up_coverage"] == 1.0
    # nothing done by the customer or the auto-close trigger is reported as manual work
    assert not any("closed" in p or "ticket_replied" in p.split(" -> ")[1] for p in found)


@pytest.mark.anyio
async def test_support_over_mcp(db):
    path, _ = db
    server = build_server(load_settings(db_path=path, tenant_id=TENANT, pseudonym_key=KEY))
    async with Client(server) as client:
        ranked = await client.call_tool("rank_automation_candidates", {"end": "2026-11-16", "days": 60})
        rules = [c["suggested_rule"] for c in ranked.structured_content["data"]]
        assert "When a ticket is moved to group tech, add tag 'escalated' to the ticket." in rules
        assert ("When a ticket's status changes to open and it has tag 'billing', "
                "move the ticket to group billing.") in rules
        assert all(c["estimate"] is None for c in ranked.structured_content["data"])

        cycle = await client.call_tool("get_cycle_time", {"entity": "support_ticket", "end": "2026-11-16"})
        assert not cycle.is_error
        prompt = await client.get_prompt("support_operations_review", {"team": "tech"})
        assert "largest_stage_team_controlled" in prompt.messages[0].content.text
