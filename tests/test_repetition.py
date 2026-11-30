from __future__ import annotations

import pytest

from conftest import TENANT, Builder, h
from worktrace.analytics.common import InvalidQuery, Window
from worktrace.analytics.repetition import find_repetition
from worktrace.ingest.correlate import correlate

WINDOW = Window(h(-24), h(24 * 30))
MIN = 1 / 60


def _by_pattern(out):
    return {p["pattern"]: p for p in out["data"]}


def _fixture(con, n=12, labelled=12):
    """n issues: To Do -> In Progress -> QA (+ manual label 2 min later) -> Done (+ resolution)."""
    b = Builder(con)
    for i in range(n):
        s = 10 * i
        oid = b.issue(f"CORE-{i}", s, [(s + 1, "In Progress"), (s + 5, "QA")], actor_cycle=False)
        person = b.people[i % 3]
        if i < labelled:
            b.ev("jira", "issue_label_added", s + 5 + 2 * MIN, oid, person, label="needs-qa")
        # one action recorded as two changes at the same instant by the same person
        b.ev("jira", "issue_status_changed", s + 8, oid, person, **{"from": "QA", "to": "Done"})
        b.ev("jira", "issue_resolved", s + 8, oid, person)
        # a bot reacts to every resolution: already automated
        b.ev("jira", "issue_label_added", s + 8 + MIN, oid, b.bot, label="released")
    return b


def test_finds_planted_manual_step(con):
    _fixture(con).flush()
    out = find_repetition(con, TENANT, WINDOW)
    p = _by_pattern(out)["issue_status_changed[to=QA] -> issue_label_added[label=needs-qa]"]
    assert p["occurrences"] == 12 and p["work_items"] == 12
    assert p["consistency"] == 1.0 and p["follow_up_coverage"] == 1.0
    assert p["gap_minutes"]["p50"] == 2.0
    assert p["people"] == 3 and p["done_by_bots_share"] == 0
    assert p["cross_tool"] is False and p["chained_via"] is None


def test_excludes_workflow_same_action_and_bots(con):
    _fixture(con).flush()
    out = find_repetition(con, TENANT, WINDOW)
    patterns = set(_by_pattern(out))
    # hours apart: normal workflow, not a follow-up
    assert not any("to=In Progress] -> issue_status_changed[to=QA]" in p for p in patterns)
    # same instant, same person, same tool: one action
    assert "issue_status_changed[to=Done] -> issue_resolved" not in patterns
    assert any("single action" in n for n in out["meta"]["notes"])
    # bot follow-up hidden by default, visible on request
    assert not any("released" in p for p in patterns)
    with_bots = _by_pattern(find_repetition(con, TENANT, WINDOW, include_bots=True))
    assert with_bots["issue_resolved -> issue_label_added[label=released]"]["done_by_bots_share"] == 1.0


def test_consistency_threshold(con):
    _fixture(con, n=12, labelled=4).flush()  # label on 4 of 12 QA moves, by 3 people
    assert not any("needs-qa" in p for p in _by_pattern(find_repetition(con, TENANT, WINDOW, min_occurrences=3)))
    out = find_repetition(con, TENANT, WINDOW, min_occurrences=3, min_consistency=0.3)
    p = next(p for p in out["data"] if "needs-qa" in p["pattern"])
    assert p["consistency"] == round(4 / 12, 3)


def test_cross_tool_pattern_and_chain(con):
    b = Builder(con)
    for i in range(10):
        s = 10 * i
        issue = b.issue(f"CORE-{i}", s, [(s + 1, "In Progress")], actor_cycle=False)
        pr = b.w.object(f"gh:{i}", "github_pr", "github", f"r#{i}", h(s + 2), title=f"CORE-{i}: x", team="core")
        dev = b.people[i % 3]
        b.ev("github", "pr_opened", s + 2, pr, dev)
        b.ev("github", "pr_merged", s + 4, pr, b.people[(i + 1) % 3])
        b.ev("jira", "issue_status_changed", s + 4 + 5 * MIN, issue, dev, **{"from": "In Progress", "to": "QA"})
        b.ev("jira", "issue_label_added", s + 4 + 7 * MIN, issue, dev, label="needs-qa")
    b.flush()
    correlate(con, TENANT)
    found = _by_pattern(find_repetition(con, TENANT, WINDOW))
    merged_to_qa = found["pr_merged -> issue_status_changed[to=QA]"]
    assert merged_to_qa["cross_tool"] is True and merged_to_qa["consistency"] == 1.0
    assert merged_to_qa["gap_minutes"]["p50"] == 5.0
    chained = found["pr_merged -> issue_label_added[label=needs-qa]"]
    assert chained["chained_via"] == "issue_status_changed[to=QA]"


def test_privacy(con):
    _fixture(con).flush()
    # pattern done by only 2 people is withheld even though the scope has 3
    out = find_repetition(con, TENANT, WINDOW, min_group_size=4)
    assert out["data"] is None  # whole scope (3 people) is below k=4

    b = Builder(con, team_size=2)
    for i in range(10):
        oid = b.issue(f"SM-{i}", 400 + i, [(400 + i + 0.5, "QA")], actor_cycle=False)
        b.ev("jira", "issue_label_added", 400 + i + 0.5 + MIN, oid, b.people[i % 2], label="tiny")
    b.flush()
    out = find_repetition(con, TENANT, WINDOW)
    assert not any("tiny" in p["pattern"] for p in out["data"])
    assert out["meta"]["suppressed_groups"] >= 1


def test_validation(con):
    with pytest.raises(InvalidQuery):
        find_repetition(con, TENANT, WINDOW, max_gap_minutes=0)
    with pytest.raises(InvalidQuery):
        find_repetition(con, TENANT, WINDOW, min_consistency=2)
