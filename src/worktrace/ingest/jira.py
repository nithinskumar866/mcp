"""Jira importer (REST API v2: Jira Server / Data Center, e.g. issues.apache.org/jira).

Backfills issues updated since a given time, with their full changelog, and maps them to
canonical events:

  issue created          -> issue_created         (attributes.status = initial status)
  changelog: status      -> issue_status_changed  (attributes.from / attributes.to)
  changelog: assignee    -> issue_assigned        (only when assigned to someone)
  changelog: labels      -> issue_label_added     (one event per added label)
  changelog: resolution  -> issue_resolved        (when a resolution is set)

Status categories (new / indeterminate / done) come from Jira itself, so "done" is whatever
the project's workflow says it is. Team = the issue's first component. Identities are
pseudonymised before storage; display names and emails are never stored.

Event ids are derived from Jira ids, so re-importing overlapping windows is idempotent.
"""

from __future__ import annotations

import os
import re
import time
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone

import duckdb
import httpx

from worktrace.ingest.correlate import correlate
from worktrace.ingest.store import EventWriter
from worktrace.privacy import pseudonymize

SOURCE = "jira"
NO_COMPONENT = "(no component)"
FIELDS = "summary,status,created,issuetype,reporter,components,priority"
PROJECT_KEY = re.compile(r"^[A-Z][A-Z0-9_]{0,19}$")
DEFAULT_BOT_PATTERN = re.compile(r"(bot\b|bot$|^bot|jenkins|hudson|automation)", re.IGNORECASE)
USER_AGENT = "worktrace-importer/0.1"


class JiraError(RuntimeError):
    pass


def parse_ts(value: str) -> datetime:
    """Jira timestamps look like 2026-09-09T06:45:28.926+0000. Returns naive UTC."""
    return datetime.strptime(value, "%Y-%m-%dT%H:%M:%S.%f%z").astimezone(timezone.utc).replace(tzinfo=None)


# --------------------------------------------------------------------------- client


class JiraClient:
    def __init__(self, base_url: str, *, transport: httpx.BaseTransport | None = None,
                 max_retries: int = 5, sleep: Callable[[float], None] = time.sleep) -> None:
        headers = {"Accept": "application/json", "User-Agent": USER_AGENT}
        auth = None
        if token := os.environ.get("JIRA_PAT"):
            headers["Authorization"] = f"Bearer {token}"
        elif os.environ.get("JIRA_EMAIL") and os.environ.get("JIRA_API_TOKEN"):
            auth = (os.environ["JIRA_EMAIL"], os.environ["JIRA_API_TOKEN"])
        self.http = httpx.Client(base_url=base_url.rstrip("/") + "/rest/api/2", headers=headers,
                                 auth=auth, timeout=60, transport=transport)
        self.max_retries = max_retries
        self.sleep = sleep

    def close(self) -> None:
        self.http.close()

    def get(self, path: str, params: dict | None = None) -> dict | list:
        for attempt in range(self.max_retries + 1):
            try:
                r = self.http.get(path, params=params)
            except httpx.TransportError as exc:
                if attempt == self.max_retries:
                    raise JiraError(f"Network error calling Jira {path}: {exc}") from exc
                self.sleep(2 ** attempt)
                continue
            if r.status_code == 429 or r.status_code >= 500:
                if attempt == self.max_retries:
                    break
                retry_after = r.headers.get("Retry-After")
                self.sleep(float(retry_after) if retry_after and retry_after.isdigit() else 2 ** attempt)
                continue
            if r.status_code in (401, 403):
                raise JiraError(f"Jira refused access ({r.status_code}). For private sites set JIRA_PAT, "
                                "or JIRA_EMAIL and JIRA_API_TOKEN.")
            if r.status_code >= 400:
                raise JiraError(f"Jira {path} returned {r.status_code}: {r.text[:300]}")
            return r.json()
        raise JiraError(f"Jira {path} kept failing ({r.status_code}) after {self.max_retries} retries")

    def status_categories(self, project: str) -> dict[str, str]:
        out: dict[str, str] = {}
        for issue_type in self.get(f"/project/{project}/statuses"):
            for status in issue_type["statuses"]:
                out[status["name"]] = status["statusCategory"]["key"]
        return out

    def search(self, jql: str, page_size: int = 100) -> Iterator[tuple[list[dict], int]]:
        start = 0
        while True:
            page = self.get("/search", {"jql": jql, "startAt": start, "maxResults": page_size,
                                        "expand": "changelog", "fields": FIELDS})
            issues = page.get("issues", [])
            for issue in issues:
                cl = issue.get("changelog") or {}
                if cl.get("total", 0) > len(cl.get("histories", [])):
                    issue["changelog"] = self.full_changelog(issue["key"])
            yield issues, page.get("total", 0)
            start += len(issues)
            if not issues or start >= page.get("total", 0):
                return

    def full_changelog(self, key: str) -> dict:
        return self.get(f"/issue/{key}", {"expand": "changelog", "fields": "status"})["changelog"]


