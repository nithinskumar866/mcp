"""rank_automation_candidates: which repeated manual steps are most worth automating.

Builds on find_repetition. Two kinds of numbers come back, kept strictly apart:

* measured: how often the step happens, how predictable it is, how many people do it.
* estimate: time (and optionally cost) saved, computed ONLY from assumptions the caller
  supplies (minutes_per_step, cost_per_hour). With no assumptions there is no estimate.

Ranking uses measured values only: predictable manual steps per week
(= follow-ups per week x consistency). An automation that fires on every trigger is
right `consistency` of the time, so low-consistency patterns are pushed down.
"""

from __future__ import annotations

from worktrace.analytics.common import InvalidQuery, Window
from worktrace.analytics.repetition import find_repetition
from worktrace.analytics.rules import zendesk_trigger

# Actions that need a person's judgment: a rule cannot do them, so they are never candidates.
JUDGMENT_ACTIVITIES = {
    "pr_reviewed": "a review needs a person's judgment",
    "pr_commit_pushed": "pushing code is the work itself",
    "pr_opened": "opening a PR is the work itself",
    "ticket_replied": "replying to a customer needs a person (a macro can help, not a rule)",
    "ticket_note_added": "an internal note is the agent's own work",
    "ticket_created": "creating a ticket is the customer's or agent's own request",
}

_TRIGGER_TEXT = {
    "issue_created": "a Jira issue is created",
    "issue_assigned": "a Jira issue is assigned",
    "issue_status_changed": "a Jira issue moves to {}",
    "issue_label_added": "label '{}' is added to a Jira issue",
    "issue_resolved": "a Jira issue is resolved",
    "pr_opened": "a pull request is opened",
    "pr_commit_pushed": "a commit is pushed to a pull request",
    "pr_checks_completed": "CI checks finish with '{}'",
    "pr_reviewed": "a pull request review is submitted ({})",
    "pr_merged": "a pull request is merged",
    "ticket_created": "a ticket is created",
    "ticket_status_changed": "a ticket's status changes to {}",
    "ticket_group_changed": "a ticket is moved to group {}",
    "ticket_tag_added": "tag '{}' is added to a ticket",
    "ticket_assigned": "a ticket is assigned",
    "ticket_priority_changed": "a ticket's priority changes to {}",
    "ticket_replied": "a public reply is posted on a ticket",
}
_ACTION_TEXT = {
    "issue_created": "create a Jira issue",
    "issue_assigned": "assign the {issue} (needs an assignment rule)",
    "issue_status_changed": "move the {issue} to {}",
    "issue_label_added": "add label '{}' to the {issue}",
    "issue_resolved": "resolve the {issue}",
    "pr_merged": "merge the pull request (auto-merge)",
    "pr_checks_completed": "run CI checks",
    "ticket_status_changed": "set the ticket status to {}",
    "ticket_group_changed": "move the ticket to group {}",
    "ticket_tag_added": "add tag '{}' to the ticket",
    "ticket_assigned": "assign the ticket (needs an assignment rule)",
    "ticket_priority_changed": "set the ticket priority to {}",
}


def _text(table: dict, step: dict, issue: str = "Jira issue") -> str:
    template = table.get(step["activity"], step["activity"].replace("_", " "))
    detail = next(iter(step["detail"].values())) if step["detail"] else ""
    return template.format(detail, issue=issue)


def suggested_rule(pattern: dict) -> str:
    issue = "linked Jira issue" if pattern["cross_tool"] else "Jira issue"
    condition = (f" and it has tag '{pattern['condition']['has_tag']}'"
                 if pattern.get("condition") else "")
    return (f"When {_text(_TRIGGER_TEXT, pattern['trigger'])}{condition}, "
            f"{_text(_ACTION_TEXT, pattern['follow_up'], issue)}.")


STATUS_ACTIVITIES = {"issue_status_changed", "ticket_status_changed"}


def _target_category(pattern: dict, categories: dict) -> str | None:
    b = pattern["follow_up"]
    if b["activity"] not in STATUS_ACTIVITIES or not b["detail"]:
        return None
    return categories.get((b["source"], b["detail"]["to"]))


def _is_work_pickup(pattern: dict, categories: dict) -> bool:
    """'Moved to group X -> someone else sets In Progress' is a person picking the work up.
    Only judged within one tool: actor pseudonyms differ across tools, so cross-tool
    patterns never look like the same person."""
    return (not pattern["cross_tool"] and _target_category(pattern, categories) == "indeterminate"
            and pattern["same_person_share"] < 0.5)


