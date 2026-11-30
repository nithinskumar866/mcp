"""Flow analysis: find_bottlenecks and compare_periods.

Both build on the same per-item reconstruction as get_cycle_time (build_ctes), so
'completed', 'lead time' and 'stage' mean the same thing in every tool.
"""

from __future__ import annotations

from collections import Counter, defaultdict
from dataclasses import dataclass, field
from datetime import datetime

import duckdb

from worktrace.analytics.common import (
    InvalidQuery,
    Window,
    envelope,
    scope_human_count,
    suppressed_scope,
)
from worktrace.analytics.cycle_time import build_ctes
from worktrace.schema import STATUS_WORKFLOWS
from worktrace.analytics.stats import (
    mann_whitney_u,
    percentile,
    poisson_rate_test,
    summarize,
    two_proportion_test,
)

PR_STAGE_CATEGORY = {
    "waiting_for_first_review": "queue",
    "in_review": "review",
    "approved_to_merge": "queue",
    "merged_without_review": "unreviewed",
}
STUCK_BASELINE_MIN_ITEMS = 5
ELAPSED_NOTE = ("Durations are elapsed calendar time between recorded events, not hands-on effort.")


@dataclass
class Item:
    object_id: str
    team: str | None
    metrics: dict[str, float] = field(default_factory=dict)  # lead_time, stage:<x>, ...
    rework_h: float = 0.0
    rework: bool = False


@dataclass
class OpenItem:
    object_id: str
    stage: str
    age_in_stage_h: float


@dataclass
class Flow:
    entity: str
    completed: list[Item]
    open: list[OpenItem]
    categories: dict[str, str]
    backward: Counter
    stage_order: dict[str, float]

    @property
    def lead_times(self) -> list[float]:
        return [i.metrics["lead_time"] for i in self.completed if "lead_time" in i.metrics]


def _hours(a: datetime, b: datetime) -> float:
    return (b - a).total_seconds() / 3600


def load_flow(con: duckdb.DuckDBPyConnection, tenant_id: str, window: Window, entity: str,
              teams: list[str] | None = None) -> Flow:
    ctes, params = build_ctes(entity, tenant_id, window, teams)
    items: dict[str, Item] = {}
    for object_id, team, metric, hours in con.execute(
        f"WITH {ctes} SELECT object_id, team, metric, hours FROM item_metrics", params
    ).fetchall():
        items.setdefault(object_id, Item(object_id, team)).metrics[metric] = hours
    completed = [i for i in items.values() if "lead_time" in i.metrics]
    by_id = {i.object_id: i for i in completed}
    if entity in STATUS_WORKFLOWS:
        return _load_status(con, tenant_id, window, ctes, params, by_id, entity)
    return _load_pr(con, tenant_id, window, ctes, params, by_id)


def _load_status(con, tenant_id, window, ctes, params, completed: dict[str, Item], entity: str) -> Flow:
    categories = dict(con.execute(
        """SELECT status, category FROM status_map WHERE tenant_id = ? AND source IN (
               SELECT DISTINCT source FROM objects WHERE tenant_id = ? AND object_type = ?)""",
        [tenant_id, tenant_id, entity],
    ).fetchall())
    timelines: dict[str, list[tuple]] = defaultdict(list)
    for row in con.execute(
        f"""WITH {ctes}
        SELECT s.object_id, s.status, s.ts, s.next_ts, s.is_done, c.done_ts
        FROM seq s LEFT JOIN completed c USING (object_id)
        ORDER BY s.object_id, s.pos""", params
    ).fetchall():
        timelines[row[0]].append(row[1:])

    # Learn the workflow's forward order from completed items: mean relative position of each
    # status's first appearance. Works for any workflow without configuration.
    rank_sum: dict[str, float] = defaultdict(float)
    rank_n: Counter = Counter()
    for object_id in completed:
        first_seen: list[str] = []
        for status, ts, _next, is_done, done_ts in timelines[object_id]:
            if ts < done_ts and not is_done and status not in first_seen:
                first_seen.append(status)
        for idx, status in enumerate(first_seen):
            rank_sum[status] += idx / (len(first_seen) - 1) if len(first_seen) > 1 else 0.0
            rank_n[status] += 1
    order = {s: rank_sum[s] / rank_n[s] for s in rank_n}

    backward: Counter = Counter()
    if entity == "support_ticket":
        _support_rework(con, ctes, params, completed, timelines, backward)
        return _with_open_items(entity, window, completed, timelines, categories, backward, order)

    # Returning from a waiting status (e.g. pending -> open after the customer replies) is the
    # normal flow, not rework. Repeat visits only count as rework after a real step back.
    for object_id, item in completed.items():
        rows = [r for r in timelines[object_id] if r[1] <= r[4]]  # up to completion
        visits: Counter = Counter()
        for (status, ts, next_ts, is_done, done_ts), nxt in zip(rows, rows[1:] + [None]):
            if not is_done and next_ts is not None and next_ts <= done_ts:
                visits[status] += 1
                if visits[status] > 1 and item.rework:
                    item.rework_h += _hours(ts, next_ts)
            if nxt is None:
                continue
            to_status, to_done = nxt[0], nxt[3]
            went_back = (is_done and not to_done) or (
                not is_done and not to_done and categories.get(status) != "waiting"
                and status in order and to_status in order and order[to_status] < order[status])
            if went_back:
                backward[(status, to_status)] += 1
                item.rework = True

    return _with_open_items(entity, window, completed, timelines, categories, backward, order)


