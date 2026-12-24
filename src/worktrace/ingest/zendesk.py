"""Zendesk Support importer.

1. Ticket list: Incremental Ticket Export, cursor based
   (GET /api/v2/incremental/tickets/cursor?start_time=...), which returns tickets changed
   since start_time. Admin only, 10 requests/minute.
2. History: per-ticket audits (GET /api/v2/tickets/{id}/audits). Each audit has an author,
   a `via`, and events of type Create / Change / Comment. An event's own `via` overrides
   the audit's.
3. Roles: users/show_many to tell end-users (customers) from agents. Group names: /groups.

Mapping to canonical events:

  Create audit                   -> ticket_created (status, channel), plus tags / group / priority
  Change status                  -> ticket_status_changed (from / to)
  Change group_id                -> ticket_group_changed (from / to as group names)
  Change assignee_id (set)       -> ticket_assigned (the assignee is not recorded)
  Change tags                    -> ticket_tag_added, one per added tag
  Change priority                -> ticket_priority_changed (to)
  Comment public / private       -> ticket_replied / ticket_note_added

Privacy:
* Ticket subjects, comment bodies, attachments and requester details are never stored.
* Every customer (end-user) is the same shared external pseudonym; individual customers are
  not distinguishable in WorkTrace. Agents are pseudonymised with HMAC.
* Changes made by triggers or automations (via.channel "rule", or via.source.rel
  "trigger"/"automation") are attributed to a bot actor: they are already automated.

Status categories follow Zendesk's fixed statuses: pending and on-hold are "waiting".
Event ids are derived from audit and event ids, so re-imports are idempotent.
"""

from __future__ import annotations

import os
import re
import time
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone

import duckdb
import httpx

from worktrace.ingest.store import EventWriter
from worktrace.privacy import pseudonymize

SOURCE = "zendesk"
USER_AGENT = "worktrace-importer/0.1"
STATUS_CATEGORIES = {"new": "new", "open": "indeterminate", "pending": "waiting", "hold": "waiting",
                     "solved": "done", "closed": "done"}
NO_GROUP = "(no group)"
SUBDOMAIN = re.compile(r"^[a-z0-9][a-z0-9-]{0,62}$")
EXTERNAL = "external:requester"
RULE_ACTOR = "zendesk-rule"


class ZendeskError(RuntimeError):
    pass


def parse_ts(value: str) -> datetime:
    """Zendesk timestamps look like 2011-09-25T22:35:44Z. Returns naive UTC."""
    return datetime.fromisoformat(value.replace("Z", "+00:00")).astimezone(timezone.utc).replace(tzinfo=None)


# --------------------------------------------------------------------------- client


