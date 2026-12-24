"""Periodic digest: what changed, what is slow, what people repeat, which decisions are due.

Everything here is assembled from the same functions the MCP tools call, so a digest never
contains a number the tools would not return. The Markdown renderer only formats.
"""

from __future__ import annotations

from datetime import datetime, timedelta

import duckdb

from worktrace.analytics.common import Window
from worktrace.analytics.cycle_time import get_cycle_time
from worktrace.analytics.decisions import check_decision, list_decisions
from worktrace.analytics.flow import compare_periods, find_bottlenecks
from worktrace.analytics.repetition import find_repetition
from worktrace.schema import STATUS_WORKFLOWS

ENTITY_LABELS = {"support_ticket": "Support tickets", "jira_issue": "Jira issues", "github_pr": "GitHub PRs"}
CHANGE_METRICS = ("lead_time", "throughput", "rework_rate")


def _entities_present(con: duckdb.DuckDBPyConnection, tenant_id: str, window: Window) -> list[str]:
    rows = con.execute(
        "SELECT DISTINCT object_type FROM objects WHERE tenant_id = ? AND created_at < ?",
        [tenant_id, window.end]).fetchall()
    present = {r[0] for r in rows}
    return [e for e in (*STATUS_WORKFLOWS, "github_pr") if e in present]


def _data_end(con: duckdb.DuckDBPyConnection, tenant_id: str) -> datetime | None:
    return con.execute("SELECT MAX(ts) FROM events WHERE tenant_id = ?", [tenant_id]).fetchone()[0]


def _bottleneck(summary: dict, stages: list[dict]) -> dict:
    # The headline stage is the team's own, so its share must be that stage's share, not the
    # share of the overall largest stage (often a customer-waiting status).
    stage = summary.get("largest_stage_team_controlled") or summary.get("largest_stage")
    share = next((s["share_of_lead_time"] for s in stages if s["stage"] == stage), None)
    return {"stage": stage, "team_controlled": "largest_stage_team_controlled" in summary,
            "share_of_lead_time": share, "stuck_items": summary.get("stuck_items"), "stages": stages[:3]}


def _describe_change(metric: str, data: dict) -> str:
    b, c, change = data["baseline"], data["comparison"], data.get("change") or {}
    if metric == "throughput":
        return f"completed per week {b['per_week']} -> {c['per_week']}"
    if metric == "rework_rate":
        return f"rework rate {round(b['rate'] * 100, 1)}% -> {round(c['rate'] * 100, 1)}%"
    return f"median {b['p50_h']}h -> {c['p50_h']}h ({change.get('p50_pct'):+}%)"


def build_digest(con: duckdb.DuckDBPyConnection, tenant_id: str, *, days: int = 7, end: datetime | None = None,
                 min_occurrences: int = 5, min_group_size: int = 3) -> dict:
    """Compute the digest for the `days` ending at `end` (default: the last recorded event)."""
    if not 1 <= days <= 90:
        raise ValueError("days must be between 1 and 90")
    data_end = _data_end(con, tenant_id)
    if end is None:
        end = data_end + timedelta(seconds=1) if data_end else datetime.utcnow()
    this = Window(end - timedelta(days=days), end)
    previous = Window(this.start - timedelta(days=days), this.start)
    notes: list[str] = []

    sections = []
    for entity in _entities_present(con, tenant_id, this):
        bott = find_bottlenecks(con, tenant_id, this, entity=entity, top_n=10, min_group_size=min_group_size)
        summary = bott["data"].get("summary") if bott["data"] else None
        changes = []
        for metric in CHANGE_METRICS:
            cmp = compare_periods(con, tenant_id, previous, this, entity=entity, metric=metric,
                                  min_group_size=min_group_size)
            d = cmp["data"]
            if d and d.get("significant") and d.get("baseline") and d.get("comparison"):
                changes.append({"metric": metric, "direction": d.get("direction"),
                                "description": _describe_change(metric, d), "p_value": d["p_value"]})
        teams = []
        if bott["data"]:
            ct = get_cycle_time(con, tenant_id, this, entity=entity, group_by_team=True, stage_breakdown=False,
                                min_group_size=min_group_size)
            for g in (ct["data"] or {}).get("groups", []):
                lead = g["metrics"].get("lead_time") or {}
                teams.append({"team": g["team"], "completed": g["completed"],
                              "lead_time_p50_h": lead.get("p50_h"), "lead_time_p90_h": lead.get("p90_h")})
            teams.sort(key=lambda t: -(t["lead_time_p50_h"] or 0))
        sections.append({
            "entity": entity,
            "label": ENTITY_LABELS.get(entity, entity),
            "completed": bott["meta"]["sample_size"],
            "teams": teams,
            "bottleneck": None if not summary else _bottleneck(summary, bott["data"]["stages"]),
            "suppressed": bott["data"] is None,
            "significant_changes": changes,
        })
        notes.extend(n for n in bott["meta"]["notes"] if n not in notes)

    rep_now = find_repetition(con, tenant_id, this, min_occurrences=min_occurrences, top_n=10,
                              min_group_size=min_group_size)
    rep_prev = find_repetition(con, tenant_id, previous, min_occurrences=min_occurrences, top_n=50,
                               min_group_size=min_group_size)
    seen = {r["pattern"] for r in rep_prev["data"]}
    repeated = [{"pattern": r["pattern"], "per_week": r["per_week"], "consistency": r["consistency"],
                 "people": r["people"], "new": r["pattern"] not in seen} for r in rep_now["data"]]

    listed = list_decisions(con, tenant_id, now=end)["data"]  # list of decisions
    due = []
    for d in listed:
        if not d["review_due"]:
            continue
        check = check_decision(con, tenant_id, decision_id=d["decision_id"], min_group_size=min_group_size,
                               now=end)["data"]
        due.append({"decision_id": d["decision_id"], "title": d["title"], "decided_on": d["decided_on"],
                    "verdict": check["verdict"], "days_since": d["days_since"]})
    pending = [{"decision_id": d["decision_id"], "title": d["title"], "decided_on": d["decided_on"],
                "review_in_days": round(d["review_after_days"] - d["days_since"], 1)}
               for d in listed if not d["review_due"]]

    notes.append("Significant = p < 0.05 against the previous period of the same length; it shows that "
                 "numbers moved, not why. Teams are process owners, never individuals.")
    return {
        "tenant": tenant_id,
        "window": this.as_dict(),
        "previous_window": previous.as_dict(),
        "data_until": data_end.isoformat() if data_end else None,
        "entities": sections,
        "repeated_steps": repeated,
        "decisions_due": due,
        "decisions_pending": pending,
        "notes": notes,
    }


