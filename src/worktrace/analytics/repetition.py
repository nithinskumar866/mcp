"""find_repetition: recurring manual follow-up steps across tools.

A *follow-up pattern* is "after step A on a work item, a person does step B on the same
work item shortly afterwards" (default: within 30 minutes). A PR linked to a Jira issue
counts as the same work item, so cross-tool patterns such as "PR merged -> ticket moved
to QA" are found too.

Patterns that happen consistently (B follows most A's) and quickly are the ones a rule
could do instead of a person. This module only measures them; it never estimates savings.

Deliberately excluded:
* Several changes recorded by one person at the same instant in the same tool. That is
  one action (e.g. a Jira transition that also sets the resolution), not two steps.
* A step repeating itself (e.g. several commit pushes in a row). That is a burst, not a
  hand-off.
* Follow-ups done by bots: they are already automated. include_bots=True shows them.
* Follow-ups done by customers (external actors): not the organisation's work. Customer
  steps can still be the trigger ("customer replies -> agent reopens").
"""

from __future__ import annotations

import json
import re
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from datetime import datetime

import duckdb

from worktrace.analytics.common import InvalidQuery, Window, envelope, suppressed_scope
from worktrace.analytics.stats import percentile

# Attribute that distinguishes otherwise identical activities ("moved to QA" vs "moved to Done").
DETAIL_ATTR = {
    "issue_status_changed": "to",
    "issue_label_added": "label",
    "pr_reviewed": "state",
    "pr_checks_completed": "conclusion",
    "ticket_status_changed": "to",
    "ticket_group_changed": "to",
    "ticket_tag_added": "tag",
    "ticket_priority_changed": "to",
}
TAG_ACTIVITIES = {"issue_label_added", "ticket_tag_added"}
MAX_LOOKAHEAD = 10  # follow-up candidates considered per trigger event
CONTEXT_GAIN = 0.2  # a tag condition must raise consistency by this much to be reported


@dataclass(frozen=True)
class Step:
    source: str
    activity: str
    detail: str | None

    def label(self) -> str:
        if self.detail is None:
            return self.activity
        return f"{self.activity}[{DETAIL_ATTR[self.activity]}={self.detail}]"

    def as_dict(self) -> dict:
        return {"source": self.source, "activity": self.activity,
                "detail": {DETAIL_ATTR[self.activity]: self.detail} if self.detail is not None else None}


@dataclass
class _Ev:
    work_key: str
    step: Step
    ts: datetime
    actor: str
    is_bot: bool
    is_external: bool
    team: str | None


@dataclass
class _Pattern:
    gaps_min: list[float] = field(default_factory=list)
    items: set = field(default_factory=set)
    people: set = field(default_factory=set)
    same_person: int = 0
    bot: int = 0
    team_occ: Counter = field(default_factory=Counter)
    team_people: dict = field(default_factory=lambda: defaultdict(set))


_EVENTS_SQL = """
WITH link AS (
    SELECT from_object_id AS pr, to_object_id AS issue
    FROM (
        SELECT *, row_number() OVER (PARTITION BY from_object_id
                                     ORDER BY confidence DESC, to_object_id) AS rn
        FROM object_links WHERE tenant_id = $tenant AND link_type = 'implements'
    ) WHERE rn = 1
)
SELECT COALESCE(l.issue, eo.object_id) AS work_key, e.source, e.activity, e.ts, e.actor_id,
       a.is_bot, a.is_external, e.team, e.attributes
FROM events e
JOIN event_objects eo ON eo.tenant_id = e.tenant_id AND eo.event_id = e.event_id
                     AND eo.qualifier = 'subject'
JOIN actors a ON a.tenant_id = e.tenant_id AND a.actor_id = e.actor_id
LEFT JOIN link l ON l.pr = eo.object_id
WHERE e.tenant_id = $tenant AND e.ts >= $start AND e.ts < $end {team_filter}
ORDER BY work_key, e.ts, CASE e.activity WHEN 'issue_created' THEN 0 WHEN 'pr_opened' THEN 0 ELSE 1 END,
         e.event_id
"""


def _step(source: str, activity: str, attributes) -> Step:
    attr = DETAIL_ATTR.get(activity)
    detail = None
    if attr:
        attrs = json.loads(attributes) if isinstance(attributes, str) else (attributes or {})
        value = attrs.get(attr)
        detail = None if value is None else str(value)
    return Step(source, activity, detail)


