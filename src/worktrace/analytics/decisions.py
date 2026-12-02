"""Decision tracking: record a team process decision, then measure whether it worked.

A decision ("we automated the escalated tag", "tech now has a second queue") is stored
with the date it took effect, the work it affects and what to check. check_decision
compares an equal-length window before and after that date with the same deterministic
definitions and significance tests as compare_periods, and, if the decision targeted a
repeated manual step, counts that step being done by people versus automation.

This shows whether the numbers moved after the decision. It cannot prove the decision
caused the move; other decisions recorded in the same windows are listed for that reason.
"""

from __future__ import annotations

import json
import uuid
from datetime import datetime, timedelta, timezone

import duckdb

from worktrace.analytics.common import InvalidQuery, Window, envelope
from worktrace.analytics.flow import METRICS, PR_ONLY, compare_periods
from worktrace.analytics.repetition import count_pattern, parse_pattern
from worktrace.analytics.stats import poisson_rate_test
from worktrace.privacy import scrub_text
from worktrace.schema import STATUS_WORKFLOWS

ENTITIES = (*STATUS_WORKFLOWS, "github_pr")
DEFAULT_METRICS = {
    "support_ticket": ["lead_time", "rework_rate"],
    "jira_issue": ["lead_time", "throughput"],
    "github_pr": ["lead_time"],
}
# Which way is better. arrivals is demand, not performance, so it has no verdict.
LOWER_IS_BETTER = {"lead_time", "stage_time", "time_to_first_review", "first_review_to_merge", "rework_rate"}
HIGHER_IS_BETTER = {"throughput"}
MIN_DAYS_AFTER = 7
MAX_TEXT = 500
MAX_CHECK_DAYS = 90


def _now() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)


def _clean(text: str | None, field: str) -> tuple[str | None, list[str]]:
    if text is None or not text.strip():
        return None, []
    text = " ".join(text.split())
    if len(text) > MAX_TEXT:
        raise InvalidQuery(f"{field} is limited to {MAX_TEXT} characters")
    return scrub_text(text)


def _parse_day(value: str | None, now: datetime) -> datetime:
    if not value:
        return now
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError as exc:
        raise InvalidQuery(f"decided_on must be an ISO-8601 date, got {value!r}") from exc
    if parsed.tzinfo is not None:
        parsed = parsed.astimezone(timezone.utc).replace(tzinfo=None)
    return parsed


def _validate_metrics(entity: str, metrics: list[str] | None, stage: str | None) -> list[str]:
    if entity not in ENTITIES:
        raise InvalidQuery(f"entity must be one of {list(ENTITIES)}")
    metrics = list(dict.fromkeys(metrics or DEFAULT_METRICS[entity]))
    for m in metrics:
        if m not in METRICS:
            raise InvalidQuery(f"metric {m!r} must be one of {sorted(METRICS)}")
        if m in PR_ONLY and entity != "github_pr":
            raise InvalidQuery(f"{m} is only defined for entity github_pr")
    if "stage_time" in metrics and not stage:
        raise InvalidQuery("metric stage_time requires `stage`")
    return metrics


def _row(con, tenant_id: str, decision_id: str) -> dict:
    cur = con.execute("SELECT * FROM decisions WHERE tenant_id = ? AND decision_id = ?", [tenant_id, decision_id])
    row = cur.fetchone()
    if row is None:
        raise InvalidQuery(f"No decision {decision_id!r}. list_decisions shows the recorded ones.")
    return _public(dict(zip([d[0] for d in cur.description], row)))


def _public(row: dict) -> dict:
    out = {k: v for k, v in row.items() if k != "tenant_id"}
    for k in ("teams", "metrics"):
        if isinstance(out.get(k), str):
            out[k] = json.loads(out[k])
    for k in ("decided_on", "recorded_at"):
        if isinstance(out.get(k), datetime):
            out[k] = out[k].isoformat()
    return out


