"""WorkTrace MCP server: exposes deterministic work intelligence to MCP clients."""

from __future__ import annotations

import json
import time
from collections.abc import Callable
from contextlib import contextmanager
from typing import Annotated, Any, Literal

from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError
import duckdb
from mcp_types import ToolAnnotations
from pydantic import BaseModel, Field

from worktrace import __version__
from worktrace.analytics.activity import query_activity as _query_activity
from worktrace.analytics import decisions as _decisions
from worktrace.analytics.common import InvalidQuery, Window, resolve_window
from worktrace.analytics.flow import compare_periods as _compare_periods
from worktrace.analytics.flow import find_bottlenecks as _find_bottlenecks
from worktrace.analytics.automation import rank_automation_candidates as _rank_automation_candidates
from worktrace.analytics.repetition import find_repetition as _find_repetition
from worktrace.analytics.cycle_time import _METRIC_DOCS
from worktrace.analytics.cycle_time import get_cycle_time as _get_cycle_time
from worktrace.config import Settings, load_settings
from worktrace.db import DatabaseNotFound, connect, rows_as_dicts
from worktrace.ingest.correlate import RULES
from worktrace.schema import ACTIVITIES

INSTRUCTIONS = """\
WorkTrace provides measured intelligence about how work flows through an organisation's
tools (Jira, GitHub, Zendesk). All numbers are computed deterministically from recorded
events; report them as returned and do not invent figures.

Rules for interpreting results:
- meta.basis = "measured" means derived from recorded events. Never present an estimate as measured.
- Any object with basis = "estimate" is computed from assumptions the user supplied; always state
  those assumptions with it. Never invent assumptions such as minutes_per_step: ask the user.
- Durations are elapsed calendar time, not effort. Do not convert them into hours of work.
- Respect meta.notes (low sample sizes, suppressed groups, unlinked work) when explaining results.
- WorkTrace describes processes and teams, never individuals. Do not attempt to infer individuals.
- Support tickets: statuses in the 'waiting' category (pending, on-hold) are time waiting on the
  customer or a third party. Do not call them the team's bottleneck; use largest_stage_team_controlled.
  Customers are one anonymous external party and never count as staff.
- Decisions: after the user decides to change something (e.g. automate a candidate), offer
  record_decision with the date it takes effect. check_decision later compares before vs after;
  report its verdict with the caveat that before/after does not prove cause. Never put people's
  names, contact details or secrets in decision text.
Read worktrace://metrics for metric definitions and worktrace://sources for data coverage.
"""

READ_ONLY = ToolAnnotations(readOnlyHint=True, idempotentHint=True, openWorldHint=False)
WRITES = ToolAnnotations(readOnlyHint=False, destructiveHint=False, idempotentHint=False, openWorldHint=False)
DELETES = ToolAnnotations(readOnlyHint=False, destructiveHint=True, idempotentHint=True, openWorldHint=False)

Days = Annotated[int, Field(ge=1, le=730, description="Look-back window in days, ending at `end` (or now).")]
IsoDate = Annotated[str | None, Field(description="ISO-8601 date/datetime (UTC). Overrides `days` when set.")]
EndDate = Annotated[str | None, Field(description="ISO-8601 date/datetime (UTC), exclusive. Defaults to now.")]
Teams = Annotated[list[str] | None, Field(description="Restrict to these owning teams.")]
Entity = Annotated[Literal["jira_issue", "github_pr", "support_ticket"],
                   Field(description="Work item type to analyse.")]


class AnalysisResult(BaseModel):
    """Every WorkTrace tool returns data plus provenance metadata."""

    data: Any = Field(description="The result payload.")
    meta: dict[str, Any] = Field(
        description="Provenance: basis (measured|estimate), window, sample_size, method, "
                    "suppressed_groups and notes that must be considered when interpreting `data`."
    )


