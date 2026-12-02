"""End-to-end: synthetic ground truth -> analytics -> MCP protocol."""

from __future__ import annotations

from datetime import datetime

import pytest
from mcp import Client

from worktrace.analytics.common import Window
from worktrace.analytics.cycle_time import get_cycle_time
from worktrace.config import load_settings
from worktrace.db import connect
from worktrace.ingest.synthetic import SynthConfig, generate
from worktrace.server import build_server

END = datetime(2026, 11, 16)
KEY = b"test-key"


@pytest.fixture(scope="module")
def seeded_db(tmp_path_factory):
    path = tmp_path_factory.mktemp("synth") / "wt.duckdb"
    con = connect(path)
    summary = generate(con, SynthConfig(days=90, seed=7, end=END, tenant_id="demo"), KEY)
    con.close()
    return path, summary


def test_synthetic_is_deterministic(tmp_path, seeded_db):
    _, first = seeded_db
    con = connect(tmp_path / "again.duckdb")
    second = generate(con, SynthConfig(days=90, seed=7, end=END, tenant_id="demo"), KEY)
    con.close()
    assert first == second


def test_injected_bottlenecks_are_recovered(seeded_db):
    path, _ = seeded_db
    con = connect(path, read_only=True)
    out = get_cycle_time(con, "demo", Window(datetime(2026, 9, 1), END), entity="jira_issue",
                         group_by_team=True)
    top_stage = {g["team"]: g["stages"][0]["stage"] for g in out["data"]["groups"]}
    assert top_stage["payments"] == "QA"
    assert top_stage["mobile"] == "In Review"

    prs = get_cycle_time(con, "demo", Window(datetime(2026, 9, 1), END), entity="github_pr",
                         group_by_team=True)
    first_review = {g["team"]: g["metrics"]["time_to_first_review"]["p50_h"] for g in prs["data"]["groups"]}
    assert first_review["mobile"] > 3 * first_review["platform"]
    con.close()


def test_no_raw_identities_stored(seeded_db):
    path, _ = seeded_db
    con = connect(path, read_only=True)
    ids = [r[0] for r in con.execute("SELECT actor_id FROM actors").fetchall()]
    con.close()
    assert ids and all(i.startswith("a_") and "eng" not in i and "bot" not in i for i in ids)


@pytest.mark.anyio
async def test_mcp_protocol_surface(seeded_db):
    path, _ = seeded_db
    server = build_server(load_settings(db_path=path, tenant_id="demo", pseudonym_key=KEY))
    async with Client(server) as client:
        tools = {t.name: t for t in (await client.list_tools()).tools}
        writers = {"record_decision", "delete_decision"}
        assert set(tools) == {"query_activity", "get_cycle_time", "find_bottlenecks", "compare_periods",
                              "find_repetition", "rank_automation_candidates",
                              "list_decisions", "check_decision"} | writers
        # every analysis tool is read-only; only the decision log can be written to
        assert all(t.annotations.read_only_hint for n, t in tools.items() if n not in writers)
        assert not any(tools[n].annotations.read_only_hint for n in writers)
        assert tools["delete_decision"].annotations.destructive_hint

        ok = await client.call_tool("query_activity",
                                    {"days": 14, "end": "2026-11-16", "group_by": ["team", "week"]})
        assert not ok.is_error
        assert {"team", "week", "events", "objects"} <= set(ok.structured_content["data"][0])

        person = await client.call_tool("query_activity", {"group_by": ["actor"]})
        assert person.is_error

        bad = await client.call_tool("get_cycle_time",
                                     {"entity": "jira_issue", "start": "2026-12-01", "end": "2026-11-01"})
        assert bad.is_error and "start must be before end" in bad.content[0].text

        fb = await client.call_tool("find_bottlenecks", {"entity": "jira_issue", "end": "2026-11-16",
                                                         "teams": ["payments"]})
        assert fb.structured_content["data"]["summary"]["largest_stage"] == "QA"

        cmp_ = await client.call_tool("compare_periods", {"entity": "github_pr", "metric": "lead_time",
                                                          "end": "2026-11-16", "days": 30})
        meta = cmp_.structured_content["meta"]
        assert meta["baseline_window"]["end"] == meta["comparison_window"]["start"]

        partial = await client.call_tool("compare_periods", {"entity": "jira_issue", "metric": "lead_time",
                                                             "baseline_start": "2026-09-01"})
        assert partial.is_error and "all four" in partial.content[0].text

        rep = await client.call_tool("find_repetition", {"end": "2026-11-16", "days": 90})
        top = rep.structured_content["data"][0]
        assert top["pattern"] == "issue_status_changed[to=QA] -> issue_label_added[label=needs-qa]"
        assert top["consistency"] == 1.0

        ranked = await client.call_tool("rank_automation_candidates",
                                        {"end": "2026-11-16", "days": 90, "minutes_per_step": 1.5})
        best = ranked.structured_content["data"][0]
        assert "needs-qa" in best["suggested_rule"] and best["estimate"]["basis"] == "estimate"

        sources = await client.read_resource("worktrace://sources")
        assert '"coverage"' in sources.contents[0].text
        metrics = await client.read_resource("worktrace://metrics")
        assert "time_to_first_review" in metrics.contents[0].text

        prompt = await client.get_prompt("delivery_flow_review", {"team": "payments"})
        assert "payments" in prompt.messages[0].content.text


@pytest.mark.anyio
async def test_missing_database_is_a_clean_tool_error(tmp_path):
    server = build_server(load_settings(db_path=tmp_path / "missing.duckdb"))
    async with Client(server) as client:
        r = await client.call_tool("get_cycle_time", {"entity": "github_pr"})
        assert r.is_error and "worktrace seed" in r.content[0].text
