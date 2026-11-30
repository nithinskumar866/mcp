"""get_cycle_time: elapsed-time statistics for completed work items.

These are *elapsed* (calendar) durations reconstructed from event timestamps.
They are not effort / hands-on time, which event logs cannot observe.
"""

from __future__ import annotations

from typing import Literal

import duckdb

from worktrace.analytics.common import (
    InvalidQuery,
    Window,
    envelope,
    jsonable,
    scope_human_count,
    suppressed_scope,
)
from worktrace.db import rows_as_dicts
from worktrace.schema import STATUS_WORKFLOWS

Entity = Literal["jira_issue", "github_pr", "support_ticket"]

_SUBJECT_EVENTS = """
    FROM events e
    JOIN event_objects eo ON eo.tenant_id = e.tenant_id AND eo.event_id = e.event_id
                         AND eo.qualifier = 'subject'
    JOIN actors a         ON a.tenant_id = e.tenant_id AND a.actor_id = e.actor_id
"""

# Shared by every status-workflow entity (Jira issues, support tickets). {object_type},
# {created} and {changed} are filled from STATUS_WORKFLOWS (constants, never user input).
_STATUS_CTES = f"""
done_status AS (
    SELECT source, status FROM status_map WHERE tenant_id = $tenant AND category = 'done'
),
items AS (
    SELECT object_id, source, team, created_at FROM objects
    WHERE tenant_id = $tenant AND object_type = '{{object_type}}' AND created_at < $end {{team_filter}}
),
st AS (
    SELECT eo.object_id, i.source, e.ts, e.event_id,
           CASE e.activity WHEN '{{created}}' THEN 0 ELSE 1 END AS ord,
           CASE e.activity WHEN '{{created}}' THEN json_extract_string(e.attributes, '$.status')
                ELSE json_extract_string(e.attributes, '$.to') END AS status,
           json_extract_string(e.attributes, '$.from') AS from_status
    {_SUBJECT_EVENTS}
    JOIN items i ON i.object_id = eo.object_id
    WHERE e.tenant_id = $tenant AND e.ts < $end
      AND e.activity IN ('{{created}}', '{{changed}}')
),
seq AS (
    SELECT st.*,
           EXISTS (SELECT 1 FROM done_status d WHERE d.source = st.source AND d.status = st.status) AS is_done,
           EXISTS (SELECT 1 FROM done_status d WHERE d.source = st.source AND d.status = st.from_status)
               AS from_done,
           LEAD(ts) OVER w AS next_ts,
           ROW_NUMBER() OVER w AS pos,
           COUNT(*) OVER (PARTITION BY object_id) AS n_pos
    FROM st
    WINDOW w AS (PARTITION BY object_id ORDER BY ts, ord, event_id)
),
-- Completed = the status as of window end is a done-category status, and the item *entered*
-- done (first done status after its last open status, so Resolved -> Closed does not extend
-- lead time) inside the window.
last_open AS (
    SELECT object_id, MAX(pos) AS pos FROM seq WHERE NOT is_done GROUP BY 1
),
completed AS (
    SELECT s.object_id, s.ts AS done_ts
    FROM seq s JOIN last_open lo ON lo.object_id = s.object_id AND s.pos = lo.pos + 1
    WHERE s.is_done
      AND s.object_id IN (SELECT object_id FROM seq WHERE pos = n_pos AND is_done)
      AND s.ts >= $start
),
item_metrics AS (
    SELECT c.object_id, i.team, 'lead_time' AS metric,
           date_diff('second', i.created_at, c.done_ts) / 3600.0 AS hours
    FROM completed c JOIN items i USING (object_id)
    UNION ALL
    SELECT s.object_id, i.team, 'stage:' || s.status AS metric,
           SUM(date_diff('second', s.ts, s.next_ts)) / 3600.0 AS hours
    FROM seq s JOIN completed c USING (object_id) JOIN items i USING (object_id)
    WHERE s.next_ts IS NOT NULL AND s.next_ts <= c.done_ts AND NOT s.is_done
    GROUP BY 1, 2, 3
    {{extra_metrics}}
)
"""

