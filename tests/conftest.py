from __future__ import annotations

from datetime import datetime, timedelta

import pytest

from worktrace.db import connect
from worktrace.ingest.store import EventWriter

T0 = datetime(2026, 10, 1, 9, 0, 0)
TENANT = "t1"


def h(hours: float) -> datetime:
    return T0 + timedelta(hours=hours)


@pytest.fixture
def anyio_backend():
    return "asyncio"


@pytest.fixture
def con(tmp_path):
    c = connect(tmp_path / "wt.duckdb")
    yield c
    c.close()


class Builder:
    """Tiny helper to write hand-crafted, fully known event histories."""

    def __init__(self, con, team_size: int = 3):
        self.w = EventWriter(con, TENANT)
        self.n = 0
        self.people = [self.w.actor(f"p{i}", "jira", "core") for i in range(team_size)]
        self.bot = self.w.actor("bot", "github", None, is_bot=True)
        for status, cat in {"To Do": "new", "In Progress": "indeterminate", "QA": "indeterminate",
                            "Done": "done", "Resolved": "done", "Closed": "done"}.items():
            self.w.status_category("jira", status, cat)

    def ev(self, source, activity, hours, subject, actor=None, **attrs):
        self.n += 1
        self.w.event(f"e{self.n}", source, activity, h(hours), actor or self.people[0], subject,
                     team="core", attributes=attrs)

    def issue(self, key, created_h, transitions: list[tuple[float, str]], actor_cycle=True):
        oid = self.w.object(f"jira:{key}", "jira_issue", "jira", key, h(created_h), title=key, team="core")
        self.ev("jira", "issue_created", created_h, oid, status="To Do")
        status = "To Do"
        for i, (at, to) in enumerate(transitions):
            actor = self.people[i % len(self.people)] if actor_cycle else self.people[0]
            self.ev("jira", "issue_status_changed", at, oid, actor, **{"from": status, "to": to})
            status = to
        return oid

    def flush(self):
        self.w.flush()