def _support_rework(con, ctes, params, completed: dict[str, Item], timelines, backward: Counter) -> None:
    """Support tickets cycle between queue and active statuses on every hand-over, so status order
    says nothing about rework. Rework is: a reopen (done -> not done) or a bounce back to a group
    that already had the ticket. rework_h = time from the first such event to completion."""
    first_rework: dict[str, datetime] = {}
    for object_id, item in completed.items():
        rows = [r for r in timelines[object_id] if r[1] <= r[4]]
        for (status, ts, _n, is_done, _d), nxt in zip(rows, rows[1:]):
            if is_done and not nxt[3]:
                backward[(status, nxt[0])] += 1
                first_rework[object_id] = min(first_rework.get(object_id, nxt[1]), nxt[1])
    groups: dict[str, list] = defaultdict(list)
    for object_id, team, ts, frm, to, done_ts in con.execute(
        f"""WITH {ctes}
        SELECT c.object_id, e.team, e.ts, e.attributes->>'from', e.attributes->>'to', c.done_ts
        FROM completed c
        JOIN event_objects eo ON eo.tenant_id = $tenant AND eo.object_id = c.object_id AND eo.qualifier = 'subject'
        JOIN events e ON e.tenant_id = $tenant AND e.event_id = eo.event_id
        WHERE e.activity IN ('ticket_created', 'ticket_group_changed') AND e.ts <= c.done_ts
        ORDER BY c.object_id, e.ts, e.activity <> 'ticket_created', e.event_id""", params
    ).fetchall():
        groups[object_id].append((team, ts, frm, to))
    for object_id, moves in groups.items():
        held = {moves[0][0]} if moves[0][2] is None and moves[0][0] else set()
        for _team, ts, frm, to in moves:
            if frm is None:
                continue  # ticket_created
            held.add(frm)
            if to in held:
                backward[(f"group {frm}", f"group {to}")] += 1
                first_rework[object_id] = min(first_rework.get(object_id, ts), ts)
            held.add(to)
    for object_id, since in first_rework.items():
        item = completed[object_id]
        item.rework = True
        done_ts = next(r[4] for r in timelines[object_id] if r[4] is not None)
        item.rework_h = max(_hours(since, done_ts), 0.0)


def _with_open_items(entity, window, completed, timelines, categories, backward, order) -> Flow:
    open_items = []
    for object_id, rows in timelines.items():
        status, ts, _next, is_done, done_ts = rows[-1]
        if not is_done:
            open_items.append(OpenItem(object_id, status, _hours(ts, window.end)))
    return Flow(entity, list(completed.values()), open_items, categories, backward, order)


