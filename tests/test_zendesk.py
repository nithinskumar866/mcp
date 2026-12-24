"""Zendesk importer tests against a fake API shaped like the documented responses (invented data)."""

from __future__ import annotations

import json
from datetime import datetime

import httpx
import pytest

from conftest import TENANT
from worktrace.analytics.common import Window
from worktrace.analytics.cycle_time import get_cycle_time
from worktrace.ingest.zendesk import ZendeskClient, ZendeskError, import_zendesk

KEY = b"k"
TRIGGER = {"channel": "rule", "source": {"from": {"id": 9, "title": "Auto-close"}, "rel": "trigger", "to": {}}}
CUSTOMER, AGENTS = 500, [101, 102, 103]


def audit(aid, ticket, ts, author, events, via=None):
    return {"id": aid, "ticket_id": ticket, "created_at": ts, "author_id": author,
            "via": via or {"channel": "web"}, "events": events}


def change(eid, field, prev, value, **extra):
    return {"id": eid, "type": "Change", "field_name": field, "previous_value": prev, "value": value, **extra}


def ticket_audits(n):
    """Ticket n: created by a customer with tag billing -> agent opens, routes, replies, pending ->
    customer replies (reopens) -> agent solves -> trigger closes."""
    agent = AGENTS[n % 3]
    base = n * 1000
    return [
        audit(base + 1, n, "2026-10-01T08:00:00Z", CUSTOMER, [
            {"id": base + 11, "type": "Comment", "public": True, "author_id": CUSTOMER, "body": "SECRET BODY"},
            {"id": base + 12, "type": "Create", "field_name": "status", "value": "new"},
            {"id": base + 13, "type": "Create", "field_name": "tags", "value": ["billing"]},
            {"id": base + 14, "type": "Create", "field_name": "group_id", "value": "1"},
            {"id": base + 15, "type": "Create", "field_name": "subject", "value": "SECRET SUBJECT"},
        ]),
        audit(base + 2, n, "2026-10-01T09:00:00Z", agent, [change(base + 21, "status", "new", "open")]),
        audit(base + 3, n, "2026-10-01T09:05:00Z", agent, [
            change(base + 31, "group_id", "1", "2"),
            change(base + 32, "tags", ["billing"], ["billing", "routed"]),
        ]),
        audit(base + 4, n, "2026-10-01T10:00:00Z", agent, [
            {"id": base + 41, "type": "Comment", "public": True, "author_id": agent, "body": "x"},
            change(base + 42, "status", "open", "pending"),
        ]),
        audit(base + 5, n, "2026-10-02T10:00:00Z", CUSTOMER, [
            {"id": base + 51, "type": "Comment", "public": True, "author_id": CUSTOMER, "body": "x"},
            change(base + 52, "status", "pending", "open"),
        ], via={"channel": "email"}),
        audit(base + 6, n, "2026-10-02T12:00:00Z", agent, [
            {"id": base + 61, "type": "Comment", "public": False, "author_id": agent, "body": "note"},
            change(base + 62, "status", "open", "solved"),
        ]),
        audit(base + 7, n, "2026-10-06T12:00:00Z", -1, [change(base + 71, "status", "solved", "closed", via=TRIGGER)],
              via=TRIGGER),
    ]


def fake_api(calls):
    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(str(request.url))
        path, q = request.url.path, dict(request.url.params)
        if path == "/api/v2/incremental/tickets/cursor":
            if "cursor" not in q:
                assert int(q["start_time"]) > 0
                return httpx.Response(200, json={
                    "tickets": [{"id": n, "created_at": "2026-10-01T08:00:00Z", "group_id": 2, "status": "closed",
                                 "via": {"channel": "web"}, "subject": "SECRET SUBJECT"} for n in (1, 2)],
                    "after_url": "https://acme.zendesk.com/api/v2/incremental/tickets/cursor?cursor=abc",
                    "end_of_stream": False})
            return httpx.Response(200, json={
                "tickets": [{"id": 3, "created_at": "2026-10-01T08:00:00Z", "group_id": 2, "status": "closed",
                             "via": {"channel": "web"}}], "after_url": None, "end_of_stream": True})
        if path.startswith("/api/v2/tickets/") and path.endswith("/audits"):
            n = int(path.split("/")[4])
            audits = ticket_audits(n)
            if q.get("page") == "2":
                return httpx.Response(200, json={"audits": audits[4:], "next_page": None})
            return httpx.Response(200, json={"audits": audits[:4],
                                             "next_page": f"https://acme.zendesk.com{path}?page=2"})
        if path == "/api/v2/groups":
            return httpx.Response(200, json={"groups": [{"id": 1, "name": "Tier 1"}, {"id": 2, "name": "Billing"}],
                                             "next_page": None})
        if path == "/api/v2/users/show_many":
            ids = [int(x) for x in q["ids"].split(",")]
            return httpx.Response(200, json={"users": [
                {"id": i, "name": f"Real Person {i}", "role": "end-user" if i == CUSTOMER else "agent"}
                for i in ids]})
        return httpx.Response(404)
    return handler


