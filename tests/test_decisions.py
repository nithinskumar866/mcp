"""Decision tracking: record a decision, then measure it against a known synthetic change."""

from __future__ import annotations

from datetime import datetime

import duckdb
import pytest
from mcp import Client

from worktrace.analytics.common import InvalidQuery, Window
from worktrace.analytics.decisions import check_decision, list_decisions, record_decision
from worktrace.analytics.repetition import count_pattern, find_repetition, parse_pattern
from worktrace.config import load_settings
from worktrace.db import connect
from worktrace.ingest.synthetic_support import SupportConfig, generate_support
from worktrace.privacy import scrub_text
from worktrace.server import build_server

from conftest import TENANT as T1
from conftest import Builder

END = datetime(2026, 11, 16)
CHANGE = datetime(2026, 10, 17)
TENANT = "demo-support"
KEY = b"test-key"
ESCALATED = "ticket_group_changed[to=tech] -> ticket_tag_added[tag=escalated]"
LATER = datetime(2026, 12, 1)


def _db(tmp_path_factory, name: str, **changes) -> str:
    path = tmp_path_factory.mktemp(name) / "d.duckdb"
    con = connect(path)
    generate_support(con, SupportConfig(days=90, seed=3, end=END, tenant_id=TENANT, **changes), KEY)
    con.close()
    return path


@pytest.fixture(scope="module")
def changed(tmp_path_factory):
    """From CHANGE on, a trigger adds the escalated tag and tech's queue is faster (ground truth)."""
    return _db(tmp_path_factory, "changed", escalation_trigger_from=CHANGE, tech_queue_fix_from=CHANGE)


@pytest.fixture(scope="module")
def unchanged(tmp_path_factory):
    return _db(tmp_path_factory, "unchanged")


def _record(con, **kw):
    args = {"title": "Trigger adds tag escalated when moved to tech", "entity": "support_ticket",
            "decided_on": "2026-10-17", "teams": ["tech"], "pattern": ESCALATED,
            "now": datetime(2026, 10, 17, 12)}
    args.update(kw)
    return record_decision(con, TENANT, **args)["data"]


def test_scrub_removes_secrets_and_contact_details():
    text, found = scrub_text("ask bob@acme.com, token=abc123 see https://x.io/a?key=zz ghp_" + "a" * 30)
    assert "bob@acme.com" not in text and "abc123" not in text and "key=zz" not in text and "ghp_" not in text
    assert {"email", "credential", "url_query", "github_token"} <= set(found)
    clean = "Split tech into two queues; median was 66h? yes"
    assert scrub_text(clean) == (clean, [])


def test_parse_pattern_accepts_find_repetition_labels_only():
    assert parse_pattern(ESCALATED) == (("ticket_group_changed", "tech"), None, ("ticket_tag_added", "escalated"))
    cond = "ticket_status_changed[to=open] (when tagged billing) -> ticket_group_changed[to=billing]"
    assert parse_pattern(cond)[1] == "billing"
    assert parse_pattern("pr_merged -> issue_status_changed[to=QA]")[0] == ("pr_merged", None)
    for bad in ("moved to tech then tag", "ticket_group_changed[tag=x] -> ticket_tag_added[tag=y]"):
        with pytest.raises(InvalidQuery):
            parse_pattern(bad)


def test_count_pattern_agrees_with_find_repetition(unchanged):
    con = connect(unchanged, read_only=True)
    w = Window(datetime(2026, 10, 1), END)
    found = {p["pattern"]: p for p in find_repetition(con, TENANT, w)["data"]}
    counted = count_pattern(con, TENANT, w, ESCALATED)
    assert counted["manual"] == found[ESCALATED]["occurrences"]
    assert counted["automated"] == 0
    assert counted["follow_up_rate"] == found[ESCALATED]["consistency"]
    con.close()


def test_automation_and_faster_queue_are_detected(changed):
    con = connect(changed)
    d = _record(con)
    result = check_decision(con, TENANT, decision_id=d["decision_id"], now=LATER)
    data = result["data"]
    assert data["verdict"] == "improved"
    assert data["windows"]["days_each"] == 30
    lead = next(c for c in data["checks"] if c["metric"] == "lead_time")
    assert lead["outcome"] == "improved" and lead["change"]["p50_pct"] < -25
    step = data["manual_step"]
    assert step["outcome"] == "improved"
    assert step["before"]["manual"] > 100 and step["before"]["automated"] == 0
    assert step["after"]["manual"] == 0 and step["after"]["automated_share"] == 1.0
    assert any("not why" in n for n in result["meta"]["notes"])
    con.close()