def _load(con, tenant_id: str, window: Window, teams: list[str] | None) -> list[_Ev]:
    params: dict = {"tenant": tenant_id, "start": window.start, "end": window.end}
    team_filter = ""
    if teams:
        team_filter = "AND e.team IN (" + ", ".join(f"$team{i}" for i in range(len(teams))) + ")"
        params.update({f"team{i}": t for i, t in enumerate(teams)})
    rows = con.execute(_EVENTS_SQL.format(team_filter=team_filter), params).fetchall()
    return [_Ev(wk, _step(src, act, attrs), ts, actor, bool(bot), bool(ext), team)
            for wk, src, act, ts, actor, bot, ext, team, attrs in rows]


def _mark_chains(results: list[dict]) -> None:
    """Flag A -> C when it is just A -> B followed by B -> C, so it is not counted twice.

    Example: "PR merged -> needs-qa label" exists only because "PR merged -> moved to QA"
    and "moved to QA -> needs-qa label" both happen. Automating the two direct steps covers it.
    """
    def key(step: dict) -> tuple:
        return step["source"], step["activity"], json.dumps(step["detail"], sort_keys=True)

    by_pair = {(key(r["trigger"]), json.dumps(r["condition"]), key(r["follow_up"])): r for r in results}
    for r in results:
        r["chained_via"] = None
        a, cond, c = key(r["trigger"]), json.dumps(r["condition"]), key(r["follow_up"])
        for (x, xcond, b), ab in by_pair.items():
            if x != a or xcond != cond or b == c:
                continue
            bc = by_pair.get((b, cond, c)) or by_pair.get((b, "null", c))
            if (bc and ab["occurrences"] >= r["occurrences"]
                    and ab["gap_minutes"]["p50"] <= r["gap_minutes"]["p50"]):
                r["chained_via"] = ab["pattern"].split(" -> ")[1]
                break