class ZendeskClient:
    """Auth from the environment: ZENDESK_OAUTH_TOKEN (Bearer), or ZENDESK_EMAIL plus
    ZENDESK_API_TOKEN (basic auth as "{email}/token" : token)."""

    def __init__(self, subdomain: str, *, transport: httpx.BaseTransport | None = None,
                 max_retries: int = 5, sleep: Callable[[float], None] = time.sleep) -> None:
        if not SUBDOMAIN.match(subdomain):
            raise ZendeskError(f"Invalid Zendesk subdomain {subdomain!r} (expected e.g. 'acme').")
        headers = {"Accept": "application/json", "User-Agent": USER_AGENT}
        auth = None
        if token := os.environ.get("ZENDESK_OAUTH_TOKEN"):
            headers["Authorization"] = f"Bearer {token}"
        elif os.environ.get("ZENDESK_EMAIL") and os.environ.get("ZENDESK_API_TOKEN"):
            auth = (f"{os.environ['ZENDESK_EMAIL']}/token", os.environ["ZENDESK_API_TOKEN"])
        self.base = f"https://{subdomain}.zendesk.com"
        self.http = httpx.Client(base_url=self.base, headers=headers, auth=auth, timeout=60, transport=transport)
        self.max_retries = max_retries
        self.sleep = sleep

    def close(self) -> None:
        self.http.close()

    def get(self, url: str, params: dict | None = None) -> dict:
        if url.startswith("http") and not url.startswith(self.base + "/"):
            raise ZendeskError(f"Refusing to follow a pagination link to another host: {url[:80]}")
        for attempt in range(self.max_retries + 1):
            try:
                r = self.http.get(url, params=params)
            except httpx.TransportError as exc:
                if attempt == self.max_retries:
                    raise ZendeskError(f"Network error calling Zendesk {url}: {exc}") from exc
                self.sleep(2 ** attempt)
                continue
            if r.status_code == 429 or r.status_code >= 500:
                if attempt == self.max_retries:
                    break
                retry_after = r.headers.get("Retry-After")
                self.sleep(float(retry_after) if retry_after and retry_after.isdigit() else 2 ** attempt)
                continue
            if r.status_code in (401, 403):
                raise ZendeskError(
                    f"Zendesk refused access ({r.status_code}). Set ZENDESK_EMAIL and ZENDESK_API_TOKEN "
                    "(or ZENDESK_OAUTH_TOKEN) for an admin; the incremental export is admin only.")
            if r.status_code >= 400:
                raise ZendeskError(f"Zendesk {url} returned {r.status_code}: {r.text[:300]}")
            return r.json()
        raise ZendeskError(f"Zendesk {url} kept failing ({r.status_code}) after {self.max_retries} retries")

    def ticket_pages(self, start: datetime, cursor: str | None = None) -> Iterator[dict]:
        """Pages of the incremental export. Each page has `tickets`, `after_url` (the next page)
        and `end_of_stream`. Pass a stored `after_url` as `cursor` to resume."""
        page = (self.get(cursor) if cursor else
                self.get("/api/v2/incremental/tickets/cursor",
                         {"start_time": int(start.replace(tzinfo=timezone.utc).timestamp()),
                          "exclude_deleted": "true"}))
        while True:
            yield page
            if page.get("end_of_stream") or not page.get("after_url"):
                return
            page = self.get(page["after_url"])

    def tickets_since(self, start: datetime) -> Iterator[list[dict]]:
        for page in self.ticket_pages(start):
            yield page.get("tickets", [])

    def _pages(self, url: str, params: dict | None, key: str) -> Iterator[dict]:
        page = self.get(url, params)
        while True:
            yield from page.get(key, [])
            nxt = page.get("next_page") or (
                (page.get("links") or {}).get("next") if (page.get("meta") or {}).get("has_more") else None)
            if not nxt:
                return
            page = self.get(nxt)

    def audits(self, ticket_id: int) -> Iterator[dict]:
        return self._pages(f"/api/v2/tickets/{int(ticket_id)}/audits", None, "audits")

    def groups(self) -> dict[str, str]:
        return {str(g["id"]): g["name"] for g in self._pages("/api/v2/groups", None, "groups")}

    def roles(self, user_ids: set[int]) -> dict[int, str]:
        ids = sorted(i for i in user_ids if isinstance(i, int) and i > 0)
        out: dict[int, str] = {}
        for i in range(0, len(ids), 100):
            chunk = ",".join(str(x) for x in ids[i:i + 100])
            for u in self.get("/api/v2/users/show_many", {"ids": chunk, "include_deleted": "true"}).get("users", []):
                out[u["id"]] = u.get("role") or "end-user"
        return out


# --------------------------------------------------------------------------- mapping


# Zendesk via types: 8 = "rule" (trigger or automation), 62 = "rule_revision". The channel can
# be given as the name or the numeric id. source.rel says which kind of rule; notification
# events use source.type = "rule". See developer.zendesk.com via-object and via-types references.
_RULE_CHANNELS = {"rule", "rule_revision", 8, 62, "8", "62"}


def _is_rule(via: dict | None) -> bool:
    via = via or {}
    source = via.get("source") or {}
    return (via.get("channel") in _RULE_CHANNELS
            or source.get("rel") in ("trigger", "automation")
            or source.get("type") == "rule")


def _tags(value) -> set[str]:
    if isinstance(value, list):
        return {str(t) for t in value}
    if isinstance(value, str):
        return set(value.split())
    return set()