def test_no_change_gives_no_false_improvement(unchanged):
    con = connect(unchanged)
    d = _record(con, title="Placebo")
    data = check_decision(con, TENANT, decision_id=d["decision_id"], now=LATER)["data"]
    assert data["verdict"] == "no measurable change"
    assert data["manual_step"]["outcome"] == "no significant change"
    con.close()


def test_too_early_and_overlapping_decisions(changed, tmp_path):
    con = connect(changed)
    early = _record(con, decided_on="2026-11-12", title="Very recent")
    assert check_decision(con, TENANT, decision_id=early["decision_id"], now=LATER)["data"]["verdict"] == "too early"

    a = _record(con, title="A")
    _record(con, decided_on="2026-10-25", title="B, inside A's after-window", pattern=None)
    data = check_decision(con, TENANT, decision_id=a["decision_id"], now=LATER)["data"]
    assert "B, inside A's after-window" in [o["title"] for o in data["other_decisions_in_windows"]]

    listed = list_decisions(con, TENANT, now=LATER)["data"]
    assert [r["decided_on"][:10] for r in listed] == sorted((r["decided_on"][:10] for r in listed), reverse=True)
    assert all(r["review_due"] for r in listed if r["decided_on"].startswith("2026-10-17"))
    con.close()


def test_record_validates_and_scrubs(unchanged):
    con = connect(unchanged)
    d = _record(con, title="Route billing, ping ops@acme.com", rationale="password: hunter2")
    assert "ops@acme.com" not in d["title"] and "hunter2" not in d["rationale"]
    for bad in ({"metrics": ["time_to_first_review"]}, {"metrics": ["stage_time"]},
                {"pattern": "not a pattern"}, {"entity": "slack_message"}, {"title": "   "},
                {"review_after_days": 3}):
        with pytest.raises(InvalidQuery):
            _record(con, **bad)
    with pytest.raises(InvalidQuery):
        check_decision(con, TENANT, decision_id="d_missing", now=LATER)
    con.close()


def test_manual_count_withheld_when_few_people(con):
    b = Builder(con, team_size=3)
    for i in range(12):
        oid = b.issue(f"P-{i}", i * 10, [(i * 10 + 1, "QA")])
        # only two people ever add the label by hand
        b.ev("jira", "issue_label_added", i * 10 + 1.1, oid, b.people[1 + i % 2], label="needs-qa")
    b.flush()
    counted = count_pattern(con, T1, Window(datetime(2026, 9, 1), datetime(2026, 12, 1)),
                            "issue_status_changed[to=QA] -> issue_label_added[label=needs-qa]")
    assert counted["manual"] is None and counted["manual_withheld"] is True


@pytest.mark.anyio
async def test_decisions_over_mcp(changed, tmp_path):
    server = build_server(load_settings(db_path=changed, tenant_id=TENANT, pseudonym_key=KEY))
    async with Client(server) as client:
        rec = await client.call_tool("record_decision", {
            "title": "Trigger adds tag escalated", "entity": "support_ticket", "decided_on": "2026-10-17",
            "teams": ["tech"], "pattern": ESCALATED})
        assert not rec.is_error
        decision_id = rec.structured_content["data"]["decision_id"]

        listed = await client.call_tool("list_decisions", {})
        assert decision_id in [d["decision_id"] for d in listed.structured_content["data"]]

        checked = await client.call_tool("check_decision", {"decision_id": decision_id})
        assert checked.structured_content["data"]["verdict"] == "improved"

        bad = await client.call_tool("check_decision", {"decision_id": "d_nope"})
        assert bad.is_error

        gone = await client.call_tool("delete_decision", {"decision_id": decision_id})
        assert gone.structured_content["data"]["deleted"] == decision_id

        prompt = await client.get_prompt("decision_review", {})
        assert "check_decision" in prompt.messages[0].content.text


def test_old_database_gets_decisions_table(tmp_path):
    path = tmp_path / "old.duckdb"
    raw = duckdb.connect(str(path))
    raw.execute("CREATE TABLE events (tenant_id VARCHAR)")  # a database from before decisions existed
    raw.close()
    con = connect(path, read_only=True)
    assert con.execute("SELECT COUNT(*) FROM decisions").fetchone()[0] == 0
    assert list_decisions(con, "nobody")["data"] == []  # empty log is a normal state, not an error
    con.close()
