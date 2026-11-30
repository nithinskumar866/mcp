from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone

LOW_SAMPLE_THRESHOLD = 10


class InvalidQuery(ValueError):
    """Raised for bad tool arguments; surfaced to the client as a tool error."""


@dataclass(frozen=True)
class Window:
    start: datetime
    end: datetime  # exclusive

    def as_dict(self) -> dict:
        return {"start": self.start.isoformat(), "end": self.end.isoformat(), "end_exclusive": True}


def _parse(value: str, name: str) -> datetime:
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError as exc:
        raise InvalidQuery(f"{name} must be an ISO-8601 date or datetime, got {value!r}") from exc
    if parsed.tzinfo is not None:
        parsed = parsed.astimezone(timezone.utc).replace(tzinfo=None)
    return parsed


def resolve_window(
    days: int | None = 30, start: str | None = None, end: str | None = None, now: datetime | None = None
) -> Window:
    """Resolve a time window. Explicit start/end win over `days` (which counts back from end)."""
    end_dt = _parse(end, "end") if end else (now or datetime.now(timezone.utc).replace(tzinfo=None))
    if start:
        start_dt = _parse(start, "start")
    else:
        if not days or days < 1:
            raise InvalidQuery("days must be >= 1 when start is not given")
        start_dt = end_dt - timedelta(days=days)
    if start_dt >= end_dt:
        raise InvalidQuery("start must be before end")
    return Window(start_dt, end_dt)


def envelope(data, *, window: Window, method: str, sample_size: int, notes: list[str] | None = None,
             suppressed_groups: int = 0, extra_meta: dict | None = None) -> dict:
    """Standard response shape. Every number WorkTrace returns carries its provenance."""
    notes = list(notes or [])
    if sample_size < LOW_SAMPLE_THRESHOLD:
        notes.append(f"Low sample size ({sample_size}); treat figures as indicative only.")
    if suppressed_groups:
        notes.append(
            f"{suppressed_groups} group(s) suppressed because they involve too few people "
            "to report without identifying individuals."
        )
    return {
        "data": data,
        "meta": {
            "basis": "measured",  # derived from recorded events; never an estimate
            "window": window.as_dict(),
            "sample_size": sample_size,
            "method": method,
            "suppressed_groups": suppressed_groups,
            **(extra_meta or {}),
            "notes": notes,
        },
    }


def jsonable(value):
    if isinstance(value, (datetime, date)):
        return value.isoformat()
    if isinstance(value, float):
        return round(value, 2)
    return value


def clean_rows(rows: list[dict]) -> list[dict]:
    return [{k: jsonable(v) for k, v in row.items()} for row in rows]


def scope_human_count(con, tenant_id: str, window: Window, entity: str, teams: list[str] | None) -> int:
    """Distinct staff (not bots, not customers) behind a whole result scope (entity + teams + window)."""
    sql = """
        SELECT COUNT(DISTINCT e.actor_id)
        FROM events e
        JOIN actors a ON a.tenant_id = e.tenant_id AND a.actor_id = e.actor_id
        JOIN event_objects eo ON eo.tenant_id = e.tenant_id AND eo.event_id = e.event_id
                             AND eo.qualifier = 'subject'
        JOIN objects o ON o.tenant_id = eo.tenant_id AND o.object_id = eo.object_id
        WHERE e.tenant_id = ? AND o.object_type = ? AND NOT a.is_bot AND NOT a.is_external
          AND e.ts >= ? AND e.ts < ?
    """
    params: list = [tenant_id, entity, window.start, window.end]
    if teams:
        sql += f" AND e.team IN ({', '.join('?' * len(teams))})"
        params.extend(teams)
    return con.execute(sql, params).fetchone()[0]


def suppressed_scope(window: Window, humans: int) -> dict:
    """Envelope returned instead of data when a whole scope involves 1..k-1 people."""
    return envelope(None, window=window, method="privacy suppression", sample_size=0,
                    notes=["Result withheld: this scope involves too few people to report without "
                           "identifying individuals. Widen the team filter or the time window."],
                    suppressed_groups=1)
