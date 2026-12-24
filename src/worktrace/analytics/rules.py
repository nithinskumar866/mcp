"""Turn an automation candidate into something installable: a Zendesk trigger body.

Only what Zendesk's Triggers API documents is used
(developer.zendesk.com: business-rules/triggers, conditions-reference, actions-reference):

* condition "changed to X" is operator "value" (not "changed_to"); "has tag" is
  current_tags includes; "ticket created" is update_type Create.
* actions are {field, value}: current_tags adds tags; group_id, status and priority set them.

Triggers are exported with active=false so a person reviews them before switching on.
Zendesk group ids come from the importer's lookup (source_refs); where unknown, the value is
a placeholder and `unresolved` says what to fill in.
"""

from __future__ import annotations

STATUSES = ("new", "open", "pending", "hold", "solved", "closed")
PRIORITIES = ("low", "normal", "high", "urgent")
GUARD_PREFIX = "wt_done_"


def _slug(text: str) -> str:
    return "".join(c if c.isalnum() else "_" for c in text.lower()).strip("_")[:40]


def _group_value(name: str, groups: dict[str, str], unresolved: list[str]) -> str:
    if name in groups:
        return str(groups[name])
    unresolved.append(f"group id for '{name}'")
    return f"<GROUP_ID:{name}>"


def zendesk_trigger(candidate: dict, groups: dict[str, str] | None = None) -> dict:
    """Build the trigger for a support_ticket candidate from rank_automation_candidates.

    Returns {"platform": "zendesk", "available": bool, ...}. When a rule cannot express the
    step (assignment, cross-tool), available is False with a reason.
    """
    groups = groups or {}
    a, b, cond = candidate["trigger"], candidate["follow_up"], candidate.get("condition")
    if a["source"] != "zendesk" or b["source"] != "zendesk":
        return {"platform": "zendesk", "available": False,
                "reason": "this step crosses tools; it needs an integration, not a Zendesk trigger"}

    unresolved: list[str] = []
    notes: list[str] = []
    all_conditions: list[dict] = []
    detail = next(iter(a["detail"].values())) if a.get("detail") else None
    needs_guard = False

    if a["activity"] == "ticket_group_changed":
        all_conditions.append({"field": "group_id", "operator": "value",
                               "value": _group_value(detail, groups, unresolved)})
    elif a["activity"] == "ticket_status_changed":
        if detail not in STATUSES:
            return {"platform": "zendesk", "available": False, "reason": f"unknown status {detail!r}"}
        all_conditions.append({"field": "status", "operator": "value", "value": detail})
    elif a["activity"] == "ticket_priority_changed":
        if detail not in PRIORITIES:
            return {"platform": "zendesk", "available": False, "reason": f"unknown priority {detail!r}"}
        all_conditions.append({"field": "priority", "operator": "value", "value": detail})
    elif a["activity"] == "ticket_tag_added":
        all_conditions.append({"field": "current_tags", "operator": "includes", "value": detail})
        needs_guard = True
        notes.append("Zendesk has no 'tag was just added' condition, so this fires on any update while the "
                     "tag is present. A guard tag stops it firing more than once per ticket.")
    elif a["activity"] == "ticket_created":
        all_conditions.append({"field": "update_type", "value": "Create"})
    else:
        return {"platform": "zendesk", "available": False,
                "reason": f"a trigger cannot start from '{a['activity']}'"}

    if cond and cond.get("has_tag"):
        all_conditions.append({"field": "current_tags", "operator": "includes", "value": cond["has_tag"]})

    b_detail = next(iter(b["detail"].values())) if b.get("detail") else None
    actions: list[dict] = []
    if b["activity"] == "ticket_tag_added":
        actions.append({"field": "current_tags", "value": b_detail})
    elif b["activity"] == "ticket_group_changed":
        actions.append({"field": "group_id", "value": _group_value(b_detail, groups, unresolved)})
    elif b["activity"] == "ticket_status_changed":
        if b_detail not in STATUSES:
            return {"platform": "zendesk", "available": False, "reason": f"unknown status {b_detail!r}"}
        actions.append({"field": "status", "value": b_detail})
    elif b["activity"] == "ticket_priority_changed":
        if b_detail not in PRIORITIES:
            return {"platform": "zendesk", "available": False, "reason": f"unknown priority {b_detail!r}"}
        actions.append({"field": "priority", "value": b_detail})
    elif b["activity"] == "ticket_assigned":
        return {"platform": "zendesk", "available": False,
                "reason": "assignment needs a routing rule (skills or round robin), not a plain trigger"}
    else:
        return {"platform": "zendesk", "available": False, "reason": f"a trigger cannot '{b['activity']}'"}

    title = f"WorkTrace: {candidate['suggested_rule'].rstrip('.')}"
    if needs_guard:
        guard = GUARD_PREFIX + _slug(f"{a['activity']}_{detail}_{b['activity']}_{b_detail}")
        all_conditions.append({"field": "current_tags", "operator": "not_includes", "value": guard})
        actions.append({"field": "current_tags", "value": guard})

    body = {"trigger": {"title": title[:255], "active": False,
                        "conditions": {"all": all_conditions, "any": []}, "actions": actions}}
    notes.append("Exported with active=false: review it in Admin Center > Objects and rules > Triggers, "
                 "then switch it on.")
    if unresolved:
        notes.append("Replace each <GROUP_ID:name> with the group's id from Admin Center > People > Groups "
                     "(the id is in the URL), or re-import so WorkTrace learns the ids.")
    return {
        "platform": "zendesk",
        "available": True,
        "body": body,
        "api": {"method": "POST", "path": "/api/v2/triggers",
                "docs": "https://developer.zendesk.com/api-reference/ticketing/business-rules/triggers/"},
        "unresolved": unresolved,
        "notes": notes,
    }