@pytest.fixture
def imported(con):
    calls: list[str] = []
    client = ZendeskClient("acme", transport=httpx.MockTransport(fake_api(calls)), sleep=lambda s: None)
    summary = import_zendesk(con, TENANT, client, KEY, since=datetime(2026, 9, 1))
    return summary, calls


def test_import_maps_history(con, imported):
    summary, _ = imported
    assert summary["tickets"] == 3
    rows = con.execute("""SELECT activity, attributes FROM events WHERE event_id LIKE 'zendesk:1:%'
                          ORDER BY ts, activity <> 'ticket_created', event_id""").fetchall()
    acts = [a for a, _ in rows]
    assert acts == ["ticket_created", "ticket_tag_added", "ticket_status_changed", "ticket_group_changed",
                    "ticket_tag_added", "ticket_replied", "ticket_status_changed", "ticket_replied",
                    "ticket_status_changed", "ticket_note_added", "ticket_status_changed", "ticket_status_changed"]
    attrs = [json.loads(a) for _, a in rows]
    assert attrs[0] == {"status": "new", "channel": "web"}
    assert attrs[3] == {"from": "Tier 1", "to": "Billing"}
    assert attrs[4] == {"tag": "routed"}
    team = con.execute("SELECT team FROM objects WHERE object_id = 'zendesk:1'").fetchone()[0]
    assert team == "Billing"


def test_privacy_and_actor_kinds(con, imported):
    dump = json.dumps(con.execute("SELECT * FROM objects").fetchall(), default=str)
    dump += json.dumps(con.execute("SELECT * FROM events").fetchall(), default=str)
    assert "SECRET" not in dump and "Real Person" not in dump
    kinds = con.execute("SELECT is_bot, is_external, COUNT(*) FROM actors GROUP BY ALL ORDER BY ALL").fetchall()
    assert kinds == [(False, False, 3), (False, True, 1), (True, False, 1)]  # 3 agents, 1 shared customer, 1 rule
    closer = con.execute("""SELECT a.is_bot FROM events e JOIN actors a USING (tenant_id, actor_id)
                            WHERE e.event_id LIKE 'zendesk:1:%' AND e.attributes->>'to' = 'closed'""").fetchone()
    assert closer == (True,)


def test_pagination_is_followed_and_analytics_work(con, imported):
    _, calls = imported
    assert any("cursor=abc" in c for c in calls) and any("page=2" in c for c in calls)
    out = get_cycle_time(con, TENANT, Window(datetime(2026, 9, 1), datetime(2026, 11, 1)),
                         entity="support_ticket")
    g = out["data"]["groups"][0]
    assert g["completed"] == 3
    assert g["metrics"]["lead_time"]["p50_h"] == 28  # created 08:00 -> solved next day 12:00
    assert g["metrics"]["time_to_first_response"]["p50_h"] == 2
    stages = {s["stage"]: s["p50_h"] for s in g["stages"]}
    assert stages == {"new": 1, "open": 3, "pending": 24}
    assert out["data"]["reassigned_ratio"] == 1.0


def test_rejects_bad_subdomain_and_foreign_links():
    with pytest.raises(ZendeskError):
        ZendeskClient("acme.evil.com/x")
    client = ZendeskClient("acme", transport=httpx.MockTransport(lambda r: httpx.Response(200, json={})))
    with pytest.raises(ZendeskError, match="another host"):
        client.get("https://evil.example.com/api/v2/groups")


