"""Exported Zendesk triggers: shapes from Zendesk's conditions/actions reference."""

from __future__ import annotations

from datetime import datetime

import httpx

from conftest import TENANT
from test_zendesk import KEY, fake_api
from worktrace.analytics.common import Window
from worktrace.analytics.automation import rank_automation_candidates
from worktrace.analytics.rules import GUARD_PREFIX, zendesk_trigger
from worktrace.ingest.zendesk import ZendeskClient, import_zendesk


def cand(a, a_detail, b, b_detail, condition=None, a_src="zendesk", b_src="zendesk"):
    return {
        "trigger": {"source": a_src, "activity": a, "detail": a_detail},
        "follow_up": {"source": b_src, "activity": b, "detail": b_detail},
        "condition": condition, "cross_tool": a_src != b_src,
        "suggested_rule": "When X, do Y.",
    }


def test_group_to_tag_uses_changed_to_operator_and_real_ids():
    out = zendesk_trigger(cand("ticket_group_changed", {"to": "tech"}, "ticket_tag_added", {"tag": "escalated"}),
                          {"tech": "123"})
    assert out["available"] and out["unresolved"] == []
    t = out["body"]["trigger"]
    assert t["active"] is False
    assert t["conditions"]["all"] == [{"field": "group_id", "operator": "value", "value": "123"}]
    assert t["actions"] == [{"field": "current_tags", "value": "escalated"}]
    assert out["api"]["path"] == "/api/v2/triggers"


def test_unknown_group_becomes_placeholder():
    out = zendesk_trigger(cand("ticket_status_changed", {"to": "open"}, "ticket_group_changed", {"to": "billing"},
                               condition={"has_tag": "billing"}))
    assert out["available"] and out["unresolved"] == ["group id for 'billing'"]
    assert out["body"]["trigger"]["actions"] == [{"field": "group_id", "value": "<GROUP_ID:billing>"}]
    assert {"field": "current_tags", "operator": "includes", "value": "billing"} in out["body"]["trigger"]["conditions"]["all"]


def test_tag_trigger_gets_a_guard_tag_so_it_fires_once():
    out = zendesk_trigger(cand("ticket_tag_added", {"tag": "vip"}, "ticket_priority_changed", {"to": "high"}))
    conds, actions = out["body"]["trigger"]["conditions"]["all"], out["body"]["trigger"]["actions"]
    guard = [c for c in conds if c["operator"] == "not_includes"]
    assert len(guard) == 1 and guard[0]["value"].startswith(GUARD_PREFIX)
    assert {"field": "current_tags", "value": guard[0]["value"]} in actions
    assert {"field": "priority", "value": "high"} in actions


def test_created_trigger_uses_update_type():
    out = zendesk_trigger(cand("ticket_created", None, "ticket_status_changed", {"to": "open"}))
    assert out["body"]["trigger"]["conditions"]["all"][0] == {"field": "update_type", "value": "Create"}


def test_what_a_trigger_cannot_do():
    assert not zendesk_trigger(cand("ticket_group_changed", {"to": "tech"}, "ticket_assigned", None))["available"]
    assert not zendesk_trigger(cand("pr_merged", None, "ticket_status_changed", {"to": "solved"},
                                    a_src="github"))["available"]
    assert not zendesk_trigger(cand("ticket_status_changed", {"to": "weird"}, "ticket_tag_added", {"tag": "x"}))["available"]


def test_import_learns_group_ids_and_candidates_carry_them(con):
    client = ZendeskClient("acme", transport=httpx.MockTransport(fake_api([])), sleep=lambda s: None)
    import_zendesk(con, TENANT, client, KEY, since=datetime(2026, 9, 1))
    refs = dict(con.execute("SELECT name, external_id FROM source_refs WHERE tenant_id = ? AND kind = 'group'",
                            [TENANT]).fetchall())
    assert refs == {"Tier 1": "1", "Billing": "2"}
    ranked = rank_automation_candidates(con, TENANT, Window(datetime(2026, 9, 1), datetime(2026, 11, 1)),
                                        min_occurrences=1, min_group_size=1)
    deploys = [c["deploy"] for c in ranked["data"] if c["deploy"]["available"]]
    assert deploys, ranked["data"]
    for d in deploys:
        assert d["platform"] == "zendesk" and d["unresolved"] == []
        assert "<GROUP_ID" not in str(d["body"])
