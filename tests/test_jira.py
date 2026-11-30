"""Jira importer tests against a fake Jira API (invented data, API-shaped)."""

from __future__ import annotations

import json
from datetime import datetime

import httpx
import pytest

from conftest import TENANT, Builder
from worktrace.analytics.common import Window
from worktrace.analytics.cycle_time import get_cycle_time
from worktrace.ingest.jira import JiraClient, JiraError, import_jira

KEY = b"k"


def user(name):
    return {"name": name, "key": f"key-{name}", "displayName": f"Real Name {name}"}


def history(hid, ts, author, *items):
    return {"id": str(hid), "created": ts, "author": user(author), "items": list(items)}


def item(field, frm=None, to=None, frm_id=None, to_id=None):
    return {"field": field, "fromString": frm, "toString": to, "from": frm_id, "to": to_id}


ISSUES = [
    {   # Open -> In Progress -> Resolved -> Closed, with a label and assignment
        "id": "1001", "key": "DEMO-1",
        "fields": {"summary": "Fix the widget", "created": "2026-10-01T00:00:00.000+0000",
                   "status": {"name": "Closed"}, "issuetype": {"name": "Bug"}, "priority": {"name": "Major"},
                   "reporter": user("alice"), "components": [{"name": "streams"}, {"name": "core"}]},
        "changelog": {"total": 4, "histories": [
            history(11, "2026-10-01T10:00:00.000+0000", "bob",
                    item("assignee", None, "Bob", None, "bob"), item("status", "Open", "In Progress")),
            history(12, "2026-10-02T00:00:00.000+0000", "carol", item("labels", "", "needs-review flaky")),
            history(13, "2026-10-03T00:00:00.000+0000", "bob",
                    item("status", "In Progress", "Resolved"), item("resolution", None, "Fixed")),
            history(14, "2026-10-20T00:00:00.000+0000", "release-bot", item("status", "Resolved", "Closed")),
        ]},
    },
    {   # still open, no component, changelog truncated in search -> fetched separately
        "id": "1002", "key": "DEMO-2",
        "fields": {"summary": "Add thing", "created": "2026-10-05T00:00:00.000+0000",
                   "status": {"name": "In Progress"}, "issuetype": {"name": "Task"},
                   "reporter": None, "components": []},
        "changelog": {"total": 1, "histories": []},
    },
]
FULL_CHANGELOG_2 = {"total": 1, "histories": [
    history(21, "2026-10-06T00:00:00.000+0000", "alice", item("status", "Open", "In Progress"))]}
STATUSES = [{"statuses": [
    {"name": n, "statusCategory": {"key": k}} for n, k in
    [("Open", "new"), ("In Progress", "indeterminate"), ("Resolved", "done"), ("Closed", "done")]]}]


def fake_jira(calls: list, page_size: int = 1, fail_first: int = 0):
    state = {"fails": fail_first}

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        if state["fails"]:
            state["fails"] -= 1
            return httpx.Response(503)
        path = request.url.path
        if path.endswith("/project/DEMO/statuses"):
            return httpx.Response(200, json=STATUSES)
        if path.endswith("/issue/DEMO-2"):
            return httpx.Response(200, json={"changelog": FULL_CHANGELOG_2})
        if path.endswith("/search"):
            start = int(request.url.params["startAt"])
            page = json.loads(json.dumps(ISSUES[start:start + page_size]))
            return httpx.Response(200, json={"total": len(ISSUES), "issues": page})
        return httpx.Response(404)

    return httpx.MockTransport(handler)


def run_import(con, calls=None, **kw):
    calls = [] if calls is None else calls
    client = JiraClient("https://jira.example.com", transport=fake_jira(calls, **kw), sleep=lambda s: None)
    try:
        return import_jira(con, TENANT, client, "DEMO", KEY, since=datetime(2026, 9, 1))
    finally:
        client.close()