_FIRST_RESPONSE = """
    UNION ALL
    SELECT c.object_id, i.team, 'time_to_first_response',
           date_diff('second', i.created_at, MIN(e.ts)) / 3600.0
    FROM completed c JOIN items i USING (object_id)
    JOIN event_objects eo ON eo.tenant_id = $tenant AND eo.object_id = c.object_id AND eo.qualifier = 'subject'
    JOIN events e ON e.tenant_id = $tenant AND e.event_id = eo.event_id
    JOIN actors a ON a.tenant_id = $tenant AND a.actor_id = e.actor_id
    WHERE e.activity = 'ticket_replied' AND NOT a.is_bot AND NOT a.is_external AND e.ts <= c.done_ts
    GROUP BY c.object_id, i.team, i.created_at
"""

_PR_CTES = f"""
items AS (
    SELECT object_id, team, created_at FROM objects
    WHERE tenant_id = $tenant AND object_type = 'github_pr' AND created_at < $end {{team_filter}}
),
pev AS (
    SELECT eo.object_id, e.activity, e.ts, e.actor_id, a.is_bot,
           json_extract_string(e.attributes, '$.state') AS state
    {_SUBJECT_EVENTS}
    JOIN items i ON i.object_id = eo.object_id
    WHERE e.tenant_id = $tenant AND e.ts < $end
),
opened AS (
    SELECT object_id, MIN(ts) AS opened_ts, arg_min(actor_id, ts) AS author
    FROM pev WHERE activity = 'pr_opened' GROUP BY 1
),
completed AS (
    SELECT object_id, MIN(ts) AS done_ts FROM pev WHERE activity = 'pr_merged'
    GROUP BY 1 HAVING MIN(ts) >= $start
),
first_review AS (
    SELECT p.object_id, MIN(p.ts) AS review_ts
    FROM pev p JOIN opened o USING (object_id)
    WHERE p.activity = 'pr_reviewed' AND NOT p.is_bot AND p.actor_id <> o.author
    GROUP BY 1
),
approval AS (
    SELECT p.object_id, MAX(p.ts) AS approval_ts
    FROM pev p JOIN opened o USING (object_id) JOIN completed c USING (object_id)
    WHERE p.activity = 'pr_reviewed' AND p.state = 'approved' AND NOT p.is_bot
      AND p.actor_id <> o.author AND p.ts <= c.done_ts
    GROUP BY 1
),
-- Milestones of each merged PR; stages partition opened -> merged exactly.
marks AS (
    SELECT c.object_id, o.opened_ts, c.done_ts,
           CASE WHEN f.review_ts <= c.done_ts THEN f.review_ts END AS review_ts,
           CASE WHEN f.review_ts <= c.done_ts AND ap.approval_ts >= f.review_ts
                THEN ap.approval_ts END AS approval_ts
    FROM completed c JOIN opened o USING (object_id)
    LEFT JOIN first_review f USING (object_id) LEFT JOIN approval ap USING (object_id)
),
item_metrics AS (
    SELECT c.object_id, i.team, 'lead_time' AS metric,
           date_diff('second', o.opened_ts, c.done_ts) / 3600.0 AS hours
    FROM completed c JOIN opened o USING (object_id) JOIN items i USING (object_id)
    UNION ALL
    SELECT m.object_id, i.team, 'stage:' || stage, date_diff('second', t0, t1) / 3600.0
    FROM marks m JOIN items i USING (object_id),
    LATERAL (VALUES
        ('waiting_for_first_review', m.opened_ts, m.review_ts),
        ('in_review', m.review_ts, COALESCE(m.approval_ts, m.done_ts)),
        ('approved_to_merge', m.approval_ts, m.done_ts),
        ('merged_without_review', CASE WHEN m.review_ts IS NULL THEN m.opened_ts END, m.done_ts)
    ) AS st(stage, t0, t1)
    WHERE t0 IS NOT NULL AND t1 IS NOT NULL
    UNION ALL
    SELECT c.object_id, i.team, 'time_to_first_review',
           date_diff('second', o.opened_ts, f.review_ts) / 3600.0
    FROM completed c JOIN opened o USING (object_id) JOIN first_review f USING (object_id)
    JOIN items i USING (object_id) WHERE f.review_ts <= c.done_ts
    UNION ALL
    SELECT c.object_id, i.team, 'first_review_to_merge',
           date_diff('second', f.review_ts, c.done_ts) / 3600.0
    FROM completed c JOIN first_review f USING (object_id) JOIN items i USING (object_id)
    WHERE f.review_ts <= c.done_ts
)
"""