def record_decision(con: duckdb.DuckDBPyConnection, tenant_id: str, *, title: str, entity: str,
                    decided_on: str | None = None, teams: list[str] | None = None,
                    metrics: list[str] | None = None, stage: str | None = None, pattern: str | None = None,
                    rationale: str | None = None, review_after_days: int = 30,
                    now: datetime | None = None) -> dict:
    now = now or _now()
    clean_title, found = _clean(title, "title")
    if not clean_title:
        raise InvalidQuery("title is required, e.g. 'Trigger adds tag escalated when moved to tech'")
    clean_rationale, found_r = _clean(rationale, "rationale")
    metrics = _validate_metrics(entity, metrics, stage)
    if pattern:
        parse_pattern(pattern)
    if not 7 <= review_after_days <= MAX_CHECK_DAYS:
        raise InvalidQuery(f"review_after_days must be between 7 and {MAX_CHECK_DAYS}")
    decided = _parse_day(decided_on, now)
    if decided > now + timedelta(days=366):
        raise InvalidQuery("decided_on is more than a year in the future")

    decision_id = f"d_{uuid.uuid4().hex[:10]}"
    con.execute(
        "INSERT INTO decisions VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        [tenant_id, decision_id, clean_title, clean_rationale, decided, entity,
         json.dumps(sorted(teams)) if teams else None, json.dumps(metrics), stage, pattern,
         review_after_days, now],
    )
    notes = [f"Check it with check_decision after {(decided + timedelta(days=review_after_days)).date()} "
             f"({review_after_days} days of data after the decision). Earlier checks are allowed from "
             f"{MIN_DAYS_AFTER} days but are less reliable."]
    redacted = found + found_r
    if redacted:
        notes.append(f"Removed before saving: {', '.join(sorted(set(redacted)))}. Decision text must not "
                     "contain secrets, links with tokens, or contact details.")
    decision = _row(con, tenant_id, decision_id)
    return envelope(decision, window=Window(decided, decided + timedelta(days=review_after_days)),
                    method="decision recorded", sample_size=0, notes=notes,
                    extra_meta={"basis": "recorded", "redactions": len(redacted)})


def list_decisions(con: duckdb.DuckDBPyConnection, tenant_id: str, *, now: datetime | None = None) -> dict:
    now = now or _now()
    cur = con.execute("SELECT * FROM decisions WHERE tenant_id = ? ORDER BY decided_on DESC, decision_id",
                      [tenant_id])
    cols = [d[0] for d in cur.description]
    rows = []
    for r in cur.fetchall():
        d = _public(dict(zip(cols, r)))
        decided = datetime.fromisoformat(d["decided_on"])
        days = (now - decided).total_seconds() / 86400
        d["days_since"] = round(days, 1)
        d["review_due"] = days >= d["review_after_days"]
        d["checkable"] = days >= MIN_DAYS_AFTER
        rows.append(d)
    dates = [datetime.fromisoformat(r["decided_on"]) for r in rows]
    window = Window(min(dates, default=now - timedelta(days=1)),
                    max([now, *(d + timedelta(seconds=1) for d in dates)]))
    return envelope(rows, window=window, method="recorded decisions, newest first", sample_size=len(rows),
                    notes=["review_due = the planned review period has passed; run check_decision."],
                    extra_meta={"basis": "recorded"})


def delete_decision(con: duckdb.DuckDBPyConnection, tenant_id: str, decision_id: str) -> dict:
    decision = _row(con, tenant_id, decision_id)
    con.execute("DELETE FROM decisions WHERE tenant_id = ? AND decision_id = ?", [tenant_id, decision_id])
    decided = datetime.fromisoformat(decision["decided_on"])
    return envelope({"deleted": decision_id, "title": decision["title"]},
                    window=Window(decided, decided + timedelta(seconds=1)), method="decision deleted",
                    sample_size=0, extra_meta={"basis": "recorded"})


def _metric_outcome(metric: str, result: dict) -> str:
    data = result["data"]
    if data is None:
        return "withheld"
    if data.get("p_value") is None or "direction" not in data:
        return "not enough data"
    if not data["significant"] or data["direction"] == "unchanged":
        return "no significant change"
    if metric in LOWER_IS_BETTER:
        return "improved" if data["direction"] == "decreased" else "worsened"
    if metric in HIGHER_IS_BETTER:
        return "improved" if data["direction"] == "increased" else "worsened"
    return f"significantly {data['direction']}"


def _pattern_outcome(before: dict, after: dict) -> tuple[str, float | None]:
    if before["manual"] is None:
        return "not enough data", None
    if after["manual"] is None:
        # Fewer than min_group_size people still do it by hand: few enough to withhold.
        return ("improved", None) if before["manual"] >= 10 else ("not enough data", None)
    p = poisson_rate_test(before["manual"], before["weeks"], after["manual"], after["weeks"])
    if p is None:
        return "not enough data", None
    if p >= 0.05 or after["manual_per_week"] == before["manual_per_week"]:
        return "no significant change", p
    return ("improved" if after["manual_per_week"] < before["manual_per_week"] else "worsened"), p


def _verdict(outcomes: list[str]) -> str:
    better = "improved" in outcomes
    worse = "worsened" in outcomes
    if better and worse:
        return "mixed"
    if better:
        return "improved"
    if worse:
        return "worsened"
    if all(o in ("not enough data", "withheld") for o in outcomes):
        return "inconclusive"
    return "no measurable change"


def _data_end(con, tenant_id: str) -> datetime | None:
    return con.execute("SELECT MAX(ts) FROM events WHERE tenant_id = ?", [tenant_id]).fetchone()[0]