def build_server(settings: Settings | None = None) -> MCPServer:
    settings = settings or load_settings()
    server = MCPServer(
        name="worktrace",
        title="WorkTrace",
        description="Work intelligence: how work flows across tools, where it waits, what repeats.",
        instructions=INSTRUCTIONS,
        version=__version__,
    )

    @contextmanager
    def db():
        con = connect(settings.db_path, read_only=True)
        try:
            yield con
        finally:
            con.close()

    @contextmanager
    def write_db():
        if not settings.db_path.exists():
            raise ToolError(f"No WorkTrace database at {settings.db_path}. Import or seed data first.")
        # Readers hold the file only for the length of one call, so a short retry is enough.
        for attempt in range(10):
            try:
                con = connect(settings.db_path)
                break
            except duckdb.IOException as exc:
                if attempt == 9:
                    raise ToolError("The WorkTrace database is busy (another process is using it). "
                                    "Try again in a moment.") from exc
                time.sleep(0.2)
        try:
            yield con
        finally:
            con.close()

    def run_decision(fn: Callable, *, write: bool = False, **kwargs) -> AnalysisResult:
        try:
            with (write_db() if write else db()) as con:
                return AnalysisResult(**fn(con, settings.tenant_id, **kwargs))
        except (InvalidQuery, DatabaseNotFound) as exc:
            raise ToolError(str(exc)) from exc

    def run(fn: Callable, window_args: tuple | Callable[[], dict], **kwargs) -> AnalysisResult:
        # Expected failures (bad arguments, no data yet) become clean tool errors for the client.
        try:
            windows = (window_args() if callable(window_args)
                       else {"window": resolve_window(*window_args)})
            with db() as con:
                result = fn(con, settings.tenant_id, min_group_size=settings.min_group_size,
                            **windows, **kwargs)
            return AnalysisResult(**result)
        except (InvalidQuery, DatabaseNotFound) as exc:
            raise ToolError(str(exc)) from exc

    @server.tool(title="Query work activity", annotations=READ_ONLY, structured_output=True)
    def query_activity(
        days: Days = 30,
        start: IsoDate = None,
        end: EndDate = None,
        group_by: Annotated[
            list[Literal["activity", "source", "team", "object_type", "day", "week"]] | None,
            Field(description="Dimensions to group by. Empty = one total row. There is no per-person grouping."),
        ] = None,
        sources: Annotated[list[Literal["jira", "github", "zendesk"]] | None,
                           Field(description="Filter by source system.")] = None,
        activities: Annotated[
            list[str] | None, Field(description="Filter by canonical activity names (see worktrace://metrics).")
        ] = None,
        teams: Teams = None,
        object_types: Annotated[
            list[Literal["jira_issue", "github_pr", "support_ticket"]] | None,
            Field(description="Filter by work item type.")
        ] = None,
        include_bots: Annotated[bool, Field(description="Include bot/automation actors.")] = False,
        limit: Annotated[int, Field(ge=1, le=5000)] = 200,
    ) -> AnalysisResult:
        """Count work events across connected tools, filtered and grouped.

        Use for "how much / what kind of work happened" questions: activity volume by team,
        by activity type, trends by day or week. Returns event counts and distinct work items.
        """
        return run(
            _query_activity,
            (days, start, end),
            group_by=group_by, sources=sources, activities=activities, teams=teams,
            object_types=object_types, include_bots=include_bots, limit=limit,
        )

    @server.tool(title="Get cycle time", annotations=READ_ONLY, structured_output=True)
    def get_cycle_time(
        entity: Annotated[
            Literal["jira_issue", "github_pr", "support_ticket"],
            Field(description="jira_issue: lead time and time per status. "
                              "github_pr: PR lead time, time to first review, review to merge. "
                              "support_ticket: resolution time, time to first response, time per status, "
                              "group reassignments."),
        ],
        days: Days = 30,
        start: IsoDate = None,
        end: EndDate = None,
        teams: Teams = None,
        group_by_team: Annotated[bool, Field(description="Return one result group per team.")] = False,
        stage_breakdown: Annotated[
            bool, Field(description="jira_issue only: include time spent per status, ranked by share.")
        ] = True,
        percentiles: Annotated[list[int] | None, Field(description="Percentiles to report, default [50, 75, 90].")] = None,
    ) -> AnalysisResult:
        """Elapsed-time statistics for work items completed in the window.

        Use for "how long does work take" and "where does it wait" questions. The stage
        breakdown for Jira issues shows which status consumes the most delivery time
        (the bottleneck). Durations are calendar hours, not effort.
        """
        return run(
            _get_cycle_time,
            (days, start, end),
            entity=entity, teams=teams, group_by_team=group_by_team,
            stage_breakdown=stage_breakdown, percentiles=percentiles,
        )

    @server.tool(title="Find bottlenecks", annotations=READ_ONLY, structured_output=True)
    def find_bottlenecks(
        entity: Entity,
        days: Days = 30,
        start: IsoDate = None,
        end: EndDate = None,
        teams: Teams = None,
        top_n: Annotated[int, Field(ge=1, le=50, description="Max stages / stuck rows returned.")] = 10,
    ) -> AnalysisResult:
        """Diagnose where delivery flow loses time.

        Returns three views over the window: (1) stages ranked by share of lead time for
        completed items, with their category (queue vs active); (2) stuck work: open items
        whose time in their current stage exceeds the p90 of completed items; (3) rework:
        how often and how long items go back to an earlier stage. Use for "where are we
        slow / what is blocking delivery" questions. Call once per team for team detail.
        """
        return run(_find_bottlenecks, (days, start, end), entity=entity, teams=teams, top_n=top_n)

    @server.tool(title="Compare periods", annotations=READ_ONLY, structured_output=True)
    def compare_periods(
        entity: Entity,
        metric: Annotated[
            Literal["lead_time", "time_to_first_review", "first_review_to_merge", "stage_time",
                    "throughput", "arrivals", "rework_rate"],
            Field(description="Durations: lead_time, stage_time (needs `stage`), time_to_first_review / "
                              "first_review_to_merge (github_pr). Rates: throughput (completed per week), "
                              "arrivals (created per week), rework_rate (share of completed with rework)."),
        ],
        stage: Annotated[str | None, Field(description="Stage name for metric=stage_time, e.g. 'QA'.")] = None,
        days: Annotated[int, Field(ge=1, le=365, description="If explicit periods are not given: compare "
                                   "the last `days` (ending at `end`) with the `days` before that.")] = 30,
        end: EndDate = None,
        baseline_start: IsoDate = None,
        baseline_end: IsoDate = None,
        comparison_start: IsoDate = None,
        comparison_end: IsoDate = None,
        teams: Teams = None,
    ) -> AnalysisResult:
        """Measure whether a metric changed between two non-overlapping periods.

        Returns both periods' values, the change, its direction, and a significance test
        (Mann-Whitney U for durations, Poisson for rates, two-proportion z for rework).
        Use for "did X get better or worse", before/after a process or automation change.
        """
        def windows() -> dict:
            explicit = [baseline_start, baseline_end, comparison_start, comparison_end]
            if any(explicit):
                if not all(explicit):
                    raise InvalidQuery("Give all four of baseline_start, baseline_end, comparison_start, "
                                       "comparison_end, or none of them (then `days` is used).")
                return {"baseline": resolve_window(None, baseline_start, baseline_end),
                        "comparison": resolve_window(None, comparison_start, comparison_end)}
            comparison = resolve_window(days, None, end)
            return {"baseline": Window(comparison.start - (comparison.end - comparison.start), comparison.start),
                    "comparison": comparison}

        return run(_compare_periods, windows, entity=entity, metric=metric, stage=stage, teams=teams)

    @server.tool(title="Find repetition", annotations=READ_ONLY, structured_output=True)
    def find_repetition(
        days: Days = 30,
        start: IsoDate = None,
        end: EndDate = None,
        teams: Teams = None,
        max_gap_minutes: Annotated[
            int, Field(ge=1, le=1440, description="B must follow A within this many minutes.")
        ] = 30,
        min_occurrences: Annotated[int, Field(ge=1, le=10000, description="Hide rarer patterns.")] = 10,
        min_consistency: Annotated[
            float, Field(ge=0, le=1, description="Hide patterns where B follows fewer than this share of A's.")
        ] = 0.5,
        include_bots: Annotated[
            bool, Field(description="Also show follow-ups done by bots (already automated).")
        ] = False,
        top_n: Annotated[int, Field(ge=1, le=100)] = 20,
    ) -> AnalysisResult:
        """Find manual follow-up steps that people repeat across work items and tools.

        A pattern is "after step A on a work item, a person does step B on the same item
        within max_gap_minutes", e.g. "ticket moved to QA -> someone adds the needs-qa label"
        or "PR merged -> someone moves the Jira ticket". A linked PR and its issue are one
        work item. High consistency and coverage mean B is predictable from A, which makes
        it a candidate for automation. Returns counts only, never time savings.
        """
        return run(
            _find_repetition,
            (days, start, end),
            teams=teams, max_gap_minutes=max_gap_minutes, min_occurrences=min_occurrences,
            min_consistency=min_consistency, include_bots=include_bots, top_n=top_n,
        )

    @server.tool(title="Rank automation candidates", annotations=READ_ONLY, structured_output=True)
    def rank_automation_candidates(
        days: Days = 30,
        start: IsoDate = None,
        end: EndDate = None,
        teams: Teams = None,
        minutes_per_step: Annotated[
            float | None,
            Field(gt=0, le=480, description="YOUR assumption of hands-on minutes per manual step. Only "
                                            "set it if the user gave one; without it no savings are estimated."),
        ] = None,
        cost_per_hour: Annotated[
            float | None,
            Field(gt=0, description="YOUR assumption of cost per hour of work (needs minutes_per_step).")
        ] = None,
        max_gap_minutes: Annotated[int, Field(ge=1, le=1440)] = 30,
        min_occurrences: Annotated[int, Field(ge=1, le=10000)] = 10,
        min_consistency: Annotated[float, Field(ge=0, le=1)] = 0.5,
        top_n: Annotated[int, Field(ge=1, le=50)] = 10,
    ) -> AnalysisResult:
        """Rank repeated manual steps by how worth automating they are.

        Each candidate has a suggested rule ("When a PR is merged, move the linked Jira issue
        to QA"), measured volume and predictability, and, only if the user supplied
        minutes_per_step, an `estimate` of time saved that is labelled basis=estimate with
        its assumptions. Never present the estimate as measured, and never invent
        minutes_per_step: ask the user for it.
        """
        return run(
            _rank_automation_candidates,
            (days, start, end),
            teams=teams, minutes_per_step=minutes_per_step, cost_per_hour=cost_per_hour,
            max_gap_minutes=max_gap_minutes, min_occurrences=min_occurrences,
            min_consistency=min_consistency, top_n=top_n,
        )

    @server.tool(title="Record a decision", annotations=WRITES, structured_output=True)
    def record_decision(
        title: Annotated[str, Field(max_length=500, description="What was decided, e.g. 'Trigger adds tag "
                                    "escalated when a ticket moves to tech'. No names, contact details or secrets.")],
        entity: Entity,
        decided_on: Annotated[str | None, Field(description="ISO date the change took effect (UTC). "
                                                "Default: now.")] = None,
        teams: Annotated[list[str] | None, Field(description="Teams whose metrics should be checked. "
                                                 "Default: all.")] = None,
        metrics: Annotated[
            list[Literal["lead_time", "time_to_first_review", "first_review_to_merge", "stage_time",
                         "throughput", "arrivals", "rework_rate"]] | None,
            Field(description="Metrics to check later. Default: support_ticket lead_time + rework_rate; "
                              "jira_issue lead_time + throughput; github_pr lead_time."),
        ] = None,
        stage: Annotated[str | None, Field(description="Stage name, needed with metric stage_time.")] = None,
        pattern: Annotated[str | None, Field(description="If the decision automates a repeated step: its "
                                             "`pattern` exactly as returned by find_repetition or "
                                             "rank_automation_candidates.")] = None,
        rationale: Annotated[str | None, Field(max_length=500, description="Why, in one or two sentences.")] = None,
        review_after_days: Annotated[int, Field(ge=7, le=90, description="Days of data to collect after "
                                                "the decision before checking it.")] = 30,
    ) -> AnalysisResult:
        """Record a team process decision so its effect can be measured later.

        Use after the user decides to change how work is done: automate a candidate from
        rank_automation_candidates, add a queue, change a policy. Ask the user for the date
        it took effect if it is not today. Secrets and contact details are removed from the
        text before saving. Returns the decision with its decision_id.
        """
        return run_decision(_decisions.record_decision, write=True, title=title, entity=entity,
                            decided_on=decided_on, teams=teams, metrics=metrics, stage=stage,
                            pattern=pattern, rationale=rationale, review_after_days=review_after_days)

    @server.tool(title="List decisions", annotations=READ_ONLY, structured_output=True)
    def list_decisions() -> AnalysisResult:
        """List recorded decisions, newest first, with whether each is due for review."""
        return run_decision(_decisions.list_decisions)

    @server.tool(title="Check a decision", annotations=READ_ONLY, structured_output=True)
    def check_decision(
        decision_id: Annotated[str, Field(description="From record_decision or list_decisions.")],
        days: Annotated[int | None, Field(ge=7, le=90, description="Days before and after the decision "
                                          "to compare. Default: the decision's review period.")] = None,
    ) -> AnalysisResult:
        """Measure whether the numbers moved after a decision.

        Compares equal windows before and after the decision date for each chosen metric
        (same definitions and significance tests as compare_periods) and, if the decision
        targeted a repeated step, how often people still do it by hand versus automation.
        verdict is improved | worsened | mixed | no measurable change | inconclusive | too early.
        Always say that before/after does not prove the decision caused the change.
        """
        return run_decision(_decisions.check_decision, decision_id=decision_id, days=days,
                            min_group_size=settings.min_group_size)

    @server.tool(title="Delete a decision", annotations=DELETES, structured_output=True)
    def delete_decision(
        decision_id: Annotated[str, Field(description="Decision to delete.")],
    ) -> AnalysisResult:
        """Delete a recorded decision (e.g. recorded by mistake). Confirm with the user first."""
        return run_decision(_decisions.delete_decision, write=True, decision_id=decision_id)

    @server.resource("worktrace://metrics", name="metrics", title="Metric and activity definitions",
                     mime_type="application/json")
    def metrics_resource() -> str:
        """Definitions of canonical activities and the metrics WorkTrace computes."""
        return json.dumps({
            "activities": ACTIVITIES,
            "cycle_time": _METRIC_DOCS,
            "conventions": {
                "basis": "'measured' = computed from recorded events. Estimates (future tools) are "
                         "labelled 'estimate' and always include their assumptions.",
                "durations": "Hours of elapsed calendar time between events. Not effort.",
                "privacy": f"Groups involving fewer than {settings.min_group_size} people are suppressed. "
                           "Actors are pseudonymised; there is no per-person reporting.",
            },
        }, indent=2)

    @server.resource("worktrace://sources", name="sources", title="Connected sources and coverage",
                     mime_type="application/json")
    def sources_resource() -> str:
        """Connected data sources, their sync state, volume and cross-source link coverage."""
        with db() as con:
            params = [settings.tenant_id]
            sources = rows_as_dicts(con.execute(
                """
                SELECT s.source, s.mode, s.last_synced_at,
                       (SELECT COUNT(*) FROM events e WHERE e.tenant_id = s.tenant_id AND e.source = s.source) AS events,
                       (SELECT MIN(ts) FROM events e WHERE e.tenant_id = s.tenant_id AND e.source = s.source) AS first_event,
                       (SELECT MAX(ts) FROM events e WHERE e.tenant_id = s.tenant_id AND e.source = s.source) AS last_event
                FROM sync_state s WHERE s.tenant_id = ? ORDER BY s.source
                """, params))
            prs, linked = con.execute(
                """
                SELECT COUNT(*), COUNT(*) FILTER (WHERE EXISTS (
                    SELECT 1 FROM object_links l WHERE l.tenant_id = o.tenant_id
                      AND l.from_object_id = o.object_id AND l.link_type = 'implements'))
                FROM objects o WHERE o.tenant_id = ? AND o.object_type = 'github_pr'
                """, params).fetchone()
            teams = [r[0] for r in con.execute(
                "SELECT DISTINCT team FROM objects WHERE tenant_id = ? AND team IS NOT NULL ORDER BY 1", params
            ).fetchall()]
        return json.dumps({
            "tenant": settings.tenant_id,
            "sources": sources,
            "teams": teams,
            "correlation": {
                "rules": [{"rule": r, "confidence": c} for r, c in RULES],
                "github_prs": prs,
                "github_prs_linked_to_jira": linked,
                "coverage": round(linked / prs, 3) if prs else None,
            },
        }, indent=2, default=str)

    @server.prompt(title="Review support operations")
    def support_operations_review(team: str = "", days: str = "30") -> str:
        """Analyse where support ticket time goes and which manual steps could be automated."""
        scope = f"the {team} group" if team else "all support groups"
        return (
            f"Analyse support operations for {scope} over the last {days} days using WorkTrace.\n"
            "1. Read worktrace://sources to check what is connected.\n"
            "2. Call get_cycle_time for support_ticket grouped by team: resolution time, time to first "
            "response, reassignment and bounce-back rates.\n"
            "3. Call find_bottlenecks for support_ticket. Separate time waiting on customers (waiting "
            "category) from the team-controlled bottleneck (largest_stage_team_controlled).\n"
            "4. Call rank_automation_candidates. Ask me for minutes_per_step before estimating savings; "
            "without it, report only measured volume.\n"
            "5. Call list_decisions and run check_decision on any that are due for review.\n"
            "Report numbers with sample sizes and meta.notes caveats. Never name or infer individuals."
        )

    @server.prompt(title="Review delivery flow")
    def delivery_flow_review(team: str = "", days: str = "30") -> str:
        """Analyse where software delivery time goes for a team (or all teams)."""
        scope = f"the {team} team" if team else "all teams (grouped by team)"
        return (
            f"Analyse software delivery flow for {scope} over the last {days} days using WorkTrace.\n"
            "1. Read worktrace://sources to check coverage and link rate.\n"
            "2. Call find_bottlenecks for jira_issue (and github_pr if GitHub is connected) to see "
            "which stages consume lead time, what is stuck, and how much rework there is.\n"
            "3. Call compare_periods on lead_time (last 30 days vs the 30 before) to see the trend.\n"
            "4. Call query_activity grouped by activity to see where volume is.\n"
            "Report the largest bottleneck with its numbers, the sample sizes, and any caveats from "
            "meta.notes. Do not estimate effort or savings; state only measured figures."
        )

    @server.prompt(title="Review decisions")
    def decision_review() -> str:
        """Check whether recorded process decisions had a measurable effect."""
        return (
            "Review our recorded process decisions using WorkTrace.\n"
            "1. Call list_decisions.\n"
            "2. For each decision that is checkable, call check_decision.\n"
            "3. For each, report the verdict, the before and after numbers with sample sizes, and the "
            "manual-step change if there is one.\n"
            "State that before/after comparisons do not prove cause, and point out decisions whose windows "
            "overlap. Never name or infer individuals."
        )

    return server