_METRIC_DOCS = {
    "jira_issue": {
        "lead_time": "Issue created -> issue entered a done-category status for the final time "
                     "(reopens extend it; Resolved -> Closed does not).",
        "stage:<status>": "Total time the issue spent in that non-done status before completion, "
                          "summed over visits.",
    },
    "support_ticket": {
        "lead_time": "Ticket created -> ticket entered a done-category status (solved/closed) for the "
                     "final time (reopens extend it).",
        "time_to_first_response": "Ticket created -> first public reply by staff (not bots, not the customer).",
        "stage:<status>": "Total time the ticket spent in that non-done status before completion. Statuses "
                          "in the 'waiting' category (e.g. pending) are time waiting on the customer or a "
                          "third party.",
    },
    "github_pr": {
        "lead_time": "PR opened -> PR merged.",
        "time_to_first_review": "PR opened -> first review by a human other than the author.",
        "first_review_to_merge": "First human review -> merge.",
        "stage:waiting_for_first_review": "Opened -> first human review (queue for a reviewer).",
        "stage:in_review": "First human review -> last approval before merge (or merge if never approved); "
                           "includes change-request rounds.",
        "stage:approved_to_merge": "Last approval -> merge (queue after approval).",
        "stage:merged_without_review": "Opened -> merge for PRs merged with no human review.",
    },
}




def build_ctes(entity: str, tenant_id: str, window: Window, teams: list[str] | None = None
               ) -> tuple[str, dict]:
    """SQL CTEs defining items, completion and per-item metrics. Shared by every flow tool so
    'completed', 'lead time' and 'stage' mean exactly the same thing everywhere."""
    if entity not in _METRIC_DOCS:
        raise InvalidQuery(f"entity must be one of {sorted(_METRIC_DOCS)}")
    params: dict = {"tenant": tenant_id, "start": window.start, "end": window.end}
    team_filter = ""
    if teams:
        team_filter = "AND team IN (" + ", ".join(f"$team{i}" for i in range(len(teams))) + ")"
        params.update({f"team{i}": t for i, t in enumerate(teams)})
    if entity in STATUS_WORKFLOWS:
        created, changed = STATUS_WORKFLOWS[entity]
        ctes = (_STATUS_CTES.replace("{object_type}", entity).replace("{created}", created)
                .replace("{changed}", changed)
                .replace("{extra_metrics}", _FIRST_RESPONSE if entity == "support_ticket" else ""))
    else:
        ctes = _PR_CTES
    return ctes.replace("{team_filter}", team_filter), params


