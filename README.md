# WorkTrace MCP

**Ask your AI assistant where your team's work gets stuck and what to automate, and get numbers you can trust.**

WorkTrace is an [MCP](https://modelcontextprotocol.io) server. It reads the event history of your
work tools (Zendesk, Jira, GitHub, process event logs), turns it into one common timeline, and
gives AI assistants such as Claude tools for questions like:

- *Where do our support tickets lose time, and how much of that is waiting on customers?*
- *Which group bounces tickets back the most?*
- *What do people do by hand, again and again, that a rule could do instead?*
- *We automated that last month. Did it actually work?*

**The server computes every number; the AI only explains them.** Counts are measured from
recorded events. Savings appear only as labelled estimates built from assumptions you supply.
No tool reports on individual people.

New here? [docs/WORKTRACE-EXPLAINED.md](docs/WORKTRACE-EXPLAINED.md) explains the whole project from top to
bottom, with a complete worked example, the architecture and what it does not do.

![Example conversation: Claude answers using WorkTrace tools](docs/images/example-conversation.svg)

*Illustration built from the tool output on the bundled synthetic helpdesk data.*

---

## Contents

- [Why WorkTrace](#why-worktrace)
- [What it finds](#what-it-finds)
- [Decisions: did the change work?](#decisions-did-the-change-work)
- [How it works](#how-it-works)
- [Tools, resources and prompts](#tools-resources-and-prompts)
- [What an answer looks like](#what-an-answer-looks-like)
- [Validated on known and real data](#validated-on-known-and-real-data)
- [Quick start](#quick-start)
- [Connect it to Claude](#connect-it-to-claude)
- [Import your own data](#import-your-own-data)
- [Privacy and design rules](#privacy-and-design-rules)
- [Configuration](#configuration)
- [Project layout](#project-layout)
- [Status and roadmap](#status-and-roadmap)

---

## Why WorkTrace

Answering "what should our team automate?" usually means exporting reports from several tools,
stitching them in a spreadsheet, and guessing. WorkTrace turns it into a question you can ask
at any time.

![Today versus with WorkTrace](docs/images/without-vs-with.svg)

### Compared with what teams use today

These are general categories, not specific products. Capabilities vary between vendors.

| | Helpdesk built-in reports | BI dashboards / spreadsheets | Process-mining platforms | AI assistant with raw API access | **WorkTrace** |
|---|---|---|---|---|---|
| Combines several tools in one timeline | No, one tool | Manually | Yes | Ad hoc | **Yes** (linked by explicit rules) |
| Finds repeated manual steps | No | No | Often | Unreliable | **Yes**: count, consistency, gap |
| Suggests a concrete rule to add | No | No | Sometimes | Unverified | **Yes**, with how often it would be wrong |
| Separates customer waiting from team time | Partly | Manually | Configurable | No | **Yes, by default** |
| Same question gives the same numbers | Yes | Depends on the sheet | Yes | No | **Yes**: deterministic SQL and statistics |
| Says if a change is real or noise | No | Rarely | Sometimes | No | **Yes**: significance tests |
| Keeps measured and estimated apart | n/a | No | Partly | No | **Yes**: every answer labelled |
| Used from inside an AI assistant | No | No | Rarely | Yes | **Yes**: native MCP |
| Privacy by default | Shows agent names | Whatever is exported | Configurable | Sees everything | **Pseudonyms, no ticket text, small groups hidden** |
| Setup | Built in | Hours per report | Weeks to months | Minutes | **Minutes**: one command per source |

What WorkTrace does **not** do: it doesn't read ticket text, judge answer quality, measure
hands-on effort (only elapsed time), or rank people.

---

## What it finds

### Where the time goes, and whose time it is

Waiting on a customer is not the team being slow. WorkTrace puts each status into a category:
*new*, *team-controlled* (open, in progress) or *waiting* (pending, on-hold, waiting on a user
or vendor). It then reports the team-controlled bottleneck separately.

![Where support ticket time goes, by group](docs/images/where-time-goes.svg)

| Group | Tickets solved | Median resolution | Not yet picked up | Team handling or queued | Waiting on customer |
|---|---|---|---|---|---|
| tier1 | 419 | 10h | 10% | 13% | 72% |
| billing | 173 | 15h | 7% | 38% | 54% |
| tech | 172 | 65h | 3% | **59%** | 36% |

*Synthetic demo data, last 30 days to 1 Dec 2026. Shares are of resolution time.*

### Manual steps a rule could do

`find_repetition` looks for "after step A on a ticket, a person does step B within minutes".
It can also find steps that depend on a tag ("when a ticket tagged `billing` is opened...").
`rank_automation_candidates` turns these into rules and ranks them by measured volume.
For Zendesk, each candidate also carries a `deploy` block: the exact trigger body for
Zendesk's Triggers API, created inactive, with the group ids learned during import.

![Top automation candidates](docs/images/automation-candidates.svg)

These are not suggested, because a rule can't do them:

- replies and internal notes
- code reviews
- resolving or closing work
- a different person moving work into an active status, i.e. picking it up
- steps the customer does
- side effects of another rule

---

## Decisions: did the change work?

Finding what to automate is half the job; the other half is knowing whether it helped.
WorkTrace keeps a small log of team process decisions and measures each one later.

1. **Record it** when the team decides: `record_decision("Trigger adds tag escalated when a ticket
   moves to tech", decided_on="2026-10-17", pattern=<the pattern from rank_automation_candidates>)`.
2. **Check it** after a few weeks: `check_decision(decision_id)` compares an equal window before
   and after the date, with the same definitions and significance tests as `compare_periods`. If
   the decision targeted a repeated step, it also counts that step being done by people versus by
   automation.

On synthetic data where a trigger took over the tag and tech's queue got faster on 17 Oct:

| Check (30 days before vs after) | Before | After | Outcome |
|---|---|---|---|
| Escalated tag added by hand | 39.7 / week | 0 / week (100% by the trigger) | improved, p < 0.001 |
| Tech resolution time, median | 68h | 40h | improved, p < 0.001 |
| Tech rework rate | 10.6% | 15.5% | no significant change (p = 0.18) |
| **Verdict** | | | **improved** |

On the same data *without* the change, the same check says **no measurable change**.

Rules: the verdict is one of improved, worsened, mixed, no measurable change, inconclusive or
too early (under 7 days of data). Every result says that before/after shows *whether* numbers
moved, not *why*, and lists other decisions in the same weeks. Decision text is scrubbed of
secrets, links with tokens and email addresses before it is saved.

---

## How it works

![WorkTrace architecture](docs/images/architecture.svg)

1. **Importers** read each tool's history and map it to common events such as
   `ticket_status_changed`, `ticket_group_changed`, `ticket_tag_added`, `issue_status_changed`
   and `pr_merged`. People are replaced by HMAC pseudonyms *before* anything is stored.
2. **Event store** (DuckDB, one file): events, the work items they touch, links between tools
   (a PR implements a Jira issue), and each tool's status categories. Every row is keyed by tenant.
3. **Analytics** are plain SQL and Python with no AI involved. Lead time, stages, rework,
   repetition and significance tests are all reproducible.
4. **MCP server** exposes the analytics as read-only tools (only the decision log is writable). Each answer carries `meta`: what
   was measured, over which window, from how many items, by which method, and with which caveats.
5. **The AI assistant** decides which tools to call and explains the result. Its instructions
   tell it never to invent figures, never to present estimates as measured, and never to infer
   individuals.

---

## Tools, resources and prompts

The analysis tools are read-only; only `record_decision` and `delete_decision` write, and only to
the decision log. Time windows default to the last 30 days; pass `days`, or `start`/`end`.

| Tool | Answers | Key inputs | Returns |
|---|---|---|---|
| `query_activity` | How much work happened, and where? | `group_by` (team, activity, source, object_type, day, week), filters | event and work-item counts. There is no per-person grouping. |
| `get_cycle_time` | How long does work take? | `entity` (`support_ticket`, `jira_issue`, `github_pr`), `group_by_team`, `percentiles` | lead/resolution time; first response (tickets); time to first review (PRs); time per status; reopen, reassignment and bounce-back rates |
| `find_bottlenecks` | Where does work lose time? | `entity`, `teams` | stages ranked by share of time with their category, the team-controlled bottleneck, stuck items (older than the 90th percentile for their stage), rework |
| `compare_periods` | Did it get better or worse? | `entity`, `metric` (lead_time, stage_time, throughput, arrivals, rework_rate, review times), two periods | both values, change, direction, p-value, `significant`, warning if volume shifted |
| `find_repetition` | What do people repeat by hand? | `max_gap_minutes`, `min_occurrences`, `min_consistency`, `include_bots` | patterns with count, per week, consistency, coverage, gap, same-person share, teams, optional tag condition |
| `rank_automation_candidates` | What should we automate first? | `minutes_per_step` and `cost_per_hour` (your assumptions, optional) | ranked rules in plain English, where to build them, measured volume, wrong-fire rate, `estimate` block only if you gave assumptions |
| `record_decision` | Remember what we changed | `title`, `entity`, `decided_on`, optional `teams`, `metrics`, `pattern`, `rationale` | the stored decision and its id (text scrubbed of secrets and contact details) |
| `list_decisions` | What have we decided? | none | decisions, newest first, with `review_due` |
| `check_decision` | Did it work? | `decision_id`, optional `days` | verdict, before/after per metric with p-values, manual vs automated step counts, overlapping decisions |
| `delete_decision` | Remove a mistaken entry | `decision_id` | confirmation |

| Resource | Contents |
|---|---|
| `worktrace://metrics` | definitions of every metric and activity, response conventions |
| `worktrace://sources` | connected sources, sync times, event counts, teams, cross-tool link coverage |

| Prompt | Does |
|---|---|
| `support_operations_review` | full support review: resolution and first response, team bottleneck vs customer waiting, automation (asks you for minutes per step before estimating) |
| `delivery_flow_review` | the same for software delivery (Jira + GitHub) |
| `decision_review` | checks every recorded decision that has enough data and reports the verdicts |

---

## What an answer looks like

Real output from `rank_automation_candidates(minutes_per_step=1)` on the demo data, trimmed:

```json
{
  "data": [{
    "rank": 1,
    "suggested_rule": "When a ticket is moved to group tech, add tag 'escalated' to the ticket.",
    "where": "native automation in the tool",
    "measured": {
      "manual_steps_per_week": 40.8,
      "consistency": 0.884,
      "follow_up_coverage": 1.0,
      "wrong_fire_rate": 0.116,
      "gap_minutes_p50": 1.5,
      "people": 8
    },
    "estimate": {
      "basis": "estimate",
      "hours_saved_per_year": 35.0,
      "formula": "manual_steps_per_week x minutes_per_step / 60 (x 52 per year)",
      "assumptions": { "minutes_per_step": 1 }
    },
    "deploy": {
      "platform": "zendesk",
      "available": true,
      "body": { "trigger": {
        "title": "WorkTrace: when moved to tech, add tag escalated",
        "active": false,
        "conditions": { "all": [{ "field": "group_id", "operator": "value", "value": "<GROUP_ID:tech>" }], "any": [] },
        "actions": [{ "field": "current_tags", "value": "escalated" }]
      }},
      "api": { "method": "POST", "path": "/api/v2/triggers" },
      "unresolved": ["group id for 'tech'"]
    }
  }],
  "meta": {
    "basis": "measured",
    "window": { "start": "2026-11-01T07:32:38", "end": "2026-12-01T07:32:38", "end_exclusive": true },
    "sample_size": 903,
    "suppressed_groups": 0,
    "notes": [
      "Ranked by measured predictable_steps_per_week = manual_steps_per_week x consistency.",
      "wrong_fire_rate = share of triggers where people did NOT do the step; ..."
    ]
  }
}
```

- **consistency:** how often people do B after A (88%).
- **follow_up_coverage:** how often B happens right after A (100%, so the escalated tag is never added any other way).
- **wrong_fire_rate:** how often a rule that always fires would do something people didn't (12%).
- **deploy:** the trigger ready for Zendesk, created inactive so an admin reviews it first. On
  imported data the group ids are filled in; the demo data has none, so they are placeholders.

---

## Validated on known and real data

### Synthetic data with planted problems

`worktrace seed` generates deterministic data with problems planted on purpose. The tests check
that the tools find every planted problem and invent nothing.

| Planted | Found by | Result |
|---|---|---|
| **Helpdesk:** tech queue is slow | `find_bottlenecks` (team tech) | team-controlled bottleneck = `open`, 59–65% of tech time |
| **Helpdesk:** customers are slow to reply | `find_bottlenecks` | reported as *waiting* (about half of all time), not as the team's bottleneck |
| **Helpdesk:** manual `escalated` tag after escalation | `find_repetition` | 85–88% consistent, 1.5 min gap, rank #1 |
| **Helpdesk:** manual routing of `billing`-tagged tickets | `find_repetition` (tag condition) | found as a tag-conditioned rule; it precedes every move to billing |
| **Helpdesk:** ~15% of escalations bounced back | `get_cycle_time`, `find_bottlenecks` | bounce-back rate and `group tech -> group tier1` rework |
| **Helpdesk:** auto-close trigger | all tools | treated as a bot, never as manual work |
| **Engineering:** payments' QA is the bottleneck | `find_bottlenecks` | QA ≈ 48% of lead time |
| **Engineering:** mobile PRs wait for review | `get_cycle_time` (github_pr) | 77% of PR time waiting for first review |
| **Engineering:** manual `needs-qa` label | `find_repetition` | 100% consistent, rank #1 |
| **Both:** no change between periods | `compare_periods` | not significant (no false alarm) |

### Real data

| Dataset | What WorkTrace reported |
|---|---|
| **Volvo IT incident log** (BPI Challenge 2013, 7,554 incidents, 1,440 staff, Apr–May 2012) | median resolution 15h, p90 438h; 34% of time waiting on users or vendors; 51% of incidents reassigned and 17% bounced back to an earlier group; 21% needed rework (reopen or bounce), and that rework is 43% of all resolution time. Only weak automation candidates, because the log records status and group changes but no tags or comments. |
| **Apache Kafka Jira** (public, about 1,200 issues) | 86% of lead time in not-started statuses (backlog); after start, `Patch Available` is the largest stage; throughput +40% over the previous 30 days (significant, p = 0.008); median lead time −11% (not significant). No automation candidates: open-source Jira has few repeated manual routines. |

Real data forced several fixes that synthetic data could not reveal:

- **Rework for tickets.** Support tickets cycle through statuses on every hand-over, so a
  straight-line rework rule overcounted it (84%). Ticket rework now means reopens and bounce-backs.
- **Finished statuses.** Volvo's "solved during the call" status is now treated as done.
- **Picking up work.** "Moved to a group → someone else starts working" is recognised as a
  person picking up the ticket, not something to automate.

---

## Quick start

Requires Python 3.12+ and [uv](https://docs.astral.sh/uv/).

```bash
uv sync

# demo data with known problems
uv run worktrace --db data/support.duckdb --tenant demo-support seed --domain support --reset   # helpdesk
uv run worktrace seed --reset                                                                   # engineering

# run the MCP server (stdio)
uv run worktrace --db data/support.duckdb --tenant demo-support serve

# weekly digest as Markdown (or --format json, --out digest.md)
uv run worktrace --db data/support.duckdb --tenant demo-support digest --days 7

# tests (73)
uv run pytest
```

`serve` waits silently for an MCP client to connect. To try it in a browser, use
`uv run mcp dev`, or connect Claude as below.

### Weekly digest

`worktrace digest` summarises one period without an AI assistant: the largest team-controlled
stage, lead time per team, significant changes against the previous period, repeated manual
steps (marked when new), and decisions that are due, each with its `check_decision` verdict.
Every number comes from the same functions the tools use. Run it on a schedule and send the
file to the team; trimmed output on the demo data:

```markdown
## Support tickets
Completed: 178.
Largest team-controlled stage: **open** (43% of lead time). Items stuck past their usual time: 5.

| Team | Completed | Lead time median | p90 |
|---|---|---|---|
| tech | 36 | 65.83h | 122.69h |
| billing | 36 | 20.82h | 67.64h |
| tier1 | 106 | 10.79h | 43.51h |

## Repeated manual steps
| Pattern | Per week | Consistency | People | |
|---|---|---|---|---|
| ticket_group_changed[to=tech] -> ticket_tag_added[tag=escalated] | 41.0 | 93% | 8 |  |
```

---

## Connect it to Claude

### Claude Code

```bash
claude mcp add -s user worktrace-support -- uv run --directory "/abs/path/to/repo" worktrace --db "/abs/path/to/repo/data/support.duckdb" --tenant demo-support serve
```

> **Windows PowerShell:** PowerShell removes a bare `--` before passing the command on. Quote
> it as `'--'`, or run the command from Git Bash.

Start a new Claude Code session, type `/mcp`, and check that `worktrace-support` is connected.

### Claude Desktop (`claude_desktop_config.json`)

```json
{
  "mcpServers": {
    "worktrace-support": {
      "command": "uv",
      "args": ["run", "--directory", "/abs/path/to/repo", "worktrace",
               "--db", "/abs/path/to/repo/data/support.duckdb", "--tenant", "demo-support", "serve"]
    }
  }
}
```

### Things to ask

- "Where are support tickets slow, and how much of that is waiting on customers?"
- "Which group has the slowest first response, and why might that be?"
- "Compare resolution time for the last 30 days with the 30 days before. Is the change real?"
- "What manual steps should we automate first? Assume 1 minute per step."
- "We switched on that escalated-tag trigger on 17 October. Record it, and check it next month."
- Or pick the **Review support operations** prompt.

---

## Import your own data

Credentials are read from environment variables that you set yourself (for example with `setx`
on Windows). Never paste them into a chat.

### Zendesk

Needs a Zendesk **admin**, because the incremental ticket export is admin-only.

```bash
# set ZENDESK_EMAIL + ZENDESK_API_TOKEN (or ZENDESK_OAUTH_TOKEN) first
uv run worktrace --db data/zendesk.duckdb --tenant acme import zendesk --subdomain acme --days 90
uv run worktrace --db data/zendesk.duckdb --tenant acme import zendesk --subdomain acme --incremental
```

- **Stored:** status, group, tag, priority and assignment changes, and whether each comment was
  a public reply or an internal note.
- **Never stored:** subjects, comment bodies, attachments, agent names, customer identities (all
  customers are one anonymous external party).
- **Treated as bots:** changes made by Zendesk triggers and automations, because they're already automated.

### Jira (Server / Data Center)

```bash
uv run worktrace --db data/kafka.duckdb --tenant kafka import jira --base-url https://issues.apache.org/jira --project KAFKA --days 90
```

Public sites need no credentials. For private ones set `JIRA_PAT`, or `JIRA_EMAIL` +
`JIRA_API_TOKEN`. "Done" comes from Jira's own status categories, and the team is the
issue's first component.

### BPI Challenge 2013 (real IT-support event log, for validation)

Download `BPI_Challenge_2013_incidents.xes.gz` from
[4TU.ResearchData](https://doi.org/10.4121/uuid:500573e6-accc-4b0c-9576-aa5468b10cee)
(4TU General Terms of Use) into `data/raw/bpi2013/`. It is not included in this repo. Staff
first names in it are pseudonymised on import.

```python
from pathlib import Path
from worktrace.config import load_settings
from worktrace.db import connect
from worktrace.ingest.bpi2013 import import_bpi2013

import_bpi2013(connect("data/bpi2013.duckdb"), "volvo",
               Path("data/raw/bpi2013/BPI_Challenge_2013_incidents.xes.gz"), load_settings().pseudonym_key)
```

Then serve with `--db data/bpi2013.duckdb --tenant volvo` and ask about April–May 2012.

---

## Privacy and design rules

These are enforced in code and covered by tests.

- **Processes, not people.**
  - People are stored only as HMAC pseudonyms.
  - No tool groups by person, and asking for it is refused.
  - Any group or result backed by fewer than 3 people is hidden (`WORKTRACE_MIN_GROUP_SIZE`).
  - Customers are one shared anonymous party and never count as staff.
  - Bots are flagged and excluded by default.
- **No content.** Ticket subjects, bodies, attachments and names are never stored.
- **Measured vs estimated.**
  - Every answer is `{data, meta}` with `meta.basis`.
  - Savings appear only in `estimate` blocks, computed from your assumptions and shown with them.
  - The AI is told to ask for assumptions, never invent them.
- **Elapsed time is not effort.** Durations are calendar time between events. WorkTrace never
  turns them into hours worked.
- **Customer time is not team time.** *Waiting* statuses are reported separately.
- **Not everything repeated is automatable.** Judgment steps and work pickups are excluded,
  with the reason shown.
- **Links between tools are explicit.** A PR is linked to an issue only by a named rule, and link
  coverage is reported. Unlinked work is never guessed.
- **Changes come with a significance test.** A trend is not called an improvement unless
  the test says so.
- **Decisions are measured, not assumed.** A decision check reports whether the numbers moved,
  says plainly that this does not prove cause, and never attributes the change to a person.

---

## Configuration

| Env var | Default | Meaning |
|---|---|---|
| `WORKTRACE_DB` | `data/worktrace.duckdb` | DuckDB file (or `--db`) |
| `WORKTRACE_TENANT` | `demo` | tenant the server answers for (or `--tenant`) |
| `WORKTRACE_MIN_GROUP_SIZE` | `3` | results backed by fewer people are hidden |
| `WORKTRACE_PSEUDONYM_KEY` | dev key | HMAC key for pseudonyms. **Set a secret in any real deployment.** |
| `ZENDESK_EMAIL`, `ZENDESK_API_TOKEN`, `ZENDESK_OAUTH_TOKEN` | none | Zendesk credentials |
| `JIRA_PAT`, `JIRA_EMAIL`, `JIRA_API_TOKEN` | none | Jira credentials (private sites) |

---

## Project layout

```
src/worktrace/
  __init__.py                 CLI: seed, import (jira | zendesk), serve
  server.py                   MCP surface: 10 tools, 2 resources, 3 prompts
  schema.py                   event store schema, activity vocabulary, status categories
  privacy.py                  pseudonymisation, small-group suppression, text scrubbing
  db.py                       connections and automatic schema upgrades
  analytics/
    activity.py               query_activity
    cycle_time.py             get_cycle_time and shared lead-time / stage definitions
    flow.py                   find_bottlenecks, compare_periods, rework
    repetition.py             find_repetition (incl. tag-conditioned patterns)
    automation.py             rank_automation_candidates (rules, exclusions, estimates)
    rules.py                  Zendesk trigger bodies for candidates (deploy block)
    decisions.py              record / list / check / delete decisions
    digest.py                 worktrace digest (period summary as Markdown or JSON)
    stats.py                  percentiles, Mann-Whitney U, Poisson and proportion tests
  ingest/
    store.py                  buffered, idempotent writer used by every importer
    zendesk.py, jira.py, bpi2013.py   importers
    correlate.py              Jira <-> GitHub link rules
    synthetic.py, synthetic_support.py   demo data with planted problems
tests/                        exact-value tests on hand-built histories, fake APIs, end-to-end MCP tests
docs/images/                  README figures
```

---

## Status and roadmap

| Area | State |
|---|---|
| 10 tools, 2 resources, 3 prompts | done |
| Decision tracking (record, then check before vs after) | done |
| Ready-to-install Zendesk trigger per candidate | done (returned as JSON; creating it in Zendesk is a manual step) |
| Weekly digest (`worktrace digest`, Markdown or JSON) | done; sending it by email or Slack is planned |
| Support tickets, Jira issues, GitHub PRs as work types | done |
| Zendesk importer | done. Tested against a fake API built from Zendesk's docs; **not yet run on a live account** |
| Jira importer | done, run on Apache's public Jira |
| BPI Challenge 2013 importer | done, run on the real log |
| Synthetic helpdesk and engineering data with planted problems | done |
| GitHub importer | planned (needs a read-only token) |
| Scheduled sync (incremental, unattended) | planned |
| Hosted server: Streamable HTTP, OAuth, multi-tenant | planned |
| More helpdesks (Freshdesk, ServiceNow, Jira Service Management) | planned |

**Known limits:**

- Durations are elapsed time, not effort.
- Repetition detection sees only what the tool records (status, group, tag, priority,
  assignment, reply or note), not what agents type.
- A tool's own automations can only be recognised if the tool marks them (Zendesk does).
