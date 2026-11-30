from __future__ import annotations

import pytest

from conftest import TENANT, Builder, h
from worktrace.analytics.activity import query_activity
from worktrace.analytics.common import InvalidQuery, Window, resolve_window
from worktrace.analytics.cycle_time import get_cycle_time
from worktrace.ingest.correlate import correlate

WINDOW = Window(h(-24), h(24 * 30))


def test_jira_lead_time_and_stages_are_exact(con):
    b = Builder(con)
    # A: To Do 2h, In Progress 10h, QA 4h -> Done at 16h
    b.issue("A-1", 0, [(2, "In Progress"), (12, "QA"), (16, "Done")])
    # B: To Do 4h, In Progress 4h, QA 40h -> Done at 48h
    b.issue("A-2", 0, [(4, "In Progress"), (8, "QA"), (48, "Done")])
    # C: still open -> not completed
    b.issue("A-3", 0, [(1, "In Progress")])
    b.flush()

    out = get_cycle_time(con, TENANT, WINDOW, entity="jira_issue")
    (g,) = out["data"]["groups"]
    assert g["completed"] == 2
    lead = g["metrics"]["lead_time"]
    assert lead["min_h"] == 16 and lead["max_h"] == 48 and lead["p50_h"] == 32
    stages = {s["stage"]: s for s in g["stages"]}
    assert stages["QA"]["mean_h"] == 22  # (4 + 40) / 2
    assert g["stages"][0]["stage"] == "QA"  # largest share ranked first
    assert stages["QA"]["share_of_lead_time"] == round(44 / 64, 3)
    assert sum(s["share_of_lead_time"] for s in g["stages"]) == pytest.approx(1.0, abs=0.01)
    assert out["data"]["open_at_window_end"] == 1
    assert out["meta"]["basis"] == "measured"
    assert any("Low sample" in n for n in out["meta"]["notes"])


def test_reopened_issue_uses_final_completion(con):
    b = Builder(con)
    b.issue("R-1", 0, [(2, "In Progress"), (10, "Done"), (30, "In Progress"), (34, "Done")])
    b.flush()
    out = get_cycle_time(con, TENANT, WINDOW, entity="jira_issue")
    (g,) = out["data"]["groups"]
    assert g["metrics"]["lead_time"]["p50_h"] == 34
    stages = {s["stage"]: s["mean_h"] for s in g["stages"]}
    assert stages == {"To Do": 2, "In Progress": 12}  # time sitting in Done is excluded
    assert out["data"]["reopened_before_completion"] == 1


def test_completion_outside_window_is_excluded(con):
    b = Builder(con)
    b.issue("W-1", 0, [(5, "Done")])
    b.flush()
    out = get_cycle_time(con, TENANT, Window(h(10), h(100)), entity="jira_issue")
    assert out["data"]["groups"] == []


def test_pr_metrics_ignore_self_review_and_bots(con):
    b = Builder(con)
    author, reviewer = b.people[0], b.people[1]
    pr = b.w.object("gh:1", "github_pr", "github", "acme/x#1", h(0), title="no key", team="core",
                    attributes={"branch": "feature/x"})
    b.ev("github", "pr_opened", 0, pr, author)
    b.ev("github", "pr_reviewed", 1, pr, author, state="commented")      # self review: ignored
    b.ev("github", "pr_checks_completed", 1, pr, b.bot, conclusion="success")
    b.ev("github", "pr_reviewed", 6, pr, reviewer, state="changes_requested")
    b.ev("github", "pr_reviewed", 9, pr, reviewer, state="approved")
    b.ev("github", "pr_merged", 10, pr, author)
    b.flush()
    out = get_cycle_time(con, TENANT, WINDOW, entity="github_pr", min_group_size=2)
    m = out["data"]["groups"][0]["metrics"]
    assert m["time_to_first_review"]["p50_h"] == 6
    assert m["first_review_to_merge"]["p50_h"] == 4
    assert m["lead_time"]["p50_h"] == 10
    assert out["data"]["avg_change_request_rounds"] == 1
    assert out["data"]["linked_to_issue_ratio"] == 0


def test_correlation_rules(con):
    b = Builder(con)
    b.issue("PAY-7", 0, [])
    b.issue("PAY-8", 0, [])
    for i, (title, branch) in enumerate([("PAY-7: fix", "x"), ("fix", "feature/pay-8-thing"),
                                         ("fix", "feature/thing"), ("NOPE-1 fix", "y")]):
        b.w.object(f"gh:{i}", "github_pr", "github", f"r#{i}", h(1), title=title, team="core",
                   attributes={"branch": branch})
    b.flush()
    result = correlate(con, TENANT)
    assert result["prs_linked"] == 2 and result["prs_total"] == 4
    assert result["links_by_rule"] == {"key_in_title": 1, "key_in_branch": 1}


def test_activity_grouping_and_small_group_suppression(con):
    b = Builder(con, team_size=3)
    oid = b.issue("S-1", 0, [(1, "In Progress"), (2, "QA"), (3, "Done")])  # 3 distinct actors
    lonely = b.w.object("jira:S-2", "jira_issue", "jira", "S-2", h(0), team="core")
    b.ev("jira", "issue_label_added", 5, lonely, b.people[0], label="needs-qa")  # 1 actor only
    b.ev("github", "pr_checks_completed", 5, oid, b.bot)
    b.flush()

    out = query_activity(con, TENANT, WINDOW, group_by=["activity"], min_group_size=2)
    by_activity = {r["activity"]: r for r in out["data"]}
    assert by_activity["issue_status_changed"]["events"] == 3
    assert "issue_label_added" not in by_activity           # single person -> suppressed
    assert "pr_checks_completed" not in by_activity          # bots excluded by default
    assert out["meta"]["suppressed_groups"] >= 1

    with_bots = query_activity(con, TENANT, WINDOW, group_by=["activity"], include_bots=True,
                               min_group_size=2)
    assert any(r["activity"] == "pr_checks_completed" for r in with_bots["data"])  # bot-only rows kept

    total = query_activity(con, TENANT, WINDOW, min_group_size=2)
    assert total["data"][0]["events"] == 5


def test_activity_rejects_unknown_dimension(con):
    with pytest.raises(InvalidQuery):
        query_activity(con, TENANT, WINDOW, group_by=["actor_id"])


def test_resolve_window_validation():
    w = resolve_window(7, end="2026-11-16")
    assert (w.end - w.start).days == 7
    with pytest.raises(InvalidQuery):
        resolve_window(7, start="2026-11-20", end="2026-11-16")
    with pytest.raises(InvalidQuery):
        resolve_window(7, end="not-a-date")
