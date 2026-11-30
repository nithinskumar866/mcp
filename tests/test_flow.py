from __future__ import annotations

from datetime import timedelta

import duckdb
import pytest

from conftest import T0, TENANT, Builder, h
from worktrace.analytics.common import InvalidQuery, Window
from worktrace.analytics.cycle_time import get_cycle_time
from worktrace.analytics.flow import compare_periods, find_bottlenecks
from worktrace.analytics.stats import mann_whitney_u, percentile, poisson_rate_test

WINDOW = Window(h(-24), h(24 * 30))


# --------------------------------------------------------------------------- stats


def test_percentile_matches_duckdb():
    values = [3.0, 1.0, 10.0, 7.5, 2.25, 8.0]
    for p in (10, 50, 75, 90):
        expected = duckdb.connect().execute(
            f"SELECT quantile_cont(x::DOUBLE, {p / 100}) FROM unnest({values}) t(x)").fetchone()[0]
        assert percentile(values, p) == pytest.approx(expected)


def test_significance_tests_behave():
    same = [float(x) for x in range(20)]
    assert mann_whitney_u(same, same) > 0.9
    assert mann_whitney_u([float(x) for x in range(10)], [float(x) for x in range(100, 110)]) < 0.001
    assert mann_whitney_u([1.0] * 5, [2.0] * 5) is None  # too small
    assert poisson_rate_test(50, 1.0, 50, 1.0) > 0.9
    assert poisson_rate_test(20, 1.0, 80, 1.0) < 0.001


# --------------------------------------------------------------------------- find_bottlenecks


def _flow_fixture(con):
    b = Builder(con)
    # 5 straight-through issues: To Do 2h, In Progress 10h, QA 20h
    for i in range(5):
        b.issue(f"S-{i}", 0, [(2, "In Progress"), (12, "QA"), (32, "Done")])
    # 1 issue bounced back from QA: In Progress 10h, QA 5h, In Progress again 6h, QA 4h
    b.issue("R-1", 0, [(2, "In Progress"), (12, "QA"), (17, "In Progress"), (23, "QA"), (27, "Done")])
    # open item sitting in QA far beyond the completed p90 (20h)
    b.issue("O-1", 0, [(1, "In Progress"), (2, "QA")])
    # open item recently moved to QA
    b.issue("O-2", 24 * 30 - 5, [(24 * 30 - 4, "In Progress"), (24 * 30 - 3, "QA")])
    b.flush()


def test_find_bottlenecks_stages_rework_and_stuck(con):
    _flow_fixture(con)
    out = find_bottlenecks(con, TENANT, WINDOW, entity="jira_issue")
    d = out["data"]
    assert d["completed"] == 6
    lead_total = 5 * 32 + 27
    stages = {s["stage"]: s for s in d["stages"]}
    assert d["summary"]["largest_stage"] == "QA"
    assert stages["QA"]["share_of_lead_time"] == round((5 * 20 + 9) / lead_total, 3)
    assert stages["QA"]["category"] == "indeterminate"
    assert stages["To Do"]["category"] == "new"

    rework = d["rework"]
    assert rework["items_with_rework"] == 1
    assert rework["top_backward_transitions"] == [{"from": "QA", "to": "In Progress", "count": 1}]
    assert rework["rework_share_of_lead_time"] == round((6 + 4) / lead_total, 3)  # repeat visits only

    qa_stuck = next(s for s in d["stuck_work"] if s["stage"] == "QA")
    assert qa_stuck["open_items"] == 2
    assert qa_stuck["baseline_p90_h"] == 20
    assert qa_stuck["over_baseline"] == 1  # O-1 only
    assert d["summary"]["stuck_items"] == 1


def test_pr_stages_partition_lead_time(con):
    b = Builder(con)
    author, reviewer = b.people[0], b.people[1]
    pr = b.w.object("gh:1", "github_pr", "github", "r#1", h(0), title="x", team="core")
    b.ev("github", "pr_opened", 0, pr, author)
    b.ev("github", "pr_reviewed", 5, pr, reviewer, state="changes_requested")
    b.ev("github", "pr_commit_pushed", 7, pr, author)
    b.ev("github", "pr_reviewed", 9, pr, reviewer, state="approved")
    b.ev("github", "pr_merged", 12, pr, author)
    b.ev("github", "pr_opened", 1, b.w.object("gh:2", "github_pr", "github", "r#2", h(1), team="core"),
         b.people[2])  # open, unreviewed
    b.flush()
    out = find_bottlenecks(con, TENANT, WINDOW, entity="github_pr", min_group_size=2)
    stages = {s["stage"]: s["p50_h"] for s in out["data"]["stages"]}
    assert stages == {"waiting_for_first_review": 5, "in_review": 4, "approved_to_merge": 3}
    assert sum(stages.values()) == out["data"]["lead_time"]["p50_h"] == 12
    assert out["data"]["rework"]["items_with_rework"] == 1
    assert out["data"]["rework"]["rework_share_of_lead_time"] == round(4 / 12, 3)  # 5h -> 9h
    assert out["data"]["stuck_work"][0]["stage"] == "waiting_for_first_review"

    cycle = get_cycle_time(con, TENANT, WINDOW, entity="github_pr", min_group_size=2)
    assert {s["stage"] for s in cycle["data"]["groups"][0]["stages"]} == set(stages)