def _load_pr(con, tenant_id, window, ctes, params, completed: dict[str, Item]) -> Flow:
    backward: Counter = Counter()
    for object_id, hours in con.execute(
        f"""WITH {ctes},
        cr AS (
            SELECT p.object_id, p.ts, o.author, c.done_ts
            FROM pev p JOIN opened o USING (object_id) JOIN completed c USING (object_id)
            WHERE p.activity = 'pr_reviewed' AND p.state = 'changes_requested' AND NOT p.is_bot
              AND p.actor_id <> o.author AND p.ts <= c.done_ts
        )
        SELECT cr.object_id,
               date_diff('second', cr.ts, COALESCE((
                   SELECT MIN(p2.ts) FROM pev p2
                   WHERE p2.object_id = cr.object_id AND p2.activity = 'pr_reviewed'
                     AND p2.ts > cr.ts AND NOT p2.is_bot AND p2.actor_id <> cr.author
               ), cr.done_ts)) / 3600.0
        FROM cr""", params
    ).fetchall():
        item = completed.get(object_id)
        if item:
            item.rework, item.rework_h = True, item.rework_h + hours
            backward[("in_review", "changes_requested")] += 1

    open_items = []
    for object_id, opened_ts, review_ts, approval_ts in con.execute(
        f"""WITH {ctes},
        merged_any AS (SELECT DISTINCT object_id FROM pev WHERE activity = 'pr_merged'),
        approved AS (
            SELECT p.object_id, MAX(p.ts) AS ts FROM pev p JOIN opened o USING (object_id)
            WHERE p.activity = 'pr_reviewed' AND p.state = 'approved' AND NOT p.is_bot
              AND p.actor_id <> o.author GROUP BY 1
        )
        SELECT o.object_id, o.opened_ts, f.review_ts, ap.ts
        FROM opened o LEFT JOIN first_review f USING (object_id) LEFT JOIN approved ap USING (object_id)
        WHERE o.object_id NOT IN (SELECT object_id FROM merged_any)""", params
    ).fetchall():
        if review_ts is None:
            stage, since = "waiting_for_first_review", opened_ts
        elif approval_ts is not None and approval_ts >= review_ts:
            stage, since = "approved_to_merge", approval_ts
        else:
            stage, since = "in_review", review_ts
        open_items.append(OpenItem(object_id, stage, _hours(since, window.end)))
    order = {s: i for i, s in enumerate(PR_STAGE_CATEGORY)}
    return Flow("github_pr", list(completed.values()), open_items, PR_STAGE_CATEGORY, backward, order)


# --------------------------------------------------------------------------- find_bottlenecks


def find_bottlenecks(con: duckdb.DuckDBPyConnection, tenant_id: str, window: Window, *, entity: str,
                     teams: list[str] | None = None, top_n: int = 10, min_group_size: int = 3) -> dict:
    if not 1 <= top_n <= 50:
        raise InvalidQuery("top_n must be between 1 and 50")
    build_ctes(entity, tenant_id, window, teams)  # validates entity
    if 0 < (humans := scope_human_count(con, tenant_id, window, entity, teams)) < min_group_size:
        return suppressed_scope(window, humans)

    flow = load_flow(con, tenant_id, window, entity, teams)
    lead_total = sum(flow.lead_times)

    per_stage: dict[str, list[float]] = defaultdict(list)
    for item in flow.completed:
        for metric, hours in item.metrics.items():
            if metric.startswith("stage:"):
                per_stage[metric[6:]].append(hours)
    stages = sorted(
        ({"stage": s, "category": flow.categories.get(s), "items": len(v),
          "share_of_lead_time": round(sum(v) / lead_total, 3) if lead_total else None,
          **{k: x for k, x in summarize(v, (50, 90)).items() if k != "n"}}
         for s, v in per_stage.items()),
        key=lambda s: s["share_of_lead_time"] or 0, reverse=True)

    stuck = []
    by_stage: dict[str, list[float]] = defaultdict(list)
    for o in flow.open:
        by_stage[o.stage].append(o.age_in_stage_h)
    for stage, ages in by_stage.items():
        baseline_values = per_stage.get(stage, [])
        baseline = (percentile(baseline_values, 90)
                    if len(baseline_values) >= STUCK_BASELINE_MIN_ITEMS else None)
        stuck.append({
            "stage": stage, "category": flow.categories.get(stage), "open_items": len(ages),
            "median_age_in_stage_h": round(percentile(ages, 50), 2),
            "baseline_p90_h": round(baseline, 2) if baseline is not None else None,
            "over_baseline": sum(1 for a in ages if baseline is not None and a > baseline),
        })
    stuck.sort(key=lambda s: (s["over_baseline"], s["open_items"]), reverse=True)

    reworked = [i for i in flow.completed if i.rework]
    rework_h = sum(i.rework_h for i in flow.completed)
    rework = {
        "items_with_rework": len(reworked),
        "ratio": round(len(reworked) / len(flow.completed), 3) if flow.completed else None,
        "rework_share_of_lead_time": round(rework_h / lead_total, 3) if lead_total else None,
        "top_backward_transitions": [
            {"from": a, "to": b, "count": n} for (a, b), n in flow.backward.most_common(5)],
    }

    summary: dict = {
        "largest_stage": stages[0]["stage"] if stages else None,
        "largest_stage_share": stages[0]["share_of_lead_time"] if stages else None,
        "stuck_items": sum(s["over_baseline"] for s in stuck),
        "rework_share_of_lead_time": rework["rework_share_of_lead_time"],
    }
    notes = [ELAPSED_NOTE,
             "stuck_work flags open items whose time in their current stage exceeds the p90 of "
             f"completed items in that stage (needs >= {STUCK_BASELINE_MIN_ITEMS} completed items)."]
    if entity in STATUS_WORKFLOWS:
        if "done" not in flow.categories.values():
            notes.append("No statuses are mapped to the 'done' category for this tenant, so nothing "
                         "can count as completed. Re-run the import (or seed) to load status categories.")
        started = [s for s in stages if s["category"] != "new"]
        summary["largest_stage_after_start"] = started[0]["stage"] if started else None
        if "waiting" in flow.categories.values():
            own = [s for s in stages if s["category"] not in ("new", "waiting")]
            summary["largest_stage_team_controlled"] = own[0]["stage"] if own else None
            waiting = sum(s["share_of_lead_time"] or 0 for s in stages if s["category"] == "waiting")
            summary["waiting_share_of_lead_time"] = round(waiting, 3)
            notes.append("Stages in the 'waiting' category are time waiting on the customer or a third "
                         "party; largest_stage_team_controlled excludes them and not-started stages.")
        not_started = sum(s["share_of_lead_time"] or 0 for s in stages if s["category"] == "new")
        if not_started > 0.5:
            notes.append(
                f"{not_started:.0%} of lead time is in not-started statuses. This reflects backlog "
                "waiting and/or work that is never moved to an in-progress status; status history alone "
                "cannot separate queue time from active work there (PR data can).")
        if entity == "support_ticket":
            notes.append("Rework = a reopen (solved -> open again) or a bounce back to a group that already "
                         "had the ticket. rework_share_of_lead_time counts time from the first such event "
                         "to completion.")
        else:
            notes.append("Rework = going back to an earlier stage; stage order is learned from completed "
                         "items. rework_share_of_lead_time counts time in repeat visits to a stage.")
    else:
        notes.append("Rework = change-request cycles (changes requested -> next review). Abandoned PRs "
                     "are not yet distinguished from open ones and may appear as stuck.")

    return envelope(
        {"entity": entity, "completed": len(flow.completed), "lead_time": summarize(flow.lead_times),
         "summary": summary, "stages": stages[:top_n], "stuck_work": stuck[:top_n], "rework": rework},
        window=window,
        method="Stage shares, rework and stuck work derived deterministically from event timelines of "
               "items completed (or open) in the window.",
        sample_size=len(flow.completed),
        notes=notes,
    )