def find_repetition(
    con: duckdb.DuckDBPyConnection,
    tenant_id: str,
    window: Window,
    *,
    teams: list[str] | None = None,
    max_gap_minutes: int = 30,
    min_occurrences: int = 10,
    min_consistency: float = 0.5,
    include_bots: bool = False,
    top_n: int = 20,
    min_group_size: int = 3,
) -> dict:
    if max_gap_minutes < 1 or max_gap_minutes > 24 * 60:
        raise InvalidQuery("max_gap_minutes must be between 1 and 1440")
    if not 0 <= min_consistency <= 1:
        raise InvalidQuery("min_consistency must be between 0 and 1")

    events = _load(con, tenant_id, window, teams)

    # Whole-scope privacy check. Actor ids are per source, so count per source and take the
    # largest (one person may appear once in Jira and once in GitHub).
    humans_by_source: dict[str, set] = defaultdict(set)
    for e in events:
        if not e.is_bot and not e.is_external:
            humans_by_source[e.step.source].add(e.actor)
    scope_humans = max((len(s) for s in humans_by_source.values()), default=0)
    if 0 < scope_humans < min_group_size:
        return suppressed_scope(window, scope_humans)

    # Triggers and patterns are counted unconditionally (ctx None) and, separately, in the
    # context of each tag/label the work item already carried when A happened. That finds
    # rules like "when a ticket tagged billing is opened, move it to the billing group".
    triggers: Counter = Counter()          # (step, ctx)
    follow_up_total: Counter = Counter()   # all qualifying B events per step, for coverage
    patterns: dict[tuple, _Pattern] = defaultdict(_Pattern)  # (a_step, ctx, b_step)
    max_gap_s = max_gap_minutes * 60
    same_action_skipped = 0

    by_item: dict[str, list[_Ev]] = defaultdict(list)
    for e in events:
        by_item[e.work_key].append(e)
        if not e.is_external and (include_bots or not e.is_bot):
            follow_up_total[e.step] += 1

    for item, evs in by_item.items():
        tags: set[str] = set()
        for i, a in enumerate(evs):
            contexts = [None, *sorted(tags)]
            for ctx in contexts:
                triggers[(a.step, ctx)] += 1
            seen: set[Step] = set()
            for b in evs[i + 1:i + 1 + MAX_LOOKAHEAD]:
                gap_s = (b.ts - a.ts).total_seconds()
                if gap_s > max_gap_s:
                    break
                if b.step == a.step or b.step in seen:
                    continue
                if gap_s == 0 and b.actor == a.actor and b.step.source == a.step.source:
                    same_action_skipped += 1
                    continue
                if b.is_external or (b.is_bot and not include_bots):
                    continue  # customers' steps are not the organisation's work
                seen.add(b.step)
                for ctx in contexts:
                    p = patterns[(a.step, ctx, b.step)]
                    p.gaps_min.append(gap_s / 60)
                    p.items.add(item)
                    if b.is_bot:
                        p.bot += 1
                    else:
                        p.people.add(b.actor)
                        p.team_people[b.team].add(b.actor)
                    p.same_person += b.actor == a.actor
                    p.team_occ[b.team] += 1
            if a.step.activity in TAG_ACTIVITIES and a.step.detail:
                tags.add(a.step.detail)

    weeks = max((window.end - window.start).total_seconds() / (7 * 86400), 1 / 7)

    def qualifies(key) -> bool:
        n = len(patterns[key].gaps_min)
        return n >= min_occurrences and n / triggers[key[:2]] >= min_consistency

    def consistency(key) -> float:
        return len(patterns[key].gaps_min) / triggers[key[:2]]

    # Keep the unconditional pattern if it qualifies, plus the best tag context per (A, B)
    # when it is clearly more predictable (by CONTEXT_GAIN) than A alone.
    chosen, below_threshold = [], 0
    by_pair: dict[tuple, list] = defaultdict(list)
    for key in patterns:
        by_pair[(key[0], key[2])].append(key)
    for (a_step, b_step), keys in by_pair.items():
        base = (a_step, None, b_step)
        base_ok = qualifies(base)
        if base_ok:
            chosen.append(base)
        floor = consistency(base) + CONTEXT_GAIN
        ctx_keys = [k for k in keys if k[1] is not None and qualifies(k) and consistency(k) >= floor]
        if ctx_keys:
            chosen.append(max(ctx_keys, key=lambda k: (consistency(k), len(patterns[k].gaps_min), k[1])))
        elif not base_ok:
            below_threshold += 1

    results, suppressed = [], 0
    for key in chosen:
        a, ctx, b = key
        p = patterns[key]
        n = len(p.gaps_min)
        if 0 < len(p.people) < min_group_size:
            suppressed += 1
            continue
        team_rows, hidden_teams = [], 0
        for team, occ in p.team_occ.most_common():
            if 0 < len(p.team_people[team]) < min_group_size:
                hidden_teams += 1
            else:
                team_rows.append({"team": team, "occurrences": occ})
        when = f" (when tagged {ctx})" if ctx else ""
        results.append({
            "pattern": f"{a.label()}{when} -> {b.label()}",
            "trigger": a.as_dict(),
            "condition": {"has_tag": ctx} if ctx else None,
            "follow_up": b.as_dict(),
            "cross_tool": a.source != b.source,
            "occurrences": n,
            "per_week": round(n / weeks, 1),
            "work_items": len(p.items),
            "consistency": round(n / triggers[(a, ctx)], 3),
            "follow_up_coverage": round(n / follow_up_total[b], 3) if follow_up_total[b] else None,
            "gap_minutes": {"p50": round(percentile(p.gaps_min, 50), 1),
                            "p90": round(percentile(p.gaps_min, 90), 1)},
            "same_person_share": round(p.same_person / n, 3),
            "done_by_bots_share": round(p.bot / n, 3),
            "people": len(p.people),
            "teams": team_rows,
            "teams_withheld": hidden_teams,
        })

    _mark_chains(results)
    results.sort(key=lambda r: (-r["occurrences"], -r["consistency"], r["pattern"]))
    notes = [
        f"A pattern is 'after step A, someone does step B on the same work item within "
        f"{max_gap_minutes} minutes'. A linked PR and its Jira issue count as one work item.",
        "consistency = share of all A steps that were followed by B; follow_up_coverage = share of "
        "all B steps that came right after A. High values on both mean B is predictable from A.",
        "Counts are measured. They are not time savings: elapsed gaps are not effort.",
        "A pattern with a condition (when tagged X) only counts A steps on items that already had "
        "tag/label X; it is reported when the tag makes B clearly more predictable.",
    ]
    if any(r["chained_via"] for r in results):
        notes.append("Patterns with chained_via set are side effects of two direct patterns "
                     "(A -> B -> C); do not count them as separate work.")
    if same_action_skipped:
        notes.append(f"{same_action_skipped} same-instant changes by one person in one tool were "
                     "treated as a single action, not as a follow-up.")
    if not include_bots:
        notes.append("Follow-ups done by bots are excluded (already automated).")
    return envelope(
        results[:top_n],
        window=window,
        method="follow-up step mining over per-work-item event sequences",
        sample_size=len(by_item),
        suppressed_groups=suppressed,
        notes=notes,
        extra_meta={
            "parameters": {"max_gap_minutes": max_gap_minutes, "min_occurrences": min_occurrences,
                           "min_consistency": min_consistency, "include_bots": include_bots},
            "patterns_found": len(results),
            "patterns_below_threshold": below_threshold,
            "events_scanned": len(events),
        },
    )