def test_small_scope_is_withheld(con):
    b = Builder(con, team_size=2)
    b.issue("P-1", 0, [(1, "In Progress"), (3, "Done")])
    b.flush()
    out = find_bottlenecks(con, TENANT, WINDOW, entity="jira_issue", teams=["core"])
    assert out["data"] is None and out["meta"]["suppressed_groups"] == 1
    out = get_cycle_time(con, TENANT, WINDOW, entity="jira_issue", teams=["core"])
    assert out["data"] is None


# --------------------------------------------------------------------------- compare_periods

BASE = Window(T0, T0 + timedelta(days=14))
COMP = Window(T0 + timedelta(days=14), T0 + timedelta(days=28))


def _two_periods(con, base_lead_h: float, comp_lead_h: float, n_base=12, n_comp=12, comp_rework=0):
    b = Builder(con)
    for i in range(n_base):
        start = 6 * i
        b.issue(f"B-{i}", start, [(start + 1, "In Progress"), (start + 2, "QA"), (start + base_lead_h, "Done")])
    for i in range(n_comp):
        start = 24 * 14 + 6 * i
        if i < comp_rework:
            b.issue(f"C-{i}", start, [(start + 1, "In Progress"), (start + 2, "QA"),
                                      (start + 3, "In Progress"), (start + 4, "QA"), (start + comp_lead_h, "Done")])
        else:
            b.issue(f"C-{i}", start, [(start + 1, "In Progress"), (start + 2, "QA"), (start + comp_lead_h, "Done")])
    b.flush()


def test_compare_detects_real_improvement(con):
    _two_periods(con, base_lead_h=50, comp_lead_h=10)
    out = compare_periods(con, TENANT, BASE, COMP, entity="jira_issue", metric="lead_time")
    d = out["data"]
    assert d["baseline"]["p50_h"] == 50 and d["comparison"]["p50_h"] == 10
    assert d["change"]["p50_h"] == -40 and d["change"]["p50_pct"] == -80
    assert d["direction"] == "decreased" and d["significant"] is True
    assert out["meta"]["baseline_window"]["start"] == BASE.start.isoformat()


def test_compare_no_change_is_not_significant(con):
    _two_periods(con, base_lead_h=20, comp_lead_h=20)
    d = compare_periods(con, TENANT, BASE, COMP, entity="jira_issue", metric="lead_time")["data"]
    assert d["direction"] == "unchanged" and d["significant"] is False


def test_compare_throughput_rework_and_volume_note(con):
    _two_periods(con, 20, 20, n_base=10, n_comp=30, comp_rework=15)
    out = compare_periods(con, TENANT, BASE, COMP, entity="jira_issue", metric="throughput")
    assert out["data"]["change"]["rate_ratio"] == 3.0 and out["data"]["significant"] is True

    out = compare_periods(con, TENANT, BASE, COMP, entity="jira_issue", metric="rework_rate")
    assert out["data"]["baseline"]["rate"] == 0 and out["data"]["comparison"]["rate"] == 0.5
    assert out["data"]["change"]["rate_pp"] == 50.0
    assert any("volume per week changed" in n for n in out["meta"]["notes"])

    out = compare_periods(con, TENANT, BASE, COMP, entity="jira_issue", metric="stage_time", stage="QA")
    assert out["data"]["baseline"]["n"] == 10 and out["data"]["comparison"]["n"] == 30


def test_compare_validation(con):
    with pytest.raises(InvalidQuery, match="overlap"):
        compare_periods(con, TENANT, BASE, Window(BASE.start + timedelta(days=1), COMP.end),
                        entity="jira_issue", metric="lead_time")
    with pytest.raises(InvalidQuery, match="requires `stage`"):
        compare_periods(con, TENANT, BASE, COMP, entity="jira_issue", metric="stage_time")
    with pytest.raises(InvalidQuery, match="only defined for entity github_pr"):
        compare_periods(con, TENANT, BASE, COMP, entity="jira_issue", metric="time_to_first_review")