# --------------------------------------------------------------------------- mapping


@dataclass
class Mapper:
    writer: EventWriter
    pseudonym_key: bytes
    bot_pattern: re.Pattern = DEFAULT_BOT_PATTERN

    def actor(self, user: dict | None) -> str:
        identity = (user or {}).get("key") or (user or {}).get("name") or "anonymous"
        actor_id = pseudonymize(self.pseudonym_key, SOURCE, identity)
        is_bot = bool(self.bot_pattern.search((user or {}).get("name") or ""))
        return self.writer.actor(actor_id, SOURCE, None, is_bot=is_bot)

    def issue(self, issue: dict) -> int:
        f = issue["fields"]
        components = f.get("components") or []
        team = components[0]["name"] if components else NO_COMPONENT
        object_id = f"jira:{issue['id']}"
        created = parse_ts(f["created"])
        histories = sorted((issue.get("changelog") or {}).get("histories", []),
                           key=lambda h: (parse_ts(h["created"]), int(h["id"])))

        status_items = [it for h in histories for it in h["items"] if it.get("field") == "status"]
        initial_status = status_items[0]["fromString"] if status_items else f["status"]["name"]

        self.writer.object(object_id, "jira_issue", SOURCE, issue["key"], created,
                           title=f.get("summary"), team=team,
                           attributes={"issue_type": (f.get("issuetype") or {}).get("name"),
                                       "priority": (f.get("priority") or {}).get("name"),
                                       "components": [c["name"] for c in components]})
        n = 0

        def emit(activity: str, ts: datetime, actor: str, source_event_id: str, **attrs) -> None:
            nonlocal n
            n += 1
            self.writer.event(f"jira:{issue['id']}:{source_event_id}", SOURCE, activity, ts, actor,
                              object_id, team=team, attributes=attrs, source_event_id=source_event_id)

        emit("issue_created", created, self.actor(f.get("reporter")), "created", status=initial_status)
        for h in histories:
            ts, actor = parse_ts(h["created"]), self.actor(h.get("author"))
            for idx, it in enumerate(h["items"]):
                sid, field = f"{h['id']}:{idx}", it.get("field")
                if field == "status":
                    emit("issue_status_changed", ts, actor, sid,
                         **{"from": it.get("fromString"), "to": it.get("toString")})
                elif field == "assignee" and it.get("to"):
                    emit("issue_assigned", ts, actor, sid)
                elif field == "labels":
                    before = set((it.get("fromString") or "").split())
                    for label in sorted(set((it.get("toString") or "").split()) - before):
                        emit("issue_label_added", ts, actor, f"{sid}:{label}", label=label)
                elif field == "resolution" and it.get("toString"):
                    emit("issue_resolved", ts, actor, sid, resolution=it.get("toString"))
        return n


# --------------------------------------------------------------------------- import


def import_jira(
    con: duckdb.DuckDBPyConnection,
    tenant_id: str,
    client: JiraClient,
    project: str,
    pseudonym_key: bytes,
    *,
    since: datetime | None = None,
    days: int = 90,
    progress: Callable[[int, int], None] | None = None,
) -> dict:
    if not PROJECT_KEY.match(project):
        raise JiraError(f"Invalid Jira project key {project!r}")
    started = datetime.now(timezone.utc).replace(tzinfo=None)
    if since is None:
        since = started - timedelta(days=days)

    writer = EventWriter(con, tenant_id)
    categories = client.status_categories(project)
    for status, category in categories.items():
        writer.status_category(SOURCE, status, category)

    mapper = Mapper(writer, pseudonym_key)
    jql = f'project = "{project}" AND updated >= "{since:%Y/%m/%d %H:%M}" ORDER BY updated ASC'
    issues = events = 0
    for page, total in client.search(jql):
        for issue in page:
            events += mapper.issue(issue)
        issues += len(page)
        writer.flush()  # commit per page: an interrupted import keeps what it fetched
        if progress:
            progress(issues, total)

    con.execute("INSERT OR REPLACE INTO sync_state VALUES (?, ?, ?, 'backfill')", [tenant_id, SOURCE, started])
    return {
        "project": project,
        "since": since.isoformat(),
        "issues": issues,
        "events": events,
        "status_categories": categories,
        "correlation": correlate(con, tenant_id),
    }


def last_sync(con: duckdb.DuckDBPyConnection, tenant_id: str, source: str = SOURCE) -> datetime | None:
    row = con.execute("SELECT last_synced_at FROM sync_state WHERE tenant_id = ? AND source = ?",
                      [tenant_id, source]).fetchone()
    return row[0] if row else None
