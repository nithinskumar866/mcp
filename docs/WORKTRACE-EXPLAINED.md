# WorkTrace, explained from top to bottom

This document explains everything about WorkTrace in one place: the problem, what it does, a complete worked example with real output, how it is built, how it protects data, how a pilot runs, what it has been tested on, and what it does not do.

No prior knowledge is assumed. Technical terms are explained the first time they appear, and the [glossary](#13-glossary) at the end lists them all.

---

## Contents

1. [WorkTrace in one minute](#1-worktrace-in-one-minute)
2. [The problem](#2-the-problem)
3. [What WorkTrace does](#3-what-worktrace-does)
4. [A complete example, step by step](#4-a-complete-example-step-by-step)
5. [Architecture: how it is built](#5-architecture-how-it-is-built)
6. [The tools, resources and prompts](#6-the-tools-resources-and-prompts)
7. [Privacy and safety rules](#7-privacy-and-safety-rules)
8. [How a pilot with a real team runs](#8-how-a-pilot-with-a-real-team-runs)
9. [What it has been tested on](#9-what-it-has-been-tested-on)
10. [What WorkTrace does not do](#10-what-worktrace-does-not-do)
11. [Status and roadmap](#11-status-and-roadmap)
12. [Running it yourself](#12-running-it-yourself)
13. [Glossary](#13-glossary)

---

## 1. WorkTrace in one minute

**WorkTrace reads the change history of a team's tickets and turns it into measured answers about how the work flows.**

| | |
|---|---|
| **For** | Support leads and support operations managers on Zendesk, with roughly 10 to 100 agents. Engineering managers on Jira and GitHub later. |
| **Reads** | Only what changed on each ticket and when: status, group, tags, priority, assignment, and whether a person or an automatic rule made the change. Never what anyone wrote. |
| **Answers** | Where does ticket time go? Which steps do agents repeat by hand? Which automatic rule would do them? Did the change we made actually help? |
| **Used through** | An AI assistant such as Claude (WorkTrace is an MCP server), or a one-page summary report with no AI involved. |
| **Built with** | Python, DuckDB (an embedded database), the official MCP Python SDK. |
| **Status** | Working and tested (73 automated tests, two public real-world datasets). Not yet used by a live support team. Early access with free pilots. |
| **Code** | <https://github.com/nithinskumar866/mcp> (public) |

The one rule behind everything: **WorkTrace calculates every number. The AI only explains.** An AI is never asked to do the maths, so it cannot make numbers up.

---

## 2. The problem

Imagine a support team of 18 agents in three groups: **tier1** answers first, **billing** handles payment questions, and **tech** handles hard technical issues.

Every day, small manual steps repeat:

- An agent moves a ticket to the tech group, and then, about a minute later, adds the tag "escalated" by hand.
- A ticket tagged "billing" is opened, and an agent reassigns it to the billing group by hand.

Each step takes seconds. Across a team, it is dozens of times a week, every week. Zendesk has a feature called **triggers** (automatic rules such as "when a ticket moves to tech, add the tag escalated") that could do these steps, but nobody knows which steps are worth automating.

At the same time, the team lead is asked questions they cannot answer with confidence:

| Question | Why it is hard today |
|---|---|
| "Why are tickets slow?" | Helpdesk reports mix time **waiting on the customer** into "the team is slow". |
| "What should we automate?" | No report shows which clicks people repeat. Someone would have to read tickets and guess. |
| "Did last month's change help?" | Nobody compares before and after properly. The usual method is eyeballing a chart. |
| "Can we combine Zendesk with our other tools?" | Each tool has its own report, so analysts export spreadsheets and stitch them together by hand. |

General AI assistants do not solve this on their own. Given raw ticket data, they read a sample and estimate, which means the numbers can be wrong and cannot be checked.

---

## 3. What WorkTrace does

WorkTrace answers four questions, each with measured numbers.

### 3.1 Where does ticket time go?

It splits each ticket's life into **stages** (statuses such as new, open, pending, on-hold, solved) and measures how long tickets spend in each. Each stage has a **category**:

| Category | Meaning | Example statuses |
|---|---|---|
| new | waiting to be picked up | new |
| indeterminate | with the team | open |
| waiting | waiting on the customer or a third party | pending, on-hold |
| done | finished | solved, closed |

Because waiting time is kept separate, WorkTrace can name the team's **own** bottleneck, not just the slowest-looking status. It also reports time to first reply, reopen rates, reassignments and tickets that bounce back to a group that already had them.

### 3.2 Which steps do agents repeat by hand?

It looks for patterns of the form **"after step A on a ticket, a person does step B within a few minutes"**. For each pattern it measures:

- how often it happens per week
- **consistency**: how often B follows A (for example, 93% of moves to tech are followed by the tag)
- **coverage**: how often B happens only after A (100% means the tag is never added any other way)
- how many different people do it, and how long after A

Steps that need human judgment (replies, notes, resolving tickets), steps the customer does, a person picking up work, and side effects of other rules are excluded, with the reason shown.

### 3.3 Which rule would do it, and is it safe?

Each repeated step becomes an **automation candidate**: a rule in plain English, ranked by measured volume, with a **wrong-fire rate** (how often a rule that always fires would act where people chose not to). For Zendesk, each candidate also comes with a **complete trigger**, ready to install through Zendesk's Triggers API, created **switched off** so an admin reviews it first.

If the user gives an assumption such as "each step takes 1 minute", WorkTrace adds a time-saving **estimate**, clearly labelled as an estimate built from that assumption. Without an assumption, it gives no savings figure at all.

### 3.4 Did the change work?

When the team changes something, for example switching on a trigger, it records a **decision** with the date. Later, WorkTrace compares the period after with an equal period before:

- the chosen metrics (resolution time, reopen rate and so on), each with a statistical test that tells a real change from chance
- for automated steps, how many are still done by hand versus done by the rule
- a plain verdict: improved, worsened, mixed, no measurable change, inconclusive, or too early

It always states that before/after shows whether the numbers moved, not what caused it, and lists any other decisions made in the same weeks.

### 3.5 A weekly summary

The `worktrace digest` command writes a one-page report for a period: the team's bottleneck, time per group, numbers that changed significantly, repeated steps (new ones flagged), and decisions due for a check. It needs no AI assistant.

---

## 4. A complete example, step by step

Everything in this section is **real output from WorkTrace**, produced on 24 December 2026 by running it on a test helpdesk.

The test helpdesk is **synthetic**: made-up data with problems planted on purpose, so that it is possible to check whether WorkTrace finds them. It is the same kind of history a real Zendesk account produces.

| Planted in the data | So WorkTrace should find |
|---|---|
| Agents add "escalated" by hand after moving a ticket to tech | that repeated step, and the trigger for it |
| Billing tickets are routed to billing by hand | that repeated step, and a slower first reply in billing |
| The tech queue is slow | tech as the team's own bottleneck |
| On 17 October, a trigger takes over the escalated tag and the tech queue gets faster | the decision check should report the improvement |

### Step 1: Import the history

The test helpdesk, called `acme` here, covers 90 days (18 August to 16 November 2026):

| | |
|---|---|
| Tickets | 2,281 |
| Recorded changes (events) | 23,344 |
| People and rules (actors) | 20 |

Each change becomes one row in the `events` table. Here is the start of ticket #1's history, exactly as stored:

| Time | Activity | Details | Actor |
|---|---|---|---|
| 18 Aug 00:15 | ticket_created | status new, channel email | a_10edfdbd8ebb |
| 18 Aug 00:15 | ticket_tag_added | tag technical | a_10edfdbd8ebb |
| 18 Aug 03:38 | ticket_status_changed | new to open | a_7ccb4a2536db |
| 18 Aug 04:18 | ticket_replied | (no text stored) | a_7ccb4a2536db |
| 18 Aug 05:14 | ticket_group_changed | tier1 to tech | a_7ccb4a2536db |
| 18 Aug 05:16 | ticket_tag_added | tag escalated | a_7ccb4a2536db |
| 19 Aug 14:11 | ticket_status_changed | open to hold | a_bda62785de3f |
| 22 Aug 10:54 | ticket_status_changed | hold to open | a_bda62785de3f |

Three things to notice:

- **The actor is a code, not a name.** `a_7ccb4a2536db` is a pseudonym made with a keyed hash (HMAC). The same agent always gets the same code, but the code cannot be turned back into a name without the secret key.
- **The reply has no text.** WorkTrace records that a reply happened, never what it said.
- **The repeated step is visible.** At 05:14 the ticket moved to tech, and 1 minute 43 seconds later the same agent added "escalated" by hand.

### Step 2: Where does the time go?

`find_bottlenecks` and `get_cycle_time` on the 30 days before the change (16 September to 17 October):

| Stage | Category | Share of resolution time | Typical (median) time in stage |
|---|---|---|---|
| open | with the team | 42% | 5.2 h |
| pending | waiting on customer | 40% | 18.3 h |
| on-hold | waiting on third party | 9% | 23.7 h |
| new | waiting to be picked up | 5% | 1.5 h |

**49% of all resolution time is waiting on the customer or a third party.** A normal report would count that against the team. WorkTrace names **open** as the team-controlled bottleneck.

Per group:

| Group | Tickets solved | Typical resolution time | Typical time to first reply |
|---|---|---|---|
| tech | 173 | 68.5 h | 1.7 h |
| billing | 201 | 15.3 h | 3.8 h |
| tier1 | 395 | 12.5 h | 1.8 h |

Two findings stand out: tech takes far longer to resolve, and billing takes about twice as long to send a first reply.

### Step 3: What do agents repeat, and which rule would do it?

`rank_automation_candidates`, with the assumption "each step takes 1 minute":

**Candidate 1**

> When a ticket is moved to group tech, add tag "escalated" to the ticket.

| Measured | Value |
|---|---|
| Done by hand, per week | 39.7 |
| Consistency (moves to tech that get the tag) | 93% |
| Coverage (tags that come right after a move) | 100% |
| Wrong-fire rate | 7% |
| Typical gap after the move | 1.5 minutes |
| Different people doing it | 8 |
| Estimate, from your 1 minute per step | about 34 hours a year |

The ready-to-install Zendesk trigger:

```json
{
  "trigger": {
    "title": "WorkTrace: When a ticket is moved to group tech, add tag 'escalated' to the ticket",
    "active": false,
    "conditions": {
      "all": [{ "field": "group_id", "operator": "value", "value": "<GROUP_ID:tech>" }],
      "any": []
    },
    "actions": [{ "field": "current_tags", "value": "escalated" }]
  }
}
```

It goes to `POST /api/v2/triggers`. It is created with `"active": false`, so nothing happens until an admin reviews and switches it on. On this test data the group id is a placeholder; on a real import, WorkTrace learns the real group ids and fills them in.

**Candidate 2**

> When a ticket's status changes to open and it has tag "billing", move the ticket to group billing.

| Measured | Value |
|---|---|
| Done by hand, per week | 46.3 |
| Consistency | 68% |
| Wrong-fire rate | 32% |
| Typical gap | 6.7 minutes |
| Estimate, from your 1 minute per step | about 40 hours a year |

The wrong-fire rate is high: in about a third of cases, agents chose **not** to move a billing-tagged ticket. That is exactly why WorkTrace shows it. Someone should look at those tickets before switching this rule on.

Both planted repeated steps were found, and nothing else was suggested.

### Step 4: Record the decision, then check it

On 17 October the team switches on Candidate 1's trigger and records it with `record_decision`. Thirty days later, `check_decision` compares 17 September to 17 October with 17 October to 16 November:

| Measure | Before | After | Statistical test | Result |
|---|---|---|---|---|
| "escalated" added by hand, per week | 39.7 | 0 | p < 0.001 | improved |
| "escalated" added by the trigger, per week | 0 | 39.7 | | (the expected effect) |
| Typical tech resolution time | 68.4 h | 40.1 h (down 41%) | p < 0.001 | improved |
| Tech tickets reopened or bounced back | 10.6% (18 of 170) | 15.5% (27 of 174) | p = 0.18 | no significant change |

**Verdict: improved.**

The reopen row matters. It went up, but a rise this size would happen by chance about 1 time in 5, so WorkTrace does not call it real, and it does not hide it either. The check also says, every time, that other changes in the same weeks could explain a difference.

To make sure the check does not invent improvements, the same check was run on a copy of the helpdesk **with no change made**. It reported **no measurable change**.

### Step 5: The weekly summary

`worktrace digest --days 7` for the week of 9 to 15 November, trimmed:

```markdown
# WorkTrace digest: 2026-11-09 to 2026-11-15

## Support tickets
Completed: 183.
Largest team-controlled stage: **open** (33% of lead time). Items stuck past their usual time: 2.

| Team | Completed | Lead time median | p90 |
|---|---|---|---|
| tech | 42 | 38.34h | 65.78h |
| billing | 51 | 21.11h | 66.18h |
| tier1 | 90 | 10.93h | 45.08h |

## Repeated manual steps
| Pattern | Per week | Consistency | People |
|---|---|---|---|
| ticket_status_changed[to=open] (when tagged billing) -> ticket_group_changed[to=billing] | 48.0 | 70% | 8 |

## Decisions
Due for review:
- **Trigger adds tag escalated when moved to tech** (decided 2026-10-17, 30 days ago): verdict **improved**.
```

The escalated-tag step has gone from the repeated steps (the trigger does it now), the billing step is still there, and the decision is due with its verdict.

### Step 6: Asking in plain words

With WorkTrace connected to Claude, the same results come from a conversation:

> **Support lead:** What should we automate first?
>
> **Claude** *(calls `rank_automation_candidates`)*: The top candidate is adding the "escalated" tag when a ticket moves to tech. Agents do it by hand about 40 times a week, after 93% of moves, and the tag is never added any other way. A rule would act wrongly about 7% of the time, so check a few of those tickets first. I can't estimate time saved unless you tell me roughly how long the step takes. Here is the trigger, created switched off...

Claude chooses which tool to call and explains the result. Every number in its answer comes from WorkTrace.

---

## 5. Architecture: how it is built

### 5.1 The big picture

```mermaid
flowchart LR
    subgraph Sources
        Z[Zendesk]
        J[Jira]
        B[Event logs<br/>e.g. BPI 2013]
        S[Synthetic<br/>test data]
    end
    subgraph Import["Importers (pseudonymise on the way in)"]
        I[zendesk.py / jira.py /<br/>bpi2013.py / synthetic*.py]
        W[store.py<br/>buffered, idempotent writer]
    end
    DB[(DuckDB file<br/>one database per<br/>team or company)]
    subgraph Analytics["Analytics (deterministic, tested)"]
        A1[cycle_time / flow]
        A2[repetition / automation / rules]
        A3[decisions]
        A4[digest]
    end
    subgraph Interfaces
        M[MCP server<br/>10 tools, 2 resources, 3 prompts]
        C[CLI<br/>import, digest, delete-tenant]
    end
    AI[Claude or another<br/>MCP-capable assistant]
    U[Support lead]

    Z & J & B & S --> I --> W --> DB
    DB --> A1 & A2 & A3 & A4
    A1 & A2 & A3 --> M
    A4 --> C
    M <--> AI <--> U
    C --> U
```

In words:

1. **Sources** hold the history: Zendesk tickets, Jira issues, event logs.
2. **Importers** read that history through each tool's API. On the way in they replace every person with a pseudonym, drop all text, and translate each tool's own vocabulary into one shared set of activities.
3. **The event store** is a single DuckDB file. Everything WorkTrace knows is in it.
4. **Analytics** modules read the store and calculate. They are plain Python and SQL with fixed definitions, so the same data always gives the same answer.
5. **Interfaces** expose the results: the MCP server for AI assistants, and the command line for imports, summaries and deletion.

### 5.2 What MCP is

**MCP (Model Context Protocol)** is an open standard that lets AI assistants use outside tools in a uniform way, much like USB lets any device plug into any computer. A program that offers tools over MCP is an **MCP server**. Claude Code, Claude Desktop and other assistants are **MCP clients**.

When a user asks a question, the assistant reads the list of tools WorkTrace offers, picks one, sends the inputs, and receives structured results. WorkTrace runs over **stdio** (a local process the assistant starts) or **Streamable HTTP** (a network server).

### 5.3 The data model

The store is **event-centric**: every change is one event, and everything else is calculated from events.

| Table | Holds |
|---|---|
| `actors` | pseudonymised people and rules, with flags: `is_bot` (automation) and `is_external` (customers) |
| `objects` | work items: tickets, Jira issues, pull requests, with their owning team |
| `events` | every change: activity, time, actor, team, details (no text) |
| `event_objects` | which work item each event belongs to |
| `object_links` | explicit links between items in different tools, with the rule that made them |
| `status_map` | each status and its category (new, indeterminate, waiting, done) |
| `sync_state` | when each source was last imported |
| `import_progress` | where an interrupted import should resume |
| `source_refs` | names mapped to tool ids, such as a Zendesk group's id, so triggers can use real ids |
| `decisions` | the decision log |

Every table carries a `tenant_id`, so several teams or companies can live in one file without mixing.

### 5.4 Every answer has the same shape

Each tool returns `{data, meta}`:

- `data` is the result.
- `meta` says how it was produced: `basis` (`measured` or `estimate`), the time window, sample size, method, and notes such as "low sample size" or "2 groups hidden because too few people".

The server's instructions tell the assistant to report numbers as returned, to state assumptions with any estimate, and never to describe individuals.

### 5.5 Tech stack

| Part | Choice | Why |
|---|---|---|
| Language | Python 3.12 | data work, a mature MCP SDK |
| Package manager | uv | fast, reproducible installs |
| Database | DuckDB | analytical SQL in a single file, no server to run |
| MCP | official MCP Python SDK 2.x | structured outputs, tool annotations, stdio and HTTP |
| HTTP client | httpx | importers, with retries and rate-limit handling |
| Tests | pytest, with fake APIs built from the vendors' documentation | exact-value tests on known histories |

Three runtime dependencies in total: `duckdb`, `httpx`, `mcp`. About 4,800 lines of Python.

### 5.6 Project layout

```
src/worktrace/
  __init__.py        command line: seed, import, digest, delete-tenant, serve
  server.py          MCP server: tools, resources, prompts
  schema.py          tables and canonical activities
  db.py              connection and automatic upgrades
  privacy.py         pseudonyms and secret scrubbing
  config.py          settings from environment variables
  analytics/
    cycle_time.py    resolution and first-response times, stages
    flow.py          bottlenecks, period comparison, rework
    repetition.py    repeated-step patterns
    automation.py    ranking automation candidates
    rules.py         ready-to-install Zendesk triggers
    decisions.py     record, list, check, delete decisions
    digest.py        the period summary
    stats.py         percentiles and statistical tests
  ingest/
    zendesk.py       Zendesk importer (dry run, resume)
    jira.py          Jira importer
    bpi2013.py       BPI Challenge 2013 event log
    store.py         shared writer, tenant deletion
    synthetic*.py    test data with planted problems
tests/               73 tests
docs/                this document, the overview, the pilot runbook
```

---

## 6. The tools, resources and prompts

The analysis tools only read. `record_decision` and `delete_decision` write, and only to the decision log.

| Tool | Answers |
|---|---|
| `query_activity` | How much work happened, and where? (counts by team, activity, tool, day or week; never by person) |
| `get_cycle_time` | How long does work take? Resolution, first reply, time per status, reopen and reassignment rates |
| `find_bottlenecks` | Where does work lose time? Stages ranked, the team's own bottleneck, stuck items, rework |
| `compare_periods` | Did a metric get better or worse between two periods, and is the change real? |
| `find_repetition` | Which steps do people repeat by hand? |
| `rank_automation_candidates` | What should we automate first? Rules, measured volume, wrong-fire rate, Zendesk trigger, optional estimate |
| `record_decision` | Remember a change and when it took effect |
| `list_decisions` | What have we decided, and which are due for a check? |
| `check_decision` | Did the change work? Verdict with before and after |
| `delete_decision` | Remove a decision recorded by mistake |

| Resource | Contents |
|---|---|
| `worktrace://metrics` | definitions of every metric and activity |
| `worktrace://sources` | connected sources, last import times, volumes, link coverage |

| Prompt | Does |
|---|---|
| `support_operations_review` | a full support review, asking for assumptions before estimating savings |
| `delivery_flow_review` | the same for software delivery on Jira and GitHub |
| `decision_review` | checks every decision that has enough data |

---

## 7. Privacy and safety rules

These rules are enforced in the code and covered by tests.

| Rule | How |
|---|---|
| **No content** | Ticket subjects, messages, attachments and customer details are never read into the store. |
| **No names or emails** | People become HMAC pseudonyms during import. Without the secret key, a code cannot be turned back into a person. |
| **No per-person reports** | No tool groups results by person. Asking for it is refused. |
| **Small groups hidden** | Any result backed by fewer than 3 people is withheld, so nobody can be singled out. |
| **Customers are not staff** | All customers are one shared anonymous party and never count as team members. |
| **Automation is separate** | Changes made by triggers and automations are flagged and excluded from "manual" counts. |
| **Measured versus estimated** | Savings appear only as estimates built from the user's own assumptions, labelled as such. |
| **Elapsed time is not effort** | A ticket open for 10 hours is never reported as 10 hours of work. |
| **Changes are tested** | Nothing is called an improvement unless a statistical test supports it. |
| **No secrets in decisions** | Decision text is scrubbed of emails, tokens, keys and URL parameters before it is saved. |
| **Read only in the helpdesk** | Importers only send read requests. Suggested triggers are created switched off. |
| **Deletion** | `worktrace delete-tenant` removes every row for one team or company. |

---

## 8. How a pilot with a real team runs

There is no self-service website yet. A pilot is run together on a call, following [PILOT-RUNBOOK.md](PILOT-RUNBOOK.md).

| Step | Time | What happens |
|---|---|---|
| 1. Setup call | about 30 min | On a screen share, the customer's admin installs the importer **on their own computer** and creates a Zendesk API token. They pause sharing while pasting it, so the token is never seen by or sent to WorkTrace's developer. |
| 2. Dry run | 2 min | WorkTrace counts the tickets it would read, estimates the time, and shows exactly which fields it reads. It writes nothing. |
| 3. Import | usually 10 to 30 min | 90 days of ticket changes, no content. If it stops, it resumes where it left off. The admin then revokes the token in Zendesk. |
| 4. Review | 30 min | On the customer's screen: their bottleneck, top three repeated steps with triggers, and the summary. The data file stays with them unless they choose to send it. |
| 5. Follow-up | about 20 min, 30 days later | If they switched a trigger on, they import just the new weeks with a fresh token, and `check_decision` shows whether it worked. |

Why an admin token: a Zendesk API token works across the whole account and cannot be limited to read-only, and the full ticket-history export is admin-only. That is why it is used only on the customer's own computer and revoked straight after. Signing in through Zendesk's OAuth with a read-only scope would be safer; it is not supported yet and is the next security improvement.

---

## 9. What it has been tested on

### Automated tests

73 tests, all passing. They check exact values on small hand-built histories, run the importers against fake Zendesk and Jira APIs built from the vendors' documentation, and run the MCP server end to end. They include the privacy rules, interrupted imports that resume, tenant deletion, trigger export, decision checks and the summary.

### Test data with planted problems

Every planted problem was found (section 4), the decision check reported the planted improvement, and on data with no change it reported no measurable change.

### Real, public data

| Dataset | What WorkTrace reported |
|---|---|
| **Volvo IT incident log** (BPI Challenge 2013: 7,554 incidents, 1,440 staff) | Median resolution 15 h, 90th percentile 438 h. 34% of time waiting on users or vendors. 51% of incidents reassigned and 17% bounced back. 21% needed rework, and that rework was 43% of all resolution time. Only weak automation candidates, because the log has no tags or comments. |
| **Apache Kafka's public Jira** (about 1,200 issues) | 86% of lead time in not-started statuses (backlog). After work started, "Patch Available" was the largest stage. Throughput up 40% on the previous 30 days (significant, p = 0.008). No automation candidates: open-source projects have few repeated manual routines. |

Real data forced fixes that test data could not reveal, for example how rework is counted for tickets, and recognising "picking up a ticket" as a person starting work rather than something to automate.

### What has not been tested

**It has not yet been run on a live company's Zendesk account.** The importer was built and tested against a fake API made from Zendesk's documentation. The pilots exist to close that gap.

---

## 10. What WorkTrace does not do

| It does not | Because |
|---|---|
| Replace Zendesk or any helpdesk | It only reads history. Agents keep working exactly as before. |
| Monitor or rank individual agents | It has no per-person view by design, and hides groups under 3 people. |
| Read ticket text or understand what customers write | It only sees changes: status, group, tags, priority, assignment, replies without their text. |
| Switch triggers on by itself | Triggers are exported switched off. A person reviews and enables them. |
| Prove cause | Before and after shows whether numbers moved, not why. It says so every time. |
| Measure effort | Durations are calendar time. It never turns them into hours worked. |
| Invent time savings | Savings appear only from the user's own assumption, labelled as an estimate. |
| Guess links between tools | A Zendesk ticket and a Jira issue are only linked by an explicit rule. Zendesk-to-Jira linking is not built yet. |
| Run as a website with sign-up | Not yet. Pilots are run on a call. A hosted version is planned. |
| Import GitHub, Freshdesk or Jira Service Management | Not yet. They are on the roadmap. |
| Sync automatically on a schedule | Imports are run by hand today. Scheduled sync is planned. |
| Use read-only OAuth | Not yet. It uses an admin API token on the customer's computer, revoked after. |

---

## 11. Status and roadmap

**Done:**

- 10 tools, 2 resources, 3 prompts
- Zendesk importer with dry run, resume and tenant deletion
- Jira and BPI 2013 importers
- Bottlenecks with customer waiting kept separate
- Repeated-step detection and ranked automation candidates
- Ready-to-install Zendesk triggers
- Decision tracking with before/after checks
- The weekly summary command
- Pilot runbook

**Next, in order:**

1. First pilots on real Zendesk accounts
2. Read-only OAuth sign-in for Zendesk
3. Linking a Zendesk ticket to the Jira issue it was escalated to
4. A hosted version, so teams can connect without installing anything
5. Scheduled imports and the summary sent by email or Slack
6. GitHub importer, then Freshdesk and Jira Service Management

---

## 12. Running it yourself

Requires Python 3.12+ and [uv](https://docs.astral.sh/uv/).

```bash
git clone https://github.com/nithinskumar866/mcp.git worktrace
cd worktrace
uv sync

# create the test helpdesk used in this document
uv run worktrace --db data/support.duckdb --tenant demo-support seed --domain support --reset

# the weekly summary
uv run worktrace --db data/support.duckdb --tenant demo-support digest --days 7

# connect it to Claude Code (use absolute paths; in PowerShell, quote the -- as '--')
claude mcp add -s user worktrace-support -- uv run --directory "/abs/path/to/worktrace" worktrace --db "/abs/path/to/worktrace/data/support.duckdb" --tenant demo-support serve

# run the tests
uv run pytest
```

Then ask Claude: *"Where do our tickets spend time, and what should we automate first?"*

---

## 13. Glossary

| Term | Meaning |
|---|---|
| **Actor** | Whoever made a change: a person (stored as a pseudonym), an automatic rule, or the customer. |
| **API token** | A password-like key that lets a program use a service's API on an account's behalf. |
| **Automation candidate** | A repeated manual step that a rule could do, with measured volume and wrong-fire rate. |
| **Bottleneck** | The stage where work spends the most time. WorkTrace names the team's own bottleneck, excluding customer waiting. |
| **Consistency** | How often step B follows step A. |
| **Coverage** | How often step B happens only right after step A. |
| **Decision** | A recorded change, with the date it took effect, so its effect can be checked later. |
| **Digest** | The one-page summary report for a period. |
| **DuckDB** | An embedded analytical database stored in one file. |
| **Estimate** | A figure calculated from the user's own assumption, never presented as measured. |
| **Event** | One recorded change on a work item. |
| **HMAC pseudonym** | A code made from a person's id with a secret key. The same person always gets the same code, but it cannot be reversed without the key. |
| **Lead time / resolution time** | Time from a ticket being created to being solved. |
| **MCP** | Model Context Protocol, the open standard that lets AI assistants use outside tools. |
| **Median / typical** | The middle value: half the tickets were faster, half slower. Less distorted by a few extreme tickets than an average. |
| **p-value** | How likely a difference this large would be by chance alone. Below 0.05 is treated as a real change. |
| **Pilot** | A free trial run together with a real team on their own data. |
| **Rework** | A ticket reopened after being solved, or bounced back to a group that already had it. |
| **Stage** | A status a ticket sits in, with its category: new, with the team, waiting, or done. |
| **Synthetic data** | Made-up data with known, planted problems, used to check that the tool finds them. |
| **Tenant** | One team or company's data, kept separate from others in the same database. |
| **Trigger** | A Zendesk automatic rule: "when this happens, do that". |
| **Wrong-fire rate** | How often a rule that always fires would act where people chose not to. |
