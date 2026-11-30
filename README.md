# WorkTrace MCP

An MCP server that turns events from work tools (Zendesk, Jira, GitHub, ...) into deterministic,
cross-tool work intelligence: how long work takes, where it waits, which manual steps repeat,
and which are worth automating.

First focus: **support operations** (helpdesk tickets), where repeated manual steps are common.

The server computes every number. An MCP client (Claude, ChatGPT, ...) only explains them.

## Status

| Area | State |
|---|---|
| Canonical event schema (object-centric, tenant-keyed, pseudonymous) | done |
| Synthetic Jira + GitHub generator with injected ground truth | done |
| Jira <-> GitHub correlation rules (`key_in_title`, `key_in_branch`) | done |
| MCP tools: `query_activity`, `get_cycle_time` | done |
| MCP tools: `find_bottlenecks` (stage share, stuck work, rework), `compare_periods` (with significance tests) | done |
| MCP resources: `worktrace://metrics`, `worktrace://sources` | done |
| MCP prompt: `delivery_flow_review` | done |
| Jira importer (REST v2, full changelog, status categories, incremental) | done |
| Support tickets as a work type: resolution time, first response, waiting-on-customer vs team time, reassignments and bounce-backs | done |
| Zendesk importer (incremental ticket export + audits; customers anonymous, triggers = bots) | done (tested against a fake API; not yet run on a live account) |
| BPI Challenge 2013 importer (real Volvo IT incident log) for validation | done |
| Synthetic helpdesk generator with injected ground truth (`seed --domain support`) | done |
| MCP prompt: `support_operations_review` | done |
| GitHub importer | later (needs a read-only token) |
| MCP tool: `find_repetition` (manual follow-up steps, incl. cross-tool PR -> ticket) | done |
| MCP tool: `rank_automation_candidates` (suggested rules; savings only as labelled estimates from user assumptions) | done |
| Streamable HTTP + OAuth + multi-tenant hosting | later |

## Quick start

```bash
uv sync
uv run worktrace seed --reset            # 90 days of synthetic engineering data -> data/worktrace.duckdb
uv run worktrace --db data/support.duckdb --tenant demo-support seed --domain support --reset
uv run worktrace serve                   # MCP over stdio
uv run pytest                            # tests
```

### Import Zendesk

Needs a Zendesk admin (the incremental export is admin-only). Set the credentials yourself;
never paste them into a chat:

```bash
# ZENDESK_EMAIL + ZENDESK_API_TOKEN (or ZENDESK_OAUTH_TOKEN)
uv run worktrace --db data/zendesk.duckdb --tenant acme import zendesk --subdomain acme --days 90
```

Stored per ticket: status, group, tag, priority and assignment changes; whether a comment was a
public reply or an internal note. Never stored: subjects, comment bodies, attachments, customer
identities (all customers are one anonymous external party), agent names.

### Validate on real support data (BPI Challenge 2013)

The public Volvo IT incident log ([4TU, doi:10.4121/uuid:500573e6-accc-4b0c-9576-aa5468b10cee](https://doi.org/10.4121/uuid:500573e6-accc-4b0c-9576-aa5468b10cee),
4TU General Terms of Use) is read from a local file you download yourself; it is not part of
this repo. Staff first names in it are pseudonymised on import.

```python
from pathlib import Path
from worktrace.config import load_settings
from worktrace.db import connect
from worktrace.ingest.bpi2013 import import_bpi2013
import_bpi2013(connect("data/bpi2013.duckdb"), "volvo",
               Path("data/raw/bpi2013/BPI_Challenge_2013_incidents.xes.gz"), load_settings().pseudonym_key)
```

### Import real Jira data

Works against any Jira Server / Data Center. Apache's public Jira needs no credentials:

```bash
uv run worktrace --db data/kafka.duckdb --tenant kafka import jira --base-url https://issues.apache.org/jira --project KAFKA --days 90
# later: add --incremental to fetch only what changed since the last sync
uv run worktrace --db data/kafka.duckdb --tenant kafka serve
```

For private sites, set `JIRA_PAT` (bearer token) or `JIRA_EMAIL` + `JIRA_API_TOKEN`.
"Done" is taken from each status's Jira category. The team is the issue's first component.

To inspect it interactively, run `uv run mcp dev` against the server, or connect a client.

### Claude Code

```bash
claude mcp add worktrace -- uv --directory "/abs/path/to/repo" run worktrace serve
```

### Claude Desktop (`claude_desktop_config.json`)

```json
{
  "mcpServers": {
    "worktrace": {
      "command": "uv",
      "args": ["--directory", "/abs/path/to/repo", "run", "worktrace", "serve"]
    }
  }
}
```

Then ask something like: *"Where does delivery time go for each team over the last 30 days?"*

## Configuration

| Env var | Default | Meaning |
|---|---|---|
| `WORKTRACE_DB` | `data/worktrace.duckdb` | DuckDB file |
| `WORKTRACE_TENANT` | `demo` | Tenant the server answers for |
| `WORKTRACE_MIN_GROUP_SIZE` | `3` | Groups backed by fewer distinct people are suppressed |
| `WORKTRACE_PSEUDONYM_KEY` | dev key | HMAC key for actor pseudonyms. **Set a secret in any real deployment.** |

## Design rules (enforced in code)

- **Measured vs estimated.** Every tool returns `{data, meta}`. Counts are measured. Savings
  appear only in `estimate` blocks, computed from assumptions the user supplies and shown with them.
- **Customer time is not team time.** Statuses in the `waiting` category (pending, on-hold,
  "Wait - User") are reported separately; `largest_stage_team_controlled` excludes them.
- **Not everything repeated is automatable.** Replies, notes, reviews, resolving, and a different
  person moving work into an active status (picking it up) are never automation candidates.
- **Elapsed time is not effort.** Durations are calendar time between events. The tools never
  infer hands-on work time.
- **Processes, not people.** Actors are stored as HMAC pseudonyms. No tool can group by person,
  and aggregates involving fewer than `min_group_size` people are suppressed. Bot actors are
  flagged and excluded by default. Customers are one shared external pseudonym and never count
  as staff.
- **Correlation is explicit.** A PR is linked to a Jira issue only by a named rule, and coverage
  is reported in `worktrace://sources`. Unlinked work is never guessed.

## Layout

```
src/worktrace/
  schema.py            canonical event store (DDL + activity vocabulary)
  privacy.py           pseudonymisation, small-group suppression
  ingest/store.py      buffered, idempotent writer used by all connectors
  ingest/correlate.py  cross-source linking rules
  ingest/synthetic.py  deterministic synthetic engineering data with known bottlenecks
  ingest/synthetic_support.py  deterministic synthetic helpdesk data with known problems
  ingest/jira.py, zendesk.py, bpi2013.py  connectors
  analytics/           deterministic analytics (no MCP dependency)
  server.py            MCP surface: tools, resources, prompts
tests/                 exact-value tests on hand-built histories + end-to-end MCP tests
```

## Synthetic ground truth

`worktrace seed` plants known problems so the analytics can be checked:
payments' bottleneck is QA, mobile's is slow first PR review, about 30% of PRs carry no
issue key, every QA hand-off includes a manual `needs-qa` label step (a target for future
repetition detection), and a CI bot reacts to every push.

`worktrace seed --domain support` plants: a slow tech (tier 2) queue as the team-controlled
bottleneck, long waits on customers that must not be blamed on the team, manual routing of
`billing`-tagged tickets to the billing group, a manual `escalated` tag after every escalation,
~15% of escalations bounced back to tier 1, and an auto-close trigger (a bot).