def get_cycle_time(
    con: duckdb.DuckDBPyConnection,
    tenant_id: str,
    window: Window,
    *,
    entity: str,
    teams: list[str] | None = None,
    group_by_team: bool = False,
    stage_breakdown: bool = True,
    percentiles: list[int] | None = None,
    min_group_size: int = 3,
) -> dict:
    if entity not in _METRIC_DOCS:
        raise InvalidQuery(f"entity must be one of {sorted(_METRIC_DOCS)}")
    percentiles = sorted(set(percentiles or [50, 75, 90]))
    if not all(isinstance(p, int) and 1 <= p <= 99 for p in percentiles):
        raise InvalidQuery("percentiles must be integers between 1 and 99")

    ctes, params = build_ctes(entity, tenant_id, window, teams)
    if 0 < (humans := scope_human_count(con, tenant_id, window, entity, teams)) < min_group_size:
        return suppressed_scope(window, humans)

    group_expr = "team" if group_by_team else "'all'"
    q_list = ", ".join(str(p / 100) for p in percentiles)
    stats = rows_as_dicts(con.execute(
        f"""
        WITH {ctes}
        SELECT {group_expr} AS grp, metric,
               COUNT(*) AS n, AVG(hours) AS mean_h, MIN(hours) AS min_h, MAX(hours) AS max_h,
               SUM(hours) AS total_h, quantile_cont(hours, [{q_list}]) AS q
        FROM item_metrics
        GROUP BY ALL
        ORDER BY grp, metric
        """,
        params,
    ))

    suppressed_teams: set[str] = set()
    if group_by_team:
        humans = team_human_counts(con, tenant_id, window, entity)
        suppressed_teams = {g for g in {r["grp"] for r in stats} if humans.get(g, 0) < min_group_size}

    groups: dict[str, dict] = {}
    for row in stats:
        if row["grp"] in suppressed_teams:
            continue
        g = groups.setdefault(row["grp"], {"team": row["grp"], "completed": 0, "metrics": {}, "stages": []})
        summary = {
            "n": row["n"],
            "mean_h": jsonable(row["mean_h"]),
            **{f"p{p}_h": jsonable(v) for p, v in zip(percentiles, row["q"])},
            "min_h": jsonable(row["min_h"]),
            "max_h": jsonable(row["max_h"]),
        }
        if row["metric"] == "lead_time":
            g["completed"] = row["n"]
            g["_lead_total_h"] = row["total_h"]
        if row["metric"].startswith("stage:"):
            g["stages"].append({"stage": row["metric"][6:], **summary, "_total_h": row["total_h"]})
        else:
            g["metrics"][row["metric"]] = summary

    for g in groups.values():
        lead_total = g.pop("_lead_total_h", None) or 0
        for s in g["stages"]:
            s["share_of_lead_time"] = round(s.pop("_total_h") / lead_total, 3) if lead_total else None
        g["stages"].sort(key=lambda s: s["share_of_lead_time"] or 0, reverse=True)
        if not stage_breakdown:
            del g["stages"]

    extra = _extras(con, ctes, params, entity)
    sample = sum(g["completed"] for g in groups.values())
    notes = [
        "Durations are elapsed calendar time between recorded events (including nights, weekends "
        "and queue time), not hands-on effort.",
    ]
    if entity in STATUS_WORKFLOWS and not extra["done_statuses"]:
        notes.append("No statuses are mapped to the 'done' category for this tenant, so nothing "
                     "can count as completed. Re-run the import to load status categories.")
    if stage_breakdown:
        notes.append("Stages are sorted by share of total lead time; the top stage is the largest "
                     "contributor to delivery time in this window.")
    return envelope(
        {"entity": entity, "groups": list(groups.values()), **extra},
        window=window,
        method=f"Items of type {entity} completed inside the window; durations in hours derived from "
               "canonical event timestamps; percentiles via linear interpolation.",
        sample_size=sample,
        notes=notes,
        suppressed_groups=len(suppressed_teams),
        extra_meta={"metric_definitions": _METRIC_DOCS[entity], "percentiles": percentiles},
    )


