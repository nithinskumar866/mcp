"""query_activity: filtered, grouped counts over the canonical event log."""

from __future__ import annotations

from typing import Literal

import duckdb

from worktrace.analytics.common import InvalidQuery, Window, clean_rows, envelope
from worktrace.db import rows_as_dicts
from worktrace.privacy import suppress_small_groups

GroupBy = Literal["activity", "source", "team", "object_type", "day", "week"]

# Deliberately no actor dimension: WorkTrace never groups by person.
_GROUP_EXPR: dict[str, str] = {
    "activity": "e.activity",
    "source": "e.source",
    "team": "e.team",
    "object_type": "o.object_type",
    "day": "CAST(date_trunc('day', e.ts) AS DATE)",
    "week": "CAST(date_trunc('week', e.ts) AS DATE)",
}


def query_activity(
    con: duckdb.DuckDBPyConnection,
    tenant_id: str,
    window: Window,
    *,
    group_by: list[str] | None = None,
    sources: list[str] | None = None,
    activities: list[str] | None = None,
    teams: list[str] | None = None,
    object_types: list[str] | None = None,
    include_bots: bool = False,
    limit: int = 200,
    min_group_size: int = 3,
) -> dict:
    group_by = list(dict.fromkeys(group_by or []))
    unknown = [g for g in group_by if g not in _GROUP_EXPR]
    if unknown:
        raise InvalidQuery(f"Unsupported group_by {unknown}; allowed: {sorted(_GROUP_EXPR)}")
    if not 1 <= limit <= 5000:
        raise InvalidQuery("limit must be between 1 and 5000")

    where = ["e.tenant_id = ?", "e.ts >= ?", "e.ts < ?"]
    params: list = [tenant_id, window.start, window.end]
    for column, values in (("e.source", sources), ("e.activity", activities),
                           ("e.team", teams), ("o.object_type", object_types)):
        if values:
            where.append(f"{column} IN ({', '.join('?' * len(values))})")
            params.extend(values)
    if not include_bots:
        where.append("NOT a.is_bot")

    select_groups = [f"{_GROUP_EXPR[g]} AS {g}" for g in group_by]
    group_clause = f"GROUP BY {', '.join(_GROUP_EXPR[g] for g in group_by)}" if group_by else ""
    order_clause = (
        f"ORDER BY {', '.join(group_by)}" if any(g in ("day", "week") for g in group_by)
        else "ORDER BY events DESC"
    )
    sql = f"""
        SELECT {', '.join(select_groups + [''])}
               COUNT(*)                                   AS events,
               COUNT(DISTINCT eo.object_id)               AS objects,
               COUNT(DISTINCT e.actor_id) FILTER (WHERE NOT a.is_bot AND NOT a.is_external) AS _human_actors
        FROM events e
        JOIN actors a         ON a.tenant_id = e.tenant_id AND a.actor_id = e.actor_id
        JOIN event_objects eo ON eo.tenant_id = e.tenant_id AND eo.event_id = e.event_id
                             AND eo.qualifier = 'subject'
        JOIN objects o        ON o.tenant_id = eo.tenant_id AND o.object_id = eo.object_id
        WHERE {' AND '.join(where)}
        {group_clause}
        {order_clause}
    """
    rows = rows_as_dicts(con.execute(sql, params))
    total_events = sum(r["events"] for r in rows)
    if not group_by and rows and rows[0]["events"] == 0:
        rows = []
    rows, suppressed = suppress_small_groups(rows, min_group_size)
    truncated = len(rows) > limit
    rows = rows[:limit]

    notes = []
    if truncated:
        notes.append(f"Result truncated to {limit} rows; narrow filters or coarsen group_by.")
    if not include_bots:
        notes.append("Bot/automation actors excluded (include_bots=false).")
    return envelope(
        clean_rows(rows),
        window=window,
        method="Count of canonical events whose timestamp falls in the window, grouped as requested. "
               "'objects' = distinct work items (issues, PRs) the events were about.",
        sample_size=total_events,
        notes=notes,
        suppressed_groups=suppressed,
        extra_meta={"group_by": group_by, "truncated": truncated},
    )
