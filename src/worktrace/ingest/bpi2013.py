"""Importer for the public BPI Challenge 2013 incident log (Volvo IT, 2010-2012).

Dataset: "BPI Challenge 2013, incidents", 4TU.ResearchData, doi:10.4121/uuid:500573e6-accc-4b0c-9576-aa5468b10cee,
4TU General Terms of Use. It is real IT-support data and is used here only to validate the support
analytics; it is read from a local file and never redistributed.

XES layout: one trace per incident (concept:name = SR number); each event has
  concept:name           status       Accepted | Queued | Completed | Unmatched
  lifecycle:transition   sub status   In Progress, Awaiting Assignment, Wait - User, Resolved, Closed, ...
  org:group              support team handling the incident at that moment
  org:resource           owner first name (personal data: pseudonymised, never stored)

Mapping: the sub status is the ticket status; a change of org:group is a reassignment.
"""

from __future__ import annotations

import gzip
import xml.etree.ElementTree as ET
from collections.abc import Callable, Iterator
from datetime import datetime, timezone
from pathlib import Path

import duckdb

from worktrace.ingest.store import EventWriter
from worktrace.privacy import pseudonymize

SOURCE = "bpi2013"
NS = "{http://www.xes-standard.org/}"
# Sub status -> category. "Wait - User/Customer/Vendor" is time waiting outside the team.
STATUS_CATEGORIES = {
    "Awaiting Assignment": "indeterminate",  # in a support team's queue
    "Assigned": "indeterminate",
    "In Progress": "indeterminate",
    "Wait": "indeterminate",                 # unspecified: not assumed to be external
    "Wait - Implementation": "indeterminate",
    "Wait - User": "waiting",
    "Wait - Customer": "waiting",
    "Wait - Vendor": "waiting",
    "Unmatched": "indeterminate",
    "In Call": "done",                       # only seen as Completed - In Call: solved during the call
    "Resolved": "done",
    "Closed": "done",
    "Cancelled": "done",
}
UNKNOWN_RESOURCE = "-"


def _ts(value: str) -> datetime:
    return datetime.fromisoformat(value).astimezone(timezone.utc).replace(tzinfo=None)


def read_traces(path: Path) -> Iterator[tuple[str, list[dict]]]:
    opener = gzip.open if str(path).endswith(".gz") else open
    with opener(path, "rb") as fh:
        for _, el in ET.iterparse(fh, events=("end",)):
            if el.tag != NS + "trace":
                continue
            case_id = next((a.get("value") for a in el if a.tag == NS + "string"
                            and a.get("key") == "concept:name"), None)
            events = []
            for ev in el.findall(NS + "event"):
                events.append({a.get("key"): a.get("value") for a in ev})
            el.clear()
            if case_id and events:
                yield case_id, events


def import_bpi2013(con: duckdb.DuckDBPyConnection, tenant_id: str, path: Path, key: bytes,
                   progress: Callable[[int], None] | None = None) -> dict:
    writer = EventWriter(con, tenant_id)
    for status, category in STATUS_CATEGORIES.items():
        writer.status_category(SOURCE, status, category)
    unknown_statuses: set[str] = set()
    actors: dict[str, str] = {}
    tickets = events = 0

    def actor(name: str | None) -> str:
        name = name or UNKNOWN_RESOURCE
        if name not in actors:
            actors[name] = writer.actor(pseudonymize(key, SOURCE, name), SOURCE, None)
        return actors[name]

    for case_id, evs in read_traces(path):
        evs.sort(key=lambda e: e["time:timestamp"])
        object_id = f"{SOURCE}:{case_id}"
        first = evs[0]
        status, group = first.get("lifecycle:transition"), first.get("org:group")
        writer.object(object_id, "support_ticket", SOURCE, case_id, _ts(first["time:timestamp"]), title=None,
                      team=evs[-1].get("org:group"),
                      attributes={"impact": first.get("impact"), "product": first.get("product")})
        writer.event(f"{object_id}:0", SOURCE, "ticket_created", _ts(first["time:timestamp"]),
                     actor(first.get("org:resource")), object_id, team=group, attributes={"status": status},
                     source_event_id=f"{case_id}:0")
        events += 1
        for i, e in enumerate(evs[1:], start=1):
            ts, who = _ts(e["time:timestamp"]), actor(e.get("org:resource"))
            new_group, new_status = e.get("org:group"), e.get("lifecycle:transition")
            if new_group and new_group != group:
                writer.event(f"{object_id}:{i}:g", SOURCE, "ticket_group_changed", ts, who, object_id,
                             team=new_group, attributes={"from": group, "to": new_group},
                             source_event_id=f"{case_id}:{i}:g")
                group = new_group
                events += 1
            if new_status and new_status != status:
                writer.event(f"{object_id}:{i}:s", SOURCE, "ticket_status_changed", ts, who, object_id,
                             team=group, attributes={"from": status, "to": new_status},
                             source_event_id=f"{case_id}:{i}:s")
                status = new_status
                events += 1
            if new_status not in STATUS_CATEGORIES:
                unknown_statuses.add(new_status)
        tickets += 1
        if tickets % 1000 == 0:
            writer.flush()
            if progress:
                progress(tickets)
    writer.flush()
    last = con.execute("SELECT MAX(ts) FROM events WHERE tenant_id = ? AND source = ?",
                       [tenant_id, SOURCE]).fetchone()[0]
    con.execute("INSERT OR REPLACE INTO sync_state VALUES (?, ?, ?, 'backfill')", [tenant_id, SOURCE, last])
    return {"source": SOURCE, "tickets": tickets, "events": events, "people": len(actors),
            "unmapped_statuses": sorted(s for s in unknown_statuses if s)}