# --------------------------------------------------------------------------- compare_periods

DURATION_METRICS = {"lead_time", "time_to_first_review", "first_review_to_merge", "stage_time"}
PR_ONLY = {"time_to_first_review", "first_review_to_merge"}
METRICS = DURATION_METRICS | {"throughput", "arrivals", "rework_rate"}


def compare_periods(con: duckdb.DuckDBPyConnection, tenant_id: str, baseline: Window, comparison: Window, *,
                    entity: str, metric: str, stage: str | None = None, teams: list[str] | None = None,
                    min_group_size: int = 3) -> dict:
    if metric not in METRICS:
        raise InvalidQuery(f"metric must be one of {sorted(METRICS)}")
    if metric in PR_ONLY and entity != "github_pr":
        raise InvalidQuery(f"{metric} is only defined for entity github_pr")
    if metric == "stage_time" and not stage:
        raise InvalidQuery("metric stage_time requires `stage` (e.g. 'QA' or 'waiting_for_first_review')")
    if baseline.start < comparison.end and comparison.start < baseline.end:
        raise InvalidQuery("baseline and comparison periods must not overlap")
    build_ctes(entity, tenant_id, baseline, teams)  # validates entity

    span = Window(min(baseline.start, comparison.start), max(baseline.end, comparison.end))
    meta = {"baseline_window": baseline.as_dict(), "comparison_window": comparison.as_dict(),
            "metric": metric, "stage": stage}
    for w in (baseline, comparison):
        if 0 < (h := scope_human_count(con, tenant_id, w, entity, teams)) < min_group_size:
            out = suppressed_scope(span, h)
            out["meta"].update(meta)
            return out

    flows = {"baseline": load_flow(con, tenant_id, baseline, entity, teams),
             "comparison": load_flow(con, tenant_id, comparison, entity, teams)}
    windows = {"baseline": baseline, "comparison": comparison}
    weeks = {k: (w.end - w.start).total_seconds() / (7 * 86400) for k, w in windows.items()}
    periods: dict[str, dict] = {}
    for k, f in flows.items():
        periods[k] = {"completed": len(f.completed), "completed_per_week": round(len(f.completed) / weeks[k], 2)}

    notes = [ELAPSED_NOTE] if metric in DURATION_METRICS else []
    data: dict = {"entity": entity, "metric": metric, "stage": stage}

    if metric in DURATION_METRICS:
        key = f"stage:{stage}" if metric == "stage_time" else metric
        values = {k: [i.metrics[key] for i in f.completed if key in i.metrics] for k, f in flows.items()}
        for k in periods:
            periods[k].update(summarize(values[k]))
        b, c = periods["baseline"], periods["comparison"]
        if b.get("n") and c.get("n"):
            data["change"] = {
                "p50_h": round(c["p50_h"] - b["p50_h"], 2),
                "p50_pct": _pct(b["p50_h"], c["p50_h"]),
                "mean_pct": _pct(b["mean_h"], c["mean_h"]),
            }
            data["direction"] = _direction(b["p50_h"], c["p50_h"])
        data["test"] = "mann_whitney_u"
        data["p_value"] = mann_whitney_u(values["baseline"], values["comparison"])
        sample = len(values["baseline"]) + len(values["comparison"])
        if metric == "stage_time" and sample == 0:
            notes.append(f"No completed items spent time in stage {stage!r} in either period.")
    elif metric in ("throughput", "arrivals"):
        if metric == "arrivals":
            for k, w in windows.items():
                n = _arrivals(con, tenant_id, w, entity, teams)
                periods[k].update({"count": n, "per_week": round(n / weeks[k], 2)})
        else:
            for k in periods:
                periods[k].update({"count": periods[k]["completed"], "per_week": periods[k]["completed_per_week"]})
        b, c = periods["baseline"], periods["comparison"]
        data["change"] = {"per_week": round(c["per_week"] - b["per_week"], 2),
                          "rate_ratio": round(c["per_week"] / b["per_week"], 3) if b["per_week"] else None}
        data["direction"] = _direction(b["per_week"], c["per_week"])
        data["test"] = "poisson_rate"
        data["p_value"] = poisson_rate_test(b["count"], weeks["baseline"], c["count"], weeks["comparison"])
        sample = b["count"] + c["count"]
    else:  # rework_rate
        for k, f in flows.items():
            x = sum(1 for i in f.completed if i.rework)
            periods[k].update({"items_with_rework": x,
                               "rate": round(x / len(f.completed), 3) if f.completed else None})
        b, c = periods["baseline"], periods["comparison"]
        if b["rate"] is not None and c["rate"] is not None:
            data["change"] = {"rate_pp": round((c["rate"] - b["rate"]) * 100, 1)}
            data["direction"] = _direction(b["rate"], c["rate"])
        data["test"] = "two_proportion_z"
        data["p_value"] = two_proportion_test(b["items_with_rework"], b["completed"],
                                              c["items_with_rework"], c["completed"])
        sample = b["completed"] + c["completed"]

    data["baseline"], data["comparison"] = periods["baseline"], periods["comparison"]
    data["significant"] = data["p_value"] is not None and data["p_value"] < 0.05
    if data["p_value"] is None:
        notes.append("Samples too small for a significance test; treat the change as indicative only.")
    else:
        notes.append("p_value < 0.05 means the difference is unlikely to be random variation. It does not "
                     "say what caused the change.")
    bv, cv = periods["baseline"]["completed_per_week"], periods["comparison"]["completed_per_week"]
    if metric not in ("throughput", "arrivals") and bv and cv and not 0.77 <= cv / bv <= 1.3:
        notes.append(f"Completed volume per week changed by {_pct(bv, cv)}%; differences may partly reflect "
                     "a change in the mix or amount of work rather than in the process.")
    return envelope(data, window=span, method=f"Deterministic comparison of {metric} between two "
                    "non-overlapping periods using the same item definitions as get_cycle_time.",
                    sample_size=sample, notes=notes, extra_meta=meta)


def _arrivals(con, tenant_id: str, window: Window, entity: str, teams: list[str] | None) -> int:
    sql = "SELECT COUNT(*) FROM objects WHERE tenant_id = ? AND object_type = ? AND created_at >= ? AND created_at < ?"
    params: list = [tenant_id, entity, window.start, window.end]
    if teams:
        sql += f" AND team IN ({', '.join('?' * len(teams))})"
        params.extend(teams)
    return con.execute(sql, params).fetchone()[0]


def _pct(before: float, after: float) -> float | None:
    return round((after - before) / before * 100, 1) if before else None


def _direction(before: float, after: float) -> str:
    if after == before:
        return "unchanged"
    return "increased" if after > before else "decreased"
