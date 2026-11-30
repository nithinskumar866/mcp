"""Deterministic cross-source correlation rules.

Rule set v1 (Jira issue <- GitHub PR, link_type 'implements'):
  key_in_title   PR title contains an issue key such as PAY-123     confidence 1.0
  key_in_branch  PR head branch contains it (case-insensitive)      confidence 0.9

A PR is only linked to keys that resolve to a known Jira issue in the same
tenant. Unlinked PRs are reported, never guessed.
"""

from __future__ import annotations

import json
import re

import duckdb

ISSUE_KEY = re.compile(r"\b([A-Za-z][A-Za-z0-9]{1,9}-\d+)\b")

RULES = (("key_in_title", 1.0), ("key_in_branch", 0.9))


def correlate(con: duckdb.DuckDBPyConnection, tenant_id: str) -> dict:
    issues = {
        key.upper(): object_id
        for object_id, key in con.execute(
            "SELECT object_id, external_key FROM objects WHERE tenant_id = ? AND object_type = 'jira_issue'",
            [tenant_id],
        ).fetchall()
    }
    prs = con.execute(
        "SELECT object_id, title, attributes FROM objects WHERE tenant_id = ? AND object_type = 'github_pr'",
        [tenant_id],
    ).fetchall()

    links: dict[tuple[str, str], tuple[str, float]] = {}
    for pr_id, title, attributes in prs:
        branch = (json.loads(attributes) if attributes else {}).get("branch", "")
        for rule, confidence in RULES:
            text = (title or "") if rule == "key_in_title" else branch
            for match in ISSUE_KEY.findall(text):
                issue_id = issues.get(match.upper())
                if issue_id and (pr_id, issue_id) not in links:
                    links[(pr_id, issue_id)] = (rule, confidence)

    con.execute(
        "DELETE FROM object_links WHERE tenant_id = ? AND link_type = 'implements'", [tenant_id]
    )
    if links:
        con.executemany(
            "INSERT INTO object_links VALUES (?, ?, ?, 'implements', ?, ?)",
            [(tenant_id, pr, issue, rule, conf) for (pr, issue), (rule, conf) in links.items()],
        )
    linked_prs = len({pr for pr, _ in links})
    return {
        "prs_total": len(prs),
        "prs_linked": linked_prs,
        "pr_link_coverage": round(linked_prs / len(prs), 3) if prs else None,
        "links_by_rule": {
            rule: sum(1 for r, _ in links.values() if r == rule) for rule, _ in RULES
        },
    }