def test_import_maps_issues_to_canonical_events(con):
    calls: list = []
    summary = run_import(con, calls)
    assert summary["issues"] == 2
    assert any(c.url.path.endswith("/issue/DEMO-2") for c in calls)  # truncated changelog refetched
    assert 'project = "DEMO"' in calls[1].url.params["jql"]

    acts = con.execute(
        "SELECT activity, COUNT(*) FROM events GROUP BY 1 ORDER BY 1").fetchall()
    assert dict(acts) == {"issue_assigned": 1, "issue_created": 2, "issue_label_added": 2,
                          "issue_resolved": 1, "issue_status_changed": 4}
    created = con.execute(
        "SELECT json_extract_string(attributes, '$.status') FROM events "
        "WHERE activity = 'issue_created' ORDER BY event_id").fetchall()
    assert [r[0] for r in created] == ["Open", "Open"]  # initial status recovered from changelog
    teams = dict(con.execute("SELECT external_key, team FROM objects").fetchall())
    assert teams == {"DEMO-1": "streams", "DEMO-2": "(no component)"}
    cats = dict(con.execute("SELECT status, category FROM status_map").fetchall())
    assert cats["Resolved"] == cats["Closed"] == "done"


def test_no_names_or_identities_stored(con):
    run_import(con)
    dump = json.dumps([list(map(str, r)) for t in ("actors", "events", "objects")
                       for r in con.execute(f"SELECT * FROM {t}").fetchall()])
    for secret in ("alice", "bob", "carol", "Real Name"):
        assert secret not in dump
    bots = con.execute("SELECT COUNT(*) FROM actors WHERE is_bot").fetchone()[0]
    assert bots == 1  # release-bot


def test_reimport_is_idempotent(con):
    run_import(con)
    first = con.execute("SELECT COUNT(*) FROM events").fetchone()[0]
    run_import(con)
    assert con.execute("SELECT COUNT(*) FROM events").fetchone()[0] == first


def test_retries_transient_errors(con):
    calls: list = []
    run_import(con, calls, fail_first=2)
    assert len([c for c in calls if c.url.path.endswith("/statuses")]) == 3


def test_auth_error_is_explained(con):
    client = JiraClient("https://jira.example.com",
                        transport=httpx.MockTransport(lambda r: httpx.Response(401)))
    with pytest.raises(JiraError, match="JIRA_PAT"):
        import_jira(con, TENANT, client, "DEMO", KEY)


def test_rejects_jql_injection(con):
    client = JiraClient("https://jira.example.com", transport=fake_jira([]))
    with pytest.raises(JiraError, match="Invalid Jira project key"):
        import_jira(con, TENANT, client, 'DEMO" OR project != "X', KEY)


def test_imported_lead_time_stops_at_resolution_not_closure(con):
    run_import(con)
    out = get_cycle_time(con, TENANT, Window(datetime(2026, 9, 1), datetime(2026, 11, 1)),
                         entity="jira_issue")
    (g,) = out["data"]["groups"]
    assert g["completed"] == 1
    assert g["metrics"]["lead_time"]["p50_h"] == 48  # Oct 1 -> Oct 3 (Resolved), not Oct 20 (Closed)
    assert {s["stage"]: s["mean_h"] for s in g["stages"]} == {"Open": 10, "In Progress": 38}
    assert out["data"]["open_at_window_end"] == 1
    assert out["data"]["done_statuses"] == ["Closed", "Resolved"]


def test_done_then_closed_then_reopened(con):
    b = Builder(con)
    b.issue("X-1", 0, [(5, "Resolved"), (8, "Closed"), (20, "In Progress"), (30, "Resolved"), (40, "Closed")])
    b.flush()
    out = get_cycle_time(con, TENANT, Window(datetime(2026, 9, 1), datetime(2026, 12, 1)), entity="jira_issue")
    g = out["data"]["groups"][0]
    assert g["metrics"]["lead_time"]["p50_h"] == 30
    assert out["data"]["reopened_before_completion"] == 1