@dataclass
class Mapper:
    writer: EventWriter
    key: bytes
    groups: dict[str, str]
    roles: dict[int, str] = field(default_factory=dict)
    events: int = 0

    def __post_init__(self) -> None:
        for gid, name in self.groups.items():
            self.writer.ref(SOURCE, "group", name, gid)
        self.customer = self.writer.actor(pseudonymize(self.key, SOURCE, EXTERNAL), SOURCE, None, is_external=True)
        self.rule = self.writer.actor(pseudonymize(self.key, SOURCE, RULE_ACTOR), SOURCE, None, is_bot=True)

    def actor(self, user_id, via: dict | None) -> str:
        if _is_rule(via) or user_id in (None, -1):
            return self.rule
        if self.roles.get(user_id, "end-user") == "end-user":
            return self.customer
        return self.writer.actor(pseudonymize(self.key, SOURCE, str(user_id)), SOURCE, None)

    def group_name(self, group_id) -> str:
        if group_id in (None, ""):
            return NO_GROUP
        return self.groups.get(str(group_id), f"group {group_id}")

    def ticket(self, ticket: dict, audits: list[dict]) -> None:
        ticket_id = ticket["id"]
        object_id = f"{SOURCE}:{ticket_id}"
        self.writer.object(object_id, "support_ticket", SOURCE, f"#{ticket_id}", parse_ts(ticket["created_at"]),
                           title=None, team=self.group_name(ticket.get("group_id")),
                           attributes={"channel": (ticket.get("via") or {}).get("channel"),
                                       "type": ticket.get("type")})
        group = NO_GROUP
        for audit in sorted(audits, key=lambda a: (a["created_at"], a["id"])):
            ts = parse_ts(audit["created_at"])
            audit_via = audit.get("via")
            evs = audit.get("events") or []
            is_create = any(e.get("type") == "Create" for e in evs)
            if is_create:
                created = {e.get("field_name"): e.get("value") for e in evs if e.get("type") == "Create"}
                group = self.group_name(created.get("group_id"))
                self._emit("ticket_created", ts, self.actor(audit.get("author_id"), audit_via), object_id, group,
                           f"{audit['id']}:create", status=created.get("status") or "new",
                           channel=(audit_via or {}).get("channel"))
            for e in evs:
                via = e.get("via") or audit_via
                who = self.actor(e.get("author_id", audit.get("author_id")), via)
                sid = f"{audit['id']}:{e.get('id')}"
                kind, name = e.get("type"), e.get("field_name")
                if kind == "Comment":
                    if not is_create or e.get("public") is False:
                        self._emit("ticket_replied" if e.get("public") else "ticket_note_added",
                                   ts, who, object_id, group, sid)
                    continue
                if kind not in ("Create", "Change"):
                    continue
                if name == "tags":
                    for i, tag in enumerate(sorted(_tags(e.get("value")) - _tags(e.get("previous_value")))):
                        self._emit("ticket_tag_added", ts, who, object_id, group, f"{sid}:{i}", tag=tag)
                if kind == "Create":
                    continue  # status / group / priority at creation are captured on ticket_created
                if name == "status":
                    self._emit("ticket_status_changed", ts, who, object_id, group, sid,
                               **{"from": e.get("previous_value"), "to": e.get("value")})
                elif name == "group_id":
                    new_group = self.group_name(e.get("value"))
                    self._emit("ticket_group_changed", ts, who, object_id, group, sid,
                               **{"from": self.group_name(e.get("previous_value")), "to": new_group})
                    group = new_group
                elif name == "assignee_id" and e.get("value") not in (None, ""):
                    self._emit("ticket_assigned", ts, who, object_id, group, sid)
                elif name == "priority" and e.get("value"):
                    self._emit("ticket_priority_changed", ts, who, object_id, group, sid, to=e.get("value"))

    def _emit(self, activity, ts, actor, object_id, team, sid, **attrs) -> None:
        self.events += 1
        self.writer.event(f"{SOURCE}:{object_id.split(':', 1)[1]}:{sid}", SOURCE, activity, ts, actor,
                          object_id, team=team, attributes=attrs, source_event_id=sid)


def _user_ids(audits: list[dict]) -> set:
    ids = set()
    for a in audits:
        ids.add(a.get("author_id"))
        for e in a.get("events") or []:
            if "author_id" in e:
                ids.add(e["author_id"])
    return ids


# Fields the importer reads from a ticket or audit event. Everything else is ignored, and
# content fields (subject, description, comment bodies, requester details) are never read.
FIELDS_READ = {
    "ticket": ["id", "created_at", "group_id", "status", "type", "via.channel"],
    "audit": ["id", "created_at", "author_id", "via"],
    "event": ["id", "type", "field_name", "value", "previous_value", "public", "author_id", "via"],
    "event_fields": ["status", "group_id", "assignee_id", "tags", "priority"],
    "never": ["subject", "description", "comment body", "attachments", "requester name/email",
              "custom fields", "satisfaction ratings"],
}