def test_auth_error_is_actionable():
    client = ZendeskClient("acme", transport=httpx.MockTransport(lambda r: httpx.Response(403)))
    with pytest.raises(ZendeskError, match="ZENDESK_API_TOKEN"):
        client.groups()


def test_rule_detection_covers_documented_forms():
    from worktrace.ingest.zendesk import _is_rule
    # trigger and automation, by name, by numeric via id, and by source
    assert _is_rule({"channel": "rule", "source": {"rel": "trigger"}})
    assert _is_rule({"channel": 8, "source": {"rel": "automation"}})
    assert _is_rule({"channel": "8"})
    assert _is_rule({"channel": "web", "source": {"rel": "automation"}})
    assert _is_rule({"channel": "system", "source": {"type": "rule", "id": 61}})  # notification event
    # people and plain API calls are not rules
    assert not _is_rule({"channel": "web", "source": {"rel": None}})
    assert not _is_rule({"channel": "api", "source": {"rel": None}})
    assert not _is_rule(None)


def test_dry_run_counts_and_writes_nothing(con):
    from worktrace.ingest.zendesk import plan_zendesk
    calls: list[str] = []
    client = ZendeskClient("acme", transport=httpx.MockTransport(fake_api(calls)), sleep=lambda s: None)
    plan = plan_zendesk(client, since=datetime(2026, 9, 1))
    assert plan["tickets"] == 3 and plan["export_pages"] == 2 and plan["groups"] == 2
    assert plan["sample"]["change_fields_used"] == ["group_id", "status", "tags"]
    assert "subject" in plan["fields_read"]["never"]
    assert len({c.split("/")[6] for c in calls if "/audits" in c}) == 1  # one sample ticket only
    assert con.execute("SELECT COUNT(*) FROM events WHERE tenant_id = ?", [TENANT]).fetchone()[0] == 0


def test_interrupted_import_resumes_from_last_page(con):
    from worktrace.ingest.zendesk import import_zendesk, pending_import
    calls: list[str] = []
    fail = {"on": True}

    def flaky(request: httpx.Request) -> httpx.Response:
        # the second export page (ticket 3) fails the first time only
        if fail["on"] and "/tickets/3/audits" in request.url.path:
            fail["on"] = False
            return httpx.Response(500, text="boom")
        return fake_api(calls)(request)

    client = ZendeskClient("acme", transport=httpx.MockTransport(flaky), sleep=lambda s: None, max_retries=0)
    with pytest.raises(ZendeskError):
        import_zendesk(con, TENANT, client, KEY, since=datetime(2026, 9, 1))
    pending = pending_import(con, TENANT)
    assert pending and pending["tickets"] == 2 and "cursor=abc" in pending["cursor"]
    assert con.execute("SELECT COUNT(*) FROM objects WHERE tenant_id = ?", [TENANT]).fetchone()[0] == 2

    calls.clear()
    summary = import_zendesk(con, TENANT, client, KEY, resume=True)
    assert summary["resumed"] and summary["tickets"] == 3 and summary["pages"] == 1
    assert not any("/tickets/1/audits" in c or "/tickets/2/audits" in c for c in calls)  # page 1 not refetched
    assert pending_import(con, TENANT) is None
    assert con.execute("SELECT COUNT(*) FROM objects WHERE tenant_id = ?", [TENANT]).fetchone()[0] == 3


def test_delete_tenant_leaves_other_tenants(con, imported):
    from worktrace.ingest.store import delete_tenant
    other = ZendeskClient("acme", transport=httpx.MockTransport(fake_api([])), sleep=lambda s: None)
    import_zendesk(con, "other", other, KEY, since=datetime(2026, 9, 1))
    counts = delete_tenant(con, TENANT)
    assert counts["events"] > 0 and counts["objects"] == 3
    for table in ("events", "objects", "actors", "sync_state"):
        assert con.execute(f"SELECT COUNT(*) FROM {table} WHERE tenant_id = ?", [TENANT]).fetchone()[0] == 0
        assert con.execute(f"SELECT COUNT(*) FROM {table} WHERE tenant_id = 'other'").fetchone()[0] > 0
