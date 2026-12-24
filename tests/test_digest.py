"""The digest is assembled from the tool functions; check it reflects a planted change."""

from __future__ import annotations

import json
from datetime import datetime, timedelta

import pytest

from worktrace import main
from worktrace.analytics.decisions import check_decision, record_decision
from worktrace.analytics.digest import build_digest, render_markdown
from worktrace.db import connect

from test_decisions import CHANGE, END, ESCALATED, TENANT, changed, unchanged  # noqa: F401  (fixtures)


def test_digest_before_change_lists_the_manual_step_and_slow_queue(unchanged):
    con = connect(unchanged, read_only=True)
    d = build_digest(con, TENANT, days=7, end=CHANGE)
    con.close()
    assert d["window"]["end"] == CHANGE.isoformat()
    [sec] = d["entities"]
    assert sec["entity"] == "support_ticket" and sec["completed"] > 100
    assert sec["teams"][0]["team"] == "tech" and sec["teams"][0]["lead_time_p50_h"] > 40
    b = sec["bottleneck"]
    assert b["team_controlled"]
    # The share shown must belong to the team-controlled stage, not the largest (waiting) stage.
    assert b["share_of_lead_time"] == next(s["share_of_lead_time"] for s in b["stages"] if s["stage"] == b["stage"])
    assert ESCALATED in {r["pattern"] for r in d["repeated_steps"]}
    assert d["decisions_due"] == [] and d["decisions_pending"] == []
    md = render_markdown(d)
    assert "| tech |" in md and "No decisions recorded" in md


def test_digest_after_change_reports_the_due_decision_and_the_change(changed):
    con = connect(changed)
    first = record_decision(con, TENANT, title="Trigger adds tag escalated when moved to tech",
                            entity="support_ticket", decided_on="2026-10-17", teams=["tech"], pattern=ESCALATED,
                            review_after_days=14, now=datetime(2026, 10, 17, 12))["data"]
    record_decision(con, TENANT, title="Later idea", entity="support_ticket", decided_on="2026-11-10",
                    review_after_days=30, now=datetime(2026, 11, 10))
    end = CHANGE + timedelta(days=14)
    d = build_digest(con, TENANT, days=14, end=end)
    expected = check_decision(con, TENANT, decision_id=first["decision_id"], now=end)["data"]["verdict"]
    con.close()
    assert d["previous_window"]["end"] == CHANGE.isoformat()
    # The manual step is gone from this period (a bot does it now).
    assert ESCALATED not in {r["pattern"] for r in d["repeated_steps"]}
    [due] = d["decisions_due"]
    assert due["verdict"] == expected and expected in {"improved", "mixed"}
    assert [p["title"] for p in d["decisions_pending"]] == ["Later idea"]
    md = render_markdown(d)
    assert f"verdict **{expected}**" in md and "Later idea" in md and "review in" in md


def test_digest_cli_writes_json_and_markdown(unchanged, tmp_path, capsys):
    out = tmp_path / "digest.md"
    main(["--db", str(unchanged), "--tenant", TENANT, "digest", "--days", "7", "--end", END.isoformat(),
          "--out", str(out)])
    assert out.read_text(encoding="utf-8").startswith("# WorkTrace digest: 2026-11-09 to 2026-11-15")
    assert capsys.readouterr().out.strip() == f"wrote {out}"
    main(["--db", str(unchanged), "--tenant", TENANT, "digest", "--format", "json"])
    parsed = json.loads(capsys.readouterr().out)
    assert parsed["tenant"] == TENANT and parsed["entities"][0]["entity"] == "support_ticket"


def test_digest_rejects_silly_periods(unchanged):
    con = connect(unchanged, read_only=True)
    with pytest.raises(ValueError):
        build_digest(con, TENANT, days=0)
    con.close()