_LABEL_RE = re.compile(
    r"^(?P<a>\w+)(?:\[(?P<a_attr>\w+)=(?P<a_val>[^\]]*)\])?"
    r"(?: \(when tagged (?P<ctx>[^)]+)\))?"
    r" -> (?P<b>\w+)(?:\[(?P<b_attr>\w+)=(?P<b_val>[^\]]*)\])?$"
)


def parse_pattern(label: str) -> tuple[tuple[str, str | None], str | None, tuple[str, str | None]]:
    """Parse a pattern label as returned by find_repetition, e.g.
    "ticket_group_changed[to=tech] -> ticket_tag_added[tag=escalated]".
    Returns ((activity_a, detail_a), tag_condition, (activity_b, detail_b))."""
    m = _LABEL_RE.match(label.strip())
    if not m:
        raise InvalidQuery(f"pattern {label!r} is not a find_repetition pattern such as "
                           "'ticket_group_changed[to=tech] -> ticket_tag_added[tag=escalated]'")
    for side in ("a", "b"):
        activity, attr = m[side], m[f"{side}_attr"]
        if attr is not None and DETAIL_ATTR.get(activity) != attr:
            raise InvalidQuery(f"pattern step {activity}[{attr}=...] is not a known step")
    return (m["a"], m["a_val"]), m["ctx"], (m["b"], m["b_val"])


def count_pattern(con, tenant_id: str, window: Window, pattern: str, *, teams: list[str] | None = None,
                  max_gap_minutes: int = 30, min_group_size: int = 3) -> dict:
    """How often one known pattern happened in a window, split into people vs automation.

    Uses the same definitions as find_repetition (same work item, within max_gap_minutes,
    same-instant same-person changes are one action, customers' steps never count), but
    keeps bot follow-ups so a step that was automated shows up as automated, not as gone.
    The manual count is withheld when 1..min_group_size-1 people did it.
    """
    (a_act, a_val), ctx, (b_act, b_val) = parse_pattern(pattern)

    def match(step: Step, activity: str, value: str | None) -> bool:
        return step.activity == activity and (value is None or step.detail == value)

    events = _load(con, tenant_id, window, teams)
    by_item: dict[str, list[_Ev]] = defaultdict(list)
    for e in events:
        by_item[e.work_key].append(e)

    triggers = manual = automated = 0
    people: set = set()
    max_gap_s = max_gap_minutes * 60
    for evs in by_item.values():
        tags: set[str] = set()
        for i, a in enumerate(evs):
            if match(a.step, a_act, a_val) and (ctx is None or ctx in tags):
                triggers += 1
                for b in evs[i + 1:i + 1 + MAX_LOOKAHEAD]:
                    gap_s = (b.ts - a.ts).total_seconds()
                    if gap_s > max_gap_s:
                        break
                    if not match(b.step, b_act, b_val) or b.step == a.step:
                        continue
                    if gap_s == 0 and b.actor == a.actor and b.step.source == a.step.source:
                        continue
                    if b.is_external:
                        continue
                    if b.is_bot:
                        automated += 1
                    else:
                        manual += 1
                        people.add(b.actor)
                    break
            if a.step.activity in TAG_ACTIVITIES and a.step.detail:
                tags.add(a.step.detail)

    weeks = max((window.end - window.start).total_seconds() / (7 * 86400), 1 / 7)
    withheld = 0 < len(people) < min_group_size
    done = manual + automated
    return {
        "pattern": pattern,
        "triggers": triggers,
        "manual": None if withheld else manual,
        "manual_per_week": None if withheld else round(manual / weeks, 1),
        "manual_withheld": withheld,
        "automated": automated,
        "automated_per_week": round(automated / weeks, 1),
        "automated_share": round(automated / done, 3) if done else None,
        "follow_up_rate": round(done / triggers, 3) if triggers else None,
        "weeks": round(weeks, 2),
    }
