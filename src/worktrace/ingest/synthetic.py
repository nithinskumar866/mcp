"""Deterministic synthetic Jira + GitHub event generator.

Produces a realistic-looking software delivery history with *known, injected*
characteristics so the analytics can be validated against ground truth:

* payments: slow QA (QA is the bottleneck)
* mobile:   slow first PR review (review is the bottleneck)
* platform: healthy baseline
* ~30% of PRs carry no issue key (unlinked work), some keys only in the branch
* a manual, repetitive "needs-qa" labelling step on every QA hand-off
* a CI bot that reacts to every push (bot activity, never counted as people)
"""

from __future__ import annotations

import random
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone

import duckdb

from worktrace.ingest.correlate import correlate
from worktrace.ingest.store import EventWriter
from worktrace.privacy import pseudonymize


@dataclass(frozen=True)
class TeamProfile:
    key: str               # Jira project key
    devs: int
    issues_per_day: float
    first_review_median_h: float
    qa_median_h: float


TEAMS: dict[str, TeamProfile] = {
    "platform": TeamProfile("PLAT", devs=6, issues_per_day=1.4, first_review_median_h=4, qa_median_h=6),
    "payments": TeamProfile("PAY", devs=5, issues_per_day=1.0, first_review_median_h=5, qa_median_h=40),
    "mobile": TeamProfile("MOB", devs=5, issues_per_day=1.2, first_review_median_h=30, qa_median_h=8),
}

SYNTH_STATUSES = {"To Do": "new", "In Progress": "indeterminate", "In Review": "indeterminate",
                  "QA": "indeterminate", "Done": "done"}

SUMMARIES = [
    "Add retry to {x} client", "Fix pagination in {x} list", "Migrate {x} to new schema",
    "Improve {x} error messages", "Remove deprecated {x} flag", "Add metrics for {x}",
    "Handle timeout in {x}", "Refactor {x} validation", "Update {x} dependencies",
]
NOUNS = ["invoice", "ledger", "checkout", "session", "profile", "webhook", "export", "search", "cache"]


@dataclass
class SynthConfig:
    days: int = 90
    seed: int = 42
    end: datetime | None = None   # defaults to now (UTC, hour-truncated)
    tenant_id: str = "demo"


def generate(con: duckdb.DuckDBPyConnection, cfg: SynthConfig, pseudonym_key: bytes) -> dict:
    end = cfg.end or datetime.now(timezone.utc).replace(tzinfo=None, minute=0, second=0, microsecond=0)
    start = end - timedelta(days=cfg.days)
    gen = _Generator(random.Random(cfg.seed), EventWriter(con, cfg.tenant_id), pseudonym_key, end)
    for status, category in SYNTH_STATUSES.items():
        gen.writer.status_category("jira", status, category)
    for team, profile in TEAMS.items():
        gen.team(team, profile, start)
    counts = gen.writer.flush()
    for source in ("jira", "github"):
        con.execute(
            "INSERT OR REPLACE INTO sync_state VALUES (?, ?, ?, 'synthetic')", [cfg.tenant_id, source, end]
        )
    return {
        "window": {"start": start.isoformat(), "end": end.isoformat()},
        **counts,
        "correlation": correlate(con, cfg.tenant_id),
    }


