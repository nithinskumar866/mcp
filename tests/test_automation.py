from __future__ import annotations

import pytest

from conftest import TENANT, Builder, h
from worktrace.analytics.automation import rank_automation_candidates
from worktrace.analytics.common import InvalidQuery, Window
from worktrace.ingest.correlate import correlate

WINDOW = Window(h(0), h(24 * 7))  # exactly one week
MIN = 1 / 60


def _fixture(con, label_consistency_skip=0):
    """14 work items in one week: PR merged -> ticket to QA -> needs-qa label; plus review rounds."""
    b = Builder(con)
    for i in range(14):
        s = 10 * i
        issue = b.issue(f"CORE-{i}", s, [(s + 1, "In Progress")], actor_cycle=False)
        pr = b.w.object(f"gh:{i}", "github_pr", "github", f"r#{i}", h(s + 2), title=f"CORE-{i}: x", team="core")
        dev, rev = b.people[i % 3], b.people[(i + 1) % 3]
        b.ev("github", "pr_opened", s + 2, pr, dev)
        b.ev("github", "pr_commit_pushed", s + 3, pr, dev)
        b.ev("github", "pr_reviewed", s + 3 + 5 * MIN, pr, rev, state="approved")  # judgment: never a candidate
        b.ev("github", "pr_merged", s + 4, pr, rev)
        b.ev("jira", "issue_status_changed", s + 4 + 5 * MIN, issue, dev, **{"from": "In Progress", "to": "QA"})
        if i >= label_consistency_skip:
            b.ev("jira", "issue_label_added", s + 4 + 7 * MIN, issue, dev, label="needs-qa")
    b.flush()
    correlate(con, TENANT)


def test_ranks_measured_volume_and_excludes_non_candidates(con):
    _fixture(con, label_consistency_skip=4)  # label on 10 of 14 QA moves
    out = rank_automation_candidates(con, TENANT, WINDOW)
    first, second = out["data"]
    assert first["pattern"] == "pr_merged -> issue_status_changed[to=QA]"
    assert first["suggested_rule"] == "When a pull request is merged, move the linked Jira issue to QA."
    assert first["where"] == "integration between tools"
    assert first["measured"]["manual_steps_per_week"] == 14 and first["measured"]["wrong_fire_rate"] == 0
    assert second["suggested_rule"] == "When a Jira issue moves to QA, add label 'needs-qa' to the Jira issue."
    assert second["measured"]["predictable_steps_per_week"] == round(10 * 10 / 14, 1)
    assert first["estimate"] is None and second["estimate"] is None
    assert any("pass minutes_per_step" in n for n in out["meta"]["notes"])

    reasons = {e["pattern"]: e["reason"] for e in out["meta"]["excluded"]}
    assert "judgment" in reasons["pr_commit_pushed -> pr_reviewed[state=approved]"]


def test_estimate_only_from_supplied_assumptions(con):
    _fixture(con)
    out = rank_automation_candidates(con, TENANT, WINDOW, minutes_per_step=3, cost_per_hour=50)
    est = out["data"][0]["estimate"]
    assert est["basis"] == "estimate"
    assert est["assumptions"] == {"minutes_per_step": 3, "cost_per_hour": 50}
    assert est["hours_saved_per_week"] == round(14 * 3 / 60, 1)
    assert est["hours_saved_per_year"] == round(14 * 3 / 60 * 52)
    assert est["cost_saved_per_year"] == round(14 * 3 / 60 * 52 * 50)
    assert out["meta"]["basis"] == "measured"  # counts stay measured; only `estimate` blocks are estimates
    # chained side effect (merged -> label via QA move) is not double counted
    assert not any("needs-qa" in c["pattern"] and c["pattern"].startswith("pr_merged") for c in out["data"])


def test_validation(con):
    with pytest.raises(InvalidQuery, match="needs minutes_per_step"):
        rank_automation_candidates(con, TENANT, WINDOW, cost_per_hour=50)
    with pytest.raises(InvalidQuery):
        rank_automation_candidates(con, TENANT, WINDOW, minutes_per_step=0)


def test_pickup_and_resolution_are_not_candidates(con):
    b = Builder(con)
    for i in range(12):
        s = 10 * i
        oid = b.issue(f"CORE-{i}", s, [], actor_cycle=False)
        router, worker = b.people[i % 3], b.people[(i + 1) % 3]
        b.ev("jira", "issue_label_added", s + 1, oid, router, label="triaged")
        # someone else starts work a few minutes later: a pickup, not a mechanical step
        b.ev("jira", "issue_status_changed", s + 1 + 4 * MIN, oid, worker, **{"from": "To Do", "to": "In Progress"})
        b.ev("jira", "issue_label_added", s + 3, oid, worker, label="fixed")
        # resolving right after is a decision, even when the same person does it
        b.ev("jira", "issue_status_changed", s + 3 + 2 * MIN, oid, worker, **{"from": "In Progress", "to": "Done"})
    b.flush()
    out = rank_automation_candidates(con, TENANT, WINDOW)
    reasons = {e["pattern"]: e["reason"] for e in out["meta"]["excluded"]}
    assert "starting work" in reasons["issue_label_added[label=triaged] -> issue_status_changed[to=In Progress]"]
    assert "decision" in reasons["issue_label_added[label=fixed] -> issue_status_changed[to=Done]"]
    assert out["data"] == []