def plan_zendesk(client: ZendeskClient, *, since: datetime | None = None, days: int = 90,
                 progress: Callable[[str], None] | None = None) -> dict:
    """Dry run: check access, count the tickets an import would read, and show what would be
    read from one ticket. Writes nothing."""
    since = since or datetime.now(timezone.utc).replace(tzinfo=None) - timedelta(days=days)
    groups = client.groups()
    tickets = pages = 0
    sample: dict | None = None
    for page in client.ticket_pages(since):
        pages += 1
        live = [t for t in page.get("tickets", []) if t.get("status") != "deleted"]
        tickets += len(live)
        if sample is None and live:
            t = live[0]
            audits = list(client.audits(t["id"]))
            seen = sorted({e.get("field_name") for a in audits for e in a.get("events") or []
                           if e.get("type") in ("Create", "Change") and e.get("field_name")})
            sample = {"ticket_id": t["id"], "audits": len(audits),
                      "change_fields_seen": seen,
                      "change_fields_used": [f for f in seen if f in FIELDS_READ["event_fields"]]}
        if progress:
            progress(f"page {pages}: {tickets} tickets so far")
    # One request per audit page plus one per 100 users; the incremental export is 10/min.
    requests = pages + tickets + max(1, tickets // 50)
    return {
        "source": SOURCE, "since": since.isoformat(), "groups": len(groups), "tickets": tickets,
        "export_pages": pages, "estimated_requests": requests,
        "estimated_minutes": round(max(pages / 10, requests / 400), 1),
        "sample": sample, "fields_read": FIELDS_READ, "writes": 0,
    }


def _save_progress(con, tenant_id, cursor, since, tickets, events, started) -> None:
    now = datetime.now(timezone.utc).replace(tzinfo=None)
    con.execute("INSERT OR REPLACE INTO import_progress VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                [tenant_id, SOURCE, cursor, since, tickets, events, started, now])


def pending_import(con, tenant_id: str) -> dict | None:
    row = con.execute("SELECT cursor, since, tickets, events, started_at FROM import_progress "
                      "WHERE tenant_id = ? AND source = ?", [tenant_id, SOURCE]).fetchone()
    if not row:
        return None
    return dict(zip(("cursor", "since", "tickets", "events", "started_at"), row))


def import_zendesk(con: duckdb.DuckDBPyConnection, tenant_id: str, client: ZendeskClient, key: bytes, *,
                   since: datetime | None = None, days: int = 90, resume: bool = False,
                   progress: Callable[[str], None] | None = None) -> dict:
    started = datetime.now(timezone.utc).replace(tzinfo=None)
    t0 = time.monotonic()
    cursor = None
    tickets = events_before = 0
    if resume and (pending := pending_import(con, tenant_id)):
        cursor, since = pending["cursor"], pending["since"]
        tickets, events_before, started = pending["tickets"], pending["events"], pending["started_at"]
        if progress:
            progress(f"resuming after {tickets} tickets")
    since = since or started - timedelta(days=days)
    writer = EventWriter(con, tenant_id)
    for status, category in STATUS_CATEGORIES.items():
        writer.status_category(SOURCE, status, category)
    mapper = Mapper(writer, key, client.groups())
    mapper.events = events_before
    pages = 0
    for page in client.ticket_pages(since, cursor):
        pages += 1
        batch = [(t, list(client.audits(t["id"]))) for t in page.get("tickets", []) if t.get("status") != "deleted"]
        mapper.roles.update(client.roles({u for _, audits in batch for u in _user_ids(audits)} - set(mapper.roles)))
        for ticket, audits in batch:
            mapper.ticket(ticket, audits)
        tickets += len(batch)
        writer.flush()
        if page.get("after_url") and not page.get("end_of_stream"):
            _save_progress(con, tenant_id, page["after_url"], since, tickets, mapper.events, started)
        if progress:
            elapsed = time.monotonic() - t0
            progress(f"page {pages}: {tickets} tickets, {mapper.events} events, {elapsed:.0f}s elapsed")
    writer.flush()
    con.execute("DELETE FROM import_progress WHERE tenant_id = ? AND source = ?", [tenant_id, SOURCE])
    con.execute("INSERT OR REPLACE INTO sync_state VALUES (?, ?, ?, 'backfill')",
                [tenant_id, SOURCE, datetime.now(timezone.utc).replace(tzinfo=None)])
    return {"source": SOURCE, "since": since.isoformat(), "tickets": tickets, "events": mapper.events,
            "pages": pages, "resumed": cursor is not None}
