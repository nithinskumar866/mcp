"""Buffered writer for the canonical event store. All connectors write through this."""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from datetime import datetime

import duckdb

from worktrace.schema import ACTIVITIES, STATUS_CATEGORIES


@dataclass
class EventWriter:
    con: duckdb.DuckDBPyConnection
    tenant_id: str
    _actors: dict[str, tuple] = field(default_factory=dict)
    _objects: list[tuple] = field(default_factory=list)
    _events: list[tuple] = field(default_factory=list)
    _event_objects: list[tuple] = field(default_factory=list)
    _status_map: dict[tuple[str, str], tuple] = field(default_factory=dict)
    _refs: dict[tuple[str, str, str], tuple] = field(default_factory=dict)

    def actor(self, actor_id: str, source: str, team: str | None, is_bot: bool = False,
              is_external: bool = False) -> str:
        self._actors[actor_id] = (self.tenant_id, actor_id, source, team, is_bot, is_external)
        return actor_id

    def object(
        self,
        object_id: str,
        object_type: str,
        source: str,
        external_key: str,
        created_at: datetime,
        *,
        title: str | None = None,
        team: str | None = None,
        attributes: dict | None = None,
    ) -> str:
        self._objects.append(
            (self.tenant_id, object_id, object_type, source, external_key, title, team,
             created_at, json.dumps(attributes or {}))
        )
        return object_id

    def event(
        self,
        event_id: str,
        source: str,
        activity: str,
        ts: datetime,
        actor_id: str,
        subject_object_id: str,
        *,
        team: str | None = None,
        attributes: dict | None = None,
        related: dict[str, str] | None = None,
        source_event_id: str | None = None,
    ) -> None:
        if activity not in ACTIVITIES:
            raise ValueError(f"Unknown canonical activity {activity!r}")
        self._events.append(
            (self.tenant_id, event_id, source, source_event_id or event_id, activity, ts,
             actor_id, team, json.dumps(attributes or {}))
        )
        self._event_objects.append((self.tenant_id, event_id, subject_object_id, "subject"))
        for object_id, qualifier in (related or {}).items():
            self._event_objects.append((self.tenant_id, event_id, object_id, qualifier))

    def status_category(self, source: str, status: str, category: str) -> None:
        if category not in STATUS_CATEGORIES:
            raise ValueError(f"Unknown status category {category!r}")
        self._status_map[(source, status)] = (self.tenant_id, source, status, category)

    def ref(self, source: str, kind: str, name: str, external_id: str) -> None:
        """Remember the source's id for a name WorkTrace reports (groups, statuses). Never people."""
        self._refs[(source, kind, name)] = (self.tenant_id, source, kind, name, str(external_id))

    def flush(self) -> dict[str, int]:
        counts = {
            "actors": len(self._actors),
            "objects": len(self._objects),
            "events": len(self._events),
        }
        self.con.execute("BEGIN")
        try:
            self._bulk("actors", list(self._actors.values()))
            self._bulk("objects", self._objects)
            self._bulk("events", self._events)
            self._bulk("event_objects", self._event_objects)
            self._bulk("status_map", list(self._status_map.values()))
            self._bulk("source_refs", list(self._refs.values()))
            self.con.execute("COMMIT")
        except Exception:
            self.con.execute("ROLLBACK")
            raise
        self._actors.clear()
        self._objects.clear()
        self._events.clear()
        self._event_objects.clear()
        self._status_map.clear()
        self._refs.clear()
        return counts

    def _bulk(self, table: str, rows: list[tuple], chunk: int = 500) -> None:
        """Upsert rows with multi-row VALUES statements (executemany is per-row and slow in DuckDB)."""
        if not rows:
            return
        placeholder = "(" + ", ".join("?" * len(rows[0])) + ")"
        for i in range(0, len(rows), chunk):
            part = rows[i : i + chunk]
            self.con.execute(
                f"INSERT OR REPLACE INTO {table} VALUES {', '.join([placeholder] * len(part))}",
                [v for row in part for v in row],
            )


TENANT_TABLES = ("event_objects", "events", "objects", "object_links", "actors", "status_map",
                 "source_refs", "decisions", "import_progress", "sync_state")


def delete_tenant(con: duckdb.DuckDBPyConnection, tenant_id: str) -> dict[str, int]:
    """Remove every row belonging to a tenant, in one transaction. Returns rows deleted per table."""
    counts: dict[str, int] = {}
    con.execute("BEGIN")
    try:
        for table in TENANT_TABLES:
            counts[table] = con.execute(f"SELECT COUNT(*) FROM {table} WHERE tenant_id = ?", [tenant_id]).fetchone()[0]
            con.execute(f"DELETE FROM {table} WHERE tenant_id = ?", [tenant_id])
        con.execute("COMMIT")
    except Exception:
        con.execute("ROLLBACK")
        raise
    return counts