class _Generator:
    def __init__(self, rng: random.Random, writer: EventWriter, key: bytes, end: datetime) -> None:
        self.rng = rng
        self.writer = writer
        self.key = key
        self.end = end
        self.n = 0
        self.pr_number = 0
        self.ci_bot = writer.actor(pseudonymize(key, "github", "ci-bot[bot]"), "github", None, is_bot=True)

    # -- helpers ---------------------------------------------------------------
    def dur(self, median_h: float, sigma: float = 0.6) -> timedelta:
        return timedelta(hours=median_h * self.rng.lognormvariate(0, sigma))

    def ev(self, source, activity, ts, actor, subject, team, attributes=None, related=None) -> None:
        if ts > self.end:
            return  # the future has not happened yet
        self.n += 1
        self.writer.event(f"{source}-{self.n:07d}", source, activity, ts, actor, subject,
                          team=team, attributes=attributes, related=related)

    # -- simulation ------------------------------------------------------------
    def team(self, team: str, p: TeamProfile, start: datetime) -> None:
        people = [f"{team}-eng-{i}" for i in range(p.devs)]
        jira = {u: self.writer.actor(pseudonymize(self.key, "jira", u), "jira", team) for u in people}
        gh = {u: self.writer.actor(pseudonymize(self.key, "github", u), "github", team) for u in people}

        t = start
        seq = 0
        while True:
            t += timedelta(hours=self.rng.expovariate(p.issues_per_day / 24))
            if t > self.end:
                break
            seq += 1
            self.issue(team, p, f"{p.key}-{seq}", t, people, jira, gh)

    def issue(self, team, p, key, created, people, jira, gh) -> None:
        rng = self.rng
        summary = rng.choice(SUMMARIES).format(x=rng.choice(NOUNS))
        issue_id = self.writer.object(f"jira:{key}", "jira_issue", "jira", key, created,
                                      title=summary, team=team,
                                      attributes={"issue_type": rng.choice(["Story", "Bug", "Task"])})
        reporter, assignee = rng.sample(people, 2)
        reviewers = [u for u in people if u != assignee]
        status = "To Do"

        def move(to: str, ts: datetime, who: str) -> None:
            nonlocal status
            self.ev("jira", "issue_status_changed", ts, jira[who], issue_id, team, {"from": status, "to": to})
            status = to

        self.ev("jira", "issue_created", created, jira[reporter], issue_id, team, {"status": status})
        t = created + self.dur(20)
        self.ev("jira", "issue_assigned", t, jira[reporter], issue_id, team)
        move("In Progress", t, assignee)

        uses_pr = rng.random() < 0.85
        for qa_attempt in range(2):
            t += self.dur(14)
            move("In Review", t, assignee)
            if uses_pr:
                t = self.pull_request(team, p, key, summary, t, assignee, reviewers, gh, move)
            else:
                t += self.dur(3)
            move("QA", t, assignee)
            # Manual, repetitive hand-off step: a human labels every ticket for QA.
            self.ev("jira", "issue_label_added", t + timedelta(minutes=2), jira[assignee], issue_id, team,
                    {"label": "needs-qa"})
            t += self.dur(p.qa_median_h)
            qa = rng.choice(reviewers)
            if qa_attempt == 0 and rng.random() < 0.12:
                move("In Progress", t, qa)  # QA failed, back to development
                continue
            move("Done", t, qa)
            self.ev("jira", "issue_resolved", t, jira[qa], issue_id, team)
            break

        if rng.random() < 0.05:  # occasional reopen, quick fix
            t += self.dur(72)
            move("In Progress", t, reporter)
            t += self.dur(6)
            move("Done", t, assignee)
            self.ev("jira", "issue_resolved", t, jira[assignee], issue_id, team)

    def pull_request(self, team, p, key, summary, t, author, reviewers, gh, move) -> datetime:
        rng = self.rng
        self.pr_number += 1
        number = self.pr_number
        slug = summary.lower().replace(" ", "-")
        roll = rng.random()
        if roll < 0.55:
            title, branch = f"{key}: {summary}", f"feature/{slug}"
        elif roll < 0.70:
            title, branch = summary, f"feature/{key.lower()}-{slug}"
        else:
            title, branch = summary, f"feature/{slug}"  # unlinked work
        if t > self.end:
            return t
        pr_id = self.writer.object(f"github:acme/{team}#{number}", "github_pr", "github",
                                   f"acme/{team}#{number}", t, title=title, team=team,
                                   attributes={"branch": branch, "repo": f"acme/{team}"})
        self.ev("github", "pr_opened", t, gh[author], pr_id, team)
        self.ev("github", "pr_checks_completed", t + self.dur(0.3, 0.3), self.ci_bot, pr_id, team,
                {"conclusion": "success" if rng.random() < 0.9 else "failure"})

        t += self.dur(p.first_review_median_h)
        for round_ in range(3):
            reviewer = rng.choice(reviewers)
            if round_ < 2 and rng.random() < 0.3:
                self.ev("github", "pr_reviewed", t, gh[reviewer], pr_id, team, {"state": "changes_requested"})
                move("In Progress", t, author)
                t += self.dur(4)
                self.ev("github", "pr_commit_pushed", t, gh[author], pr_id, team)
                self.ev("github", "pr_checks_completed", t + self.dur(0.3, 0.3), self.ci_bot, pr_id, team,
                        {"conclusion": "success"})
                move("In Review", t, author)
                t += self.dur(p.first_review_median_h * 0.4)
                continue
            self.ev("github", "pr_reviewed", t, gh[reviewer], pr_id, team, {"state": "approved"})
            break
        t += self.dur(1.5)
        self.ev("github", "pr_merged", t, gh[author], pr_id, team)
        return t