def _extras(con: duckdb.DuckDBPyConnection, ctes: str, params: dict, entity: str) -> dict:
    if entity in STATUS_WORKFLOWS:
        row = con.execute(
            f"""
            WITH {ctes},
            reopened AS (
                SELECT DISTINCT s.object_id FROM seq s JOIN completed c USING (object_id)
                WHERE s.from_done AND s.ts < c.done_ts
            ),
            open_now AS (
                SELECT i.object_id, date_diff('second', i.created_at, $end) / 3600.0 AS age_h
                FROM items i JOIN seq s ON s.object_id = i.object_id AND s.pos = s.n_pos
                WHERE NOT s.is_done
            )
            SELECT (SELECT COUNT(*) FROM reopened),
                   (SELECT COUNT(*) FROM open_now),
                   (SELECT median(age_h) FROM open_now),
                   (SELECT list(DISTINCT d.status ORDER BY d.status) FROM done_status d
                    WHERE d.source IN (SELECT source FROM items))
            """,
            params,
        ).fetchone()
        out = {"reopened_before_completion": row[0], "open_at_window_end": row[1],
               "open_median_age_h": jsonable(row[2]), "done_statuses": row[3] or []}
        if entity == "support_ticket":
            out.update(_reassignments(con, ctes, params))
        return out

    row = con.execute(
        f"""
        WITH {ctes},
        rounds AS (
            SELECT object_id, COUNT(*) FILTER (WHERE state = 'changes_requested') AS cr
            FROM pev GROUP BY 1
        )
        SELECT COUNT(*),
               COUNT(*) FILTER (WHERE f.object_id IS NULL OR f.review_ts > c.done_ts),
               AVG(COALESCE(r.cr, 0)),
               COUNT(*) FILTER (WHERE EXISTS (
                   SELECT 1 FROM object_links l
                   WHERE l.tenant_id = $tenant AND l.from_object_id = c.object_id
                     AND l.link_type = 'implements'))
        FROM completed c
        LEFT JOIN first_review f USING (object_id)
        LEFT JOIN rounds r USING (object_id)
        """,
        params,
    ).fetchone()
    merged = row[0]
    return {
        "merged": merged,
        "merged_without_human_review": row[1],
        "avg_change_request_rounds": jsonable(row[2]),
        "linked_to_issue_ratio": round(row[3] / merged, 3) if merged else None,
    }


def _reassignments(con: duckdb.DuckDBPyConnection, ctes: str, params: dict) -> dict:
    """Group (queue) changes on completed tickets. Bouncing back to a group is support rework."""
    row = con.execute(
        f"""
        WITH {ctes},
        visits AS (  -- the starting group plus every group moved to, in order
            SELECT c.object_id, e.activity,
                   CASE e.activity WHEN 'ticket_created' THEN e.team
                        ELSE json_extract_string(e.attributes, '$.to') END AS grp
            FROM completed c
            JOIN event_objects eo ON eo.tenant_id = $tenant AND eo.object_id = c.object_id
                                 AND eo.qualifier = 'subject'
            JOIN events e ON e.tenant_id = $tenant AND e.event_id = eo.event_id
                         AND e.activity IN ('ticket_created', 'ticket_group_changed') AND e.ts <= c.done_ts
        ),
        moves AS (
            SELECT c.object_id,
                   COUNT(*) FILTER (WHERE v.activity = 'ticket_group_changed') AS n,
                   COUNT(v.grp) > COUNT(DISTINCT v.grp) AS bounced
            FROM completed c LEFT JOIN visits v USING (object_id)
            GROUP BY 1
        )
        SELECT COUNT(*), AVG(n), COUNT(*) FILTER (WHERE n >= 1), COUNT(*) FILTER (WHERE bounced)
        FROM moves
        """,
        params,
    ).fetchone()
    total = row[0] or 0
    return {
        "avg_group_changes": jsonable(row[1]),
        "reassigned_ratio": round(row[2] / total, 3) if total else None,
        "bounced_back_ratio": round(row[3] / total, 3) if total else None,
    }


def team_human_counts(con: duckdb.DuckDBPyConnection, tenant_id: str, window: Window, entity: str) -> dict:
    """Distinct staff (not bots, not customers) per team on events about this entity type."""
    return dict(con.execute(
        """
        SELECT e.team, COUNT(DISTINCT e.actor_id)
        FROM events e
        JOIN actors a ON a.tenant_id = e.tenant_id AND a.actor_id = e.actor_id
        JOIN event_objects eo ON eo.tenant_id = e.tenant_id AND eo.event_id = e.event_id
                             AND eo.qualifier = 'subject'
        JOIN objects o ON o.tenant_id = eo.tenant_id AND o.object_id = eo.object_id
        WHERE e.tenant_id = $tenant AND o.object_type = $entity AND NOT a.is_bot AND NOT a.is_external
          AND e.ts >= $start AND e.ts < $end
        GROUP BY 1
        """,
        {"tenant": tenant_id, "entity": entity, "start": window.start, "end": window.end},
    ).fetchall())