def check_decision(con: duckdb.DuckDBPyConnection, tenant_id: str, *, decision_id: str,
                   days: int | None = None, min_group_size: int = 3, now: datetime | None = None) -> dict:
    now = now or _now()
    d = _row(con, tenant_id, decision_id)
    decided = datetime.fromisoformat(d["decided_on"])
    data_end = _data_end(con, tenant_id)
    horizon = min(now, data_end + timedelta(seconds=1)) if data_end else now
    available = (horizon - decided).total_seconds() / 86400
    if days is not None and not MIN_DAYS_AFTER <= days <= MAX_CHECK_DAYS:
        raise InvalidQuery(f"days must be between {MIN_DAYS_AFTER} and {MAX_CHECK_DAYS}")
    wanted = days or d["review_after_days"]
    # Data usually ends a little before "now"; half a day short still counts as the full period.
    span_days = wanted if available >= wanted - 0.5 else available
    base = {"decision": d, "data_until": horizon.isoformat()}

    if span_days < MIN_DAYS_AFTER:
        base["verdict"] = "too early"
        return envelope(base, window=Window(decided, max(horizon, decided + timedelta(seconds=1))),
                        method="decision check", sample_size=0,
                        notes=[f"Only {max(available, 0):.1f} days of data after the decision; at least "
                               f"{MIN_DAYS_AFTER} are needed. Planned review: {d['review_after_days']} days after."])

    span = timedelta(days=span_days)
    before, after = Window(decided - span, decided), Window(decided, decided + span)
    teams = d["teams"]
    checks, outcomes, notes = [], [], []
    for metric in d["metrics"]:
        result = compare_periods(con, tenant_id, before, after, entity=d["entity"], metric=metric,
                                 stage=d["stage"], teams=teams, min_group_size=min_group_size)
        outcome = _metric_outcome(metric, result)
        outcomes.append(outcome)
        data = result["data"] or {}
        checks.append({
            "metric": metric if metric != "stage_time" else f"stage_time:{d['stage']}",
            "outcome": outcome,
            "before": data.get("baseline"),
            "after": data.get("comparison"),
            "change": data.get("change"),
            "p_value": data.get("p_value"),
            "test": data.get("test"),
        })
        notes.extend(n for n in result["meta"]["notes"] if n not in notes)

    manual_step = None
    if d["pattern"]:
        # Not filtered by team: the trigger step usually belongs to the team that hands the work
        # over (tier1 moves a ticket to tech), so a team filter would hide it. The pattern
        # itself is specific enough.
        counts = {k: count_pattern(con, tenant_id, w, d["pattern"], min_group_size=min_group_size)
                  for k, w in (("before", before), ("after", after))}
        outcome, p = _pattern_outcome(counts["before"], counts["after"])
        outcomes.append(outcome)
        manual_step = {"pattern": d["pattern"], "outcome": outcome, "p_value": p, "test": "poisson_rate",
                       "before": counts["before"], "after": counts["after"]}
        if counts["after"]["manual_withheld"]:
            notes.append(f"After the decision fewer than {min_group_size} people still did this step by hand; "
                         "the exact manual count is withheld for privacy.")
        notes.append("manual = the follow-up step done by a person; automated = done by a bot or trigger. "
                     "A step that moved from manual to automated is the expected effect of automating it.")

    others = con.execute(
        "SELECT decision_id, title, decided_on FROM decisions WHERE tenant_id = ? AND decision_id <> ? "
        "AND decided_on >= ? AND decided_on < ? ORDER BY decided_on",
        [tenant_id, decision_id, before.start, after.end]).fetchall()
    overlapping = [{"decision_id": i, "title": t, "decided_on": ts.isoformat()} for i, t, ts in others]
    notes.append("Before/after shows whether the numbers moved, not why. Other changes in the same weeks "
                 "(volume, staffing, other decisions) can explain a difference.")
    if overlapping:
        notes.append(f"{len(overlapping)} other decision(s) took effect in these windows; their effects "
                     "cannot be separated from this one.")
    if teams:
        notes.append("The manual step is counted across all teams; the metrics are limited to the "
                     "decision's teams.")
    if span_days < wanted:
        notes.append(f"Checked on {span_days:.1f} days before and after, shorter than the planned "
                     f"{wanted}; check again later for a firmer result.")

    sample = sum(((c["before"] or {}).get("completed", 0) + (c["after"] or {}).get("completed", 0))
                 for c in checks[:1])
    base.update({
        "verdict": _verdict(outcomes),
        "windows": {"before": before.as_dict(), "after": after.as_dict(), "days_each": round(span_days, 1)},
        "checks": checks,
        "manual_step": manual_step,
        "other_decisions_in_windows": overlapping,
    })
    return envelope(base, window=Window(before.start, after.end), sample_size=sample, notes=notes,
                    method="Equal-length windows before and after the decision date, compared with the "
                           "compare_periods definitions and tests; the targeted manual step is counted "
                           "with the find_repetition definitions, split into people and automation.")