def _h(value: float | None) -> str:
    return "n/a" if value is None else f"{value:g}h"


def render_markdown(digest: dict) -> str:
    start = digest["window"]["start"][:10]
    end = (datetime.fromisoformat(digest["window"]["end"]) - timedelta(seconds=1)).date().isoformat()
    out = [f"# WorkTrace digest: {start} to {end}", ""]

    for s in digest["entities"]:
        out.append(f"## {s['label']}")
        if s["suppressed"]:
            out.append("Too few people in this period to report (privacy threshold).")
            out.append("")
            continue
        out.append(f"Completed: {s['completed']}.")
        b = s["bottleneck"]
        if b and b["stage"]:
            kind = "team-controlled stage" if b["team_controlled"] else "stage"
            share = f" ({round(b['share_of_lead_time'] * 100)}% of lead time)" if b["share_of_lead_time"] else ""
            out.append(f"Largest {kind}: **{b['stage']}**{share}. Items stuck past their usual time: {b['stuck_items']}.")
            if b["stages"]:
                out.append("")
                out.append("| Stage | Type | Share | Median | p90 |")
                out.append("|---|---|---|---|---|")
                for st in b["stages"]:
                    share = f"{round((st['share_of_lead_time'] or 0) * 100)}%"
                    out.append(f"| {st['stage']} | {st['category'] or ''} | {share} | {_h(st.get('p50_h'))} | {_h(st.get('p90_h'))} |")
        if s["teams"]:
            out.append("")
            out.append("| Team | Completed | Lead time median | p90 |")
            out.append("|---|---|---|---|")
            for t in s["teams"]:
                out.append(f"| {t['team']} | {t['completed']} | {_h(t['lead_time_p50_h'])} | {_h(t['lead_time_p90_h'])} |")
        out.append("")
        if s["significant_changes"]:
            out.append("Significant changes vs the previous period:")
            for c in s["significant_changes"]:
                out.append(f"- {c['metric']} {c['direction']}: {c['description']} (p = {c['p_value']})")
        else:
            out.append("No significant change vs the previous period.")
        out.append("")

    out.append("## Repeated manual steps")
    if digest["repeated_steps"]:
        out.append("| Pattern | Per week | Consistency | People | |")
        out.append("|---|---|---|---|---|")
        for r in digest["repeated_steps"]:
            flag = "new this period" if r["new"] else ""
            out.append(f"| {r['pattern']} | {r['per_week']} | {round(r['consistency'] * 100)}% | {r['people']} | {flag} |")
        out.append("")
        out.append("Ask `rank_automation_candidates` for the ones a rule could do, with a ready Zendesk trigger.")
    else:
        out.append("None above the threshold this period.")
    out.append("")

    out.append("## Decisions")
    if digest["decisions_due"]:
        out.append("Due for review:")
        for d in digest["decisions_due"]:
            out.append(f"- **{d['title']}** (decided {d['decided_on'][:10]}, {d['days_since']:g} days ago): "
                       f"verdict **{d['verdict']}**. Run `check_decision` for the full before/after.")
    if digest["decisions_pending"]:
        out.append("Not yet due:")
        for d in digest["decisions_pending"]:
            out.append(f"- {d['title']} (decided {d['decided_on'][:10]}, review in {d['review_in_days']:g} days)")
    if not digest["decisions_due"] and not digest["decisions_pending"]:
        out.append("No decisions recorded. When you change a process, `record_decision` lets the next digest check it.")
    out.append("")

    out.append("## Notes")
    out.extend(f"- {n}" for n in digest["notes"])
    out.append("")
    return "\n".join(out)