def rank_automation_candidates(
    con,
    tenant_id: str,
    window: Window,
    *,
    teams: list[str] | None = None,
    minutes_per_step: float | None = None,
    cost_per_hour: float | None = None,
    max_gap_minutes: int = 30,
    min_occurrences: int = 10,
    min_consistency: float = 0.5,
    top_n: int = 10,
    min_group_size: int = 3,
) -> dict:
    if minutes_per_step is not None and not 0 < minutes_per_step <= 480:
        raise InvalidQuery("minutes_per_step must be between 0 and 480")
    if cost_per_hour is not None:
        if minutes_per_step is None:
            raise InvalidQuery("cost_per_hour needs minutes_per_step (cost is derived from time).")
        if cost_per_hour <= 0:
            raise InvalidQuery("cost_per_hour must be positive")

    found = find_repetition(
        con, tenant_id, window, teams=teams, max_gap_minutes=max_gap_minutes,
        min_occurrences=min_occurrences, min_consistency=min_consistency,
        include_bots=False, top_n=10_000, min_group_size=min_group_size,
    )
    if found["data"] is None:  # whole scope withheld for privacy
        return found

    categories = {(src, status): cat for src, status, cat in con.execute(
        "SELECT source, status, category FROM status_map WHERE tenant_id = ?", [tenant_id]).fetchall()}
    zendesk_groups = {name: ext for name, ext in con.execute(
        "SELECT name, external_id FROM source_refs WHERE tenant_id = ? AND source = 'zendesk' AND kind = 'group'",
        [tenant_id]).fetchall()}

    candidates, excluded = [], []
    for p in found["data"]:
        activity = p["follow_up"]["activity"]
        if p["chained_via"]:
            excluded.append({"pattern": p["pattern"],
                             "reason": f"side effect of the step via {p['chained_via']}"})
            continue
        if activity in JUDGMENT_ACTIVITIES:
            excluded.append({"pattern": p["pattern"], "reason": JUDGMENT_ACTIVITIES[activity]})
            continue
        if _target_category(p, categories) == "done":
            excluded.append({"pattern": p["pattern"],
                             "reason": "resolving or closing work is a person's decision"})
            continue
        if _is_work_pickup(p, categories):
            excluded.append({"pattern": p["pattern"],
                             "reason": "a different person moving the item into an active status is "
                                       "someone starting work, not a mechanical step"})
            continue
        predictable = p["per_week"] * p["consistency"]
        c = {
            "pattern": p["pattern"],
            "condition": p["condition"],
            "suggested_rule": suggested_rule(p),
            "where": "integration between tools" if p["cross_tool"] else "native automation in the tool",
            "measured": {
                "manual_steps_per_week": p["per_week"],
                "predictable_steps_per_week": round(predictable, 1),
                "occurrences": p["occurrences"],
                "work_items": p["work_items"],
                "consistency": p["consistency"],
                "follow_up_coverage": p["follow_up_coverage"],
                "wrong_fire_rate": round(1 - p["consistency"], 3),
                "gap_minutes_p50": p["gap_minutes"]["p50"],
                "people": p["people"],
                "teams": p["teams"],
            },
            "estimate": None,
            "deploy": (zendesk_trigger({**p, "suggested_rule": suggested_rule(p)}, zendesk_groups)
                       if p["trigger"]["source"] == "zendesk" or p["follow_up"]["source"] == "zendesk"
                       else {"platform": "jira", "available": False,
                             "reason": "Jira automation rules are built in the Jira UI; use suggested_rule"}),
        }
        if minutes_per_step is not None:
            hours_week = p["per_week"] * minutes_per_step / 60
            est = {
                "basis": "estimate",
                "hours_saved_per_week": round(hours_week, 1),
                "hours_saved_per_year": round(hours_week * 52, 0),
                "formula": "manual_steps_per_week x minutes_per_step / 60 (x 52 per year)",
                "assumptions": {"minutes_per_step": minutes_per_step},
            }
            if cost_per_hour is not None:
                est["cost_saved_per_year"] = round(hours_week * 52 * cost_per_hour, 0)
                est["formula"] += "; cost = hours_saved_per_year x cost_per_hour"
                est["assumptions"]["cost_per_hour"] = cost_per_hour
            c["estimate"] = est
        candidates.append((predictable, c))

    candidates.sort(key=lambda t: (-t[0], t[1]["pattern"]))
    ranked = [dict(rank=i + 1, **c) for i, (_, c) in enumerate(candidates[:top_n])]

    meta = found["meta"]
    notes = [
        "Ranked by measured predictable_steps_per_week = manual_steps_per_week x consistency.",
        "wrong_fire_rate = share of triggers where people did NOT do the step; a rule firing on every "
        "trigger would be wrong this often, so check those cases before automating.",
        "deploy.body (Zendesk) is a ready-to-install trigger exported with active=false; a person reviews "
        "and enables it. Fill any <GROUP_ID:...> placeholders listed in deploy.unresolved.",
    ]
    if minutes_per_step is None:
        notes.append("No savings estimate: pass minutes_per_step (your assumption of hands-on time "
                     "per manual step) to get one.")
    else:
        notes.append("Each `estimate` is computed only from the caller's assumptions shown with it; "
                     "it is not measured. Elapsed gaps between steps were not used as effort.")
    notes += [n for n in meta["notes"] if not n.startswith("Low sample size")]
    meta.update(notes=notes, method="rank find_repetition patterns by predictable manual volume",
                excluded=excluded,
                estimate_assumptions=({"minutes_per_step": minutes_per_step, "cost_per_hour": cost_per_hour}
                                      if minutes_per_step is not None else None))
    return {"data": ranked, "meta": meta}
