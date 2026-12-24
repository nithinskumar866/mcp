# WorkTrace and contextbaton: the complete overview

This document explains, from the beginning, everything about the two products:

- **WorkTrace** (this repository, `nithinskumar866/mcp`): measures how work flows through a team's tools and what to automate.
- **contextbaton** (repository `nithinskumar866/climcp`, folder `cli mcp`): keeps handoff notes and decisions for developers and their AI assistants.

For WorkTrace alone, with a complete worked example from real output, see [WORKTRACE-EXPLAINED.md](WORKTRACE-EXPLAINED.md).

It covers what MCP is, the idea behind each product, why each exists, how each works, the technology, real use cases, how they work together, why they are kept separate, what neither of them does, and where they are going.

---

## Contents

1. [The short version](#1-the-short-version)
2. [What MCP is](#2-what-mcp-is)
3. [The two problems](#3-the-two-problems)
4. [contextbaton](#4-contextbaton)
5. [WorkTrace](#5-worktrace)
6. [Side by side](#6-side-by-side)
7. [How they work together](#7-how-they-work-together)
8. [Why they are separate](#8-why-they-are-separate)
9. [What they do not do](#9-what-they-do-not-do)
10. [Where they fit in the market](#10-where-they-fit-in-the-market)
11. [Status and roadmap](#11-status-and-roadmap)
12. [Glossary](#12-glossary)

---

## 1. The short version

| | contextbaton | WorkTrace |
|---|---|---|
| **One line** | Remembers *why* work was done. | Measures *how* work actually flows. |
| **Question it answers** | "Where did I leave off, and why is the code like this?" | "Where does our work get stuck, what do we repeat by hand, and did our change help?" |
| **For** | Individual developers and their AI coding assistants | Support leads (first), engineering managers (later) |
| **Data** | Markdown notes inside the git repository | Event history imported from Zendesk, Jira, GitHub, event logs |
| **Language** | TypeScript (Node.js) | Python |
| **Business** | Free, open source (MIT) | The product to sell (SaaS), early access now |

Both are **MCP servers**: AI assistants such as Claude can use them directly. They solve different problems for different people, so they are separate products. They share one idea, the **decision**, and WorkTrace has taken that idea over: it records a team's process decisions and later *measures* whether they worked.

---

## 2. What MCP is

### The problem MCP solves

An AI assistant such as Claude knows a lot in general but nothing about *your* systems: your tickets, your code history, your notes. Before MCP, every AI product had to build its own one-off connection to every tool. Ten assistants and ten tools meant a hundred custom integrations.

### The idea

**MCP (Model Context Protocol)** is an open standard, introduced by Anthropic in 2024 and now supported by Claude, ChatGPT, Cursor, VS Code, GitHub Copilot and many others. It defines one common way for an AI assistant to talk to an outside program.

A useful comparison is **USB**: before USB, every device needed its own port and driver. With USB, any device works with any computer. With MCP, any tool that speaks MCP works with any assistant that speaks MCP.

### The parts

| Part | What it is | Example |
|---|---|---|
| **MCP client** | The AI application the person uses | Claude Code, Claude Desktop, Cursor |
| **MCP server** | A program that offers capabilities to the AI | WorkTrace, contextbaton |
| **Tools** | Actions the AI can call, with typed inputs and outputs | `find_bottlenecks(entity="support_ticket")` |
| **Resources** | Read-only documents the AI can read | `worktrace://metrics` (metric definitions) |
| **Prompts** | Ready-made instructions a person can pick | "Review support operations" |
| **Transport** | How client and server talk | **stdio** (the client starts the server as a local process) or **Streamable HTTP** (the server runs on the web) |

### How a call works

1. The person asks the assistant: *"Where are our tickets slow?"*
2. The assistant sees the tools the connected servers offer, with their descriptions, and decides to call `find_bottlenecks`.
3. The client sends the call to the WorkTrace server.
4. The server runs the analysis on its own data and returns structured results (JSON).
5. The assistant explains the results to the person in plain language.

The important point: **the server does the work, and the AI explains it.** This is the core design idea behind WorkTrace. Language models are good at explaining and bad at exact arithmetic over thousands of records, so WorkTrace computes every number in code and the AI only interprets them.

### Why MCP matters for these products

- **No user interface needed to be useful.** People already use AI assistants daily; MCP puts the product inside the assistant.
- **Works with every major assistant**, not one vendor.
- **The assistant combines servers.** If both WorkTrace and contextbaton are connected, one question can use both (section 7).

---

## 3. The two problems

Teams lose two different kinds of knowledge.

**Problem 1: context is lost (contextbaton).** When someone stops working on something (end of day, leave, a new project), the important context disappears: what was done, why, what failed, what's next. AI coding assistants make it worse: each session starts from zero, and each tool keeps its own memory that teammates can't see.

**Problem 2: nobody can see how the work really flows (WorkTrace).** Managers ask "why are tickets slow?", "what should we automate?", "did last month's change help?". The answers are buried in thousands of status changes across several tools. Helpdesk reports show averages, not causes. Exports and spreadsheets take days. And if you let an AI read raw data, it improvises the maths and can produce numbers that look right but are wrong.

---

## 4. contextbaton

### The idea

> *Safe, local-first handoff notes for developers and their AI assistants.*

Short notes about the work (handoffs) and the reasons behind it (decisions) are kept **as Markdown files in the repository**, shared through normal git. Any AI assistant can read and write them through MCP. Secrets are removed before anything is saved, and notes that may be out of date are flagged.

### Why it exists

- AI coding assistants forget everything between sessions.
- Each assistant's built-in memory is personal, hidden and not shared with the team. (Cursor even removed its Memories feature in favour of rules files in the repo.)
- Notes written by people or AI often contain pasted secrets: passwords, tokens, keys.
- Old notes become wrong as the code changes, and nobody notices.

### What it does

| Capability | Detail |
|---|---|
| **Handoff notes** | Sections: Goal · What's done · Current state · Files changed · Decisions and why · What was tried and didn't work · Tests passed / not run · Next step · Risks and warnings |
| **Decision records** | The decision, its reason, the alternatives considered and the consequences |
| **Automatic git snapshot** | Branch, changed files and recent commits are filled in when a handoff is saved |
| **Secret scrubbing** | Every field is scrubbed separately, then the finished file is scanned again. If anything remains, saving is refused. `PASSWORD=hunter22` becomes `PASSWORD=[REDACTED: password]`. References such as `${DB_PASSWORD}` are left alone. |
| **Pre-commit hook** | Blocks commits of notes that still contain secrets, checking the staged copy that would actually be committed |
| **Staleness warnings** | A note is flagged *possibly outdated* if its related files changed by more than 50 lines since the note's last commit, a related file was deleted, or nobody confirmed it in 90 days (both limits configurable) |
| **Confirmation** | Marking a note "still true" after checking it resets the clock |

### How it works

```
your-project/
├── AGENTS.md                      ← gets a short pointer to .context/
└── .context/
    ├── handoffs/2026-11-19-payment-webhook-retries.md
    ├── decisions/2026-11-19-use-postgres.md
    └── config.json                ← staleness limits
```

Each note is Markdown with frontmatter: `title`, `author`, `date`, `status` (active, done or outdated), `related_files`, `commit`, `last_confirmed`.

Freshness is measured from **the last commit that changed the note file**, because notes are committed together with the code they describe, so that commit is the version of the code the note talks about.

**MCP tools (5):**

| Tool | Does |
|---|---|
| `get_latest_handoff` | Returns the most recent active handoff; meant for the start of a session |
| `search_notes` | Word search over handoffs and decisions |
| `write_handoff` | Saves a handoff, one field per section; git state is filled in automatically |
| `record_decision` | Saves a decision with reason, alternatives and consequences |
| `confirm_note` | Marks a note as still true |

**Commands:** `init`, `save`, `check` (exits with an error if secrets are found, so it works in CI), `status`, `confirm`, `mcp`.

### Tech stack

| Layer | Choice |
|---|---|
| Language | TypeScript, Node.js 20+ |
| MCP | `@modelcontextprotocol/sdk` (official TypeScript SDK), stdio transport |
| Secret detection | `@secretlint/core` plus custom patterns (passwords, JWTs, bearer tokens, connection strings) |
| CLI | `commander` |
| Notes | Markdown with YAML frontmatter (`yaml`), validation with `zod` |
| Storage | Plain files in git. No database, no cloud. |
| Tests | Vitest, about 120 tests, most of them running real git in throwaway repositories |
| Distribution | npm package `contextbaton` (`npx contextbaton ...`), MIT licence |

### Use cases

1. **End of day:** "Write my handoff." The assistant calls `write_handoff`; a token pasted into the notes is removed; the note is committed with the code.
2. **Next morning or a new AI session:** "Where did I leave off?" The assistant calls `get_latest_handoff` and continues from the next step.
3. **"Why is the retry cap 3?"** `search_notes` finds the decision: the provider rate-limits after 5 calls a minute.
4. **A teammate takes over** while you are on leave and reads the handoff in the repo or through their own assistant.
5. **Code review:** notes are ordinary files, so they are reviewed in pull requests.

---

## 5. WorkTrace

### The idea

> *Ask your AI assistant where your team's work gets stuck and what to automate, and get numbers you can trust.*

WorkTrace reads the event history of a team's work tools, turns it into one common timeline, and computes, deterministically, where time goes, what people repeat by hand, which rules would replace those steps, and whether a change actually helped. AI assistants use it through MCP and explain the results.

The first audience is **support teams on Zendesk** (10 to 100 agents, often escalating to Jira). The pitch: **find the clicks your agents repeat, get the trigger, prove it worked.**

### Why it exists

| Today | What goes wrong |
|---|---|
| Helpdesk reports (Zendesk Explore) | Totals and averages per status; no bottleneck finder; customer waiting mixed into "the team is slow"; the user builds every report |
| Spreadsheets of exports | Days of analyst time, repeated every quarter |
| Process-mining suites (Celonis, UiPath) | Six-figure prices, months of setup, data engineers needed |
| An AI given raw API access | It pages through records and improvises the maths; numbers can be invented |
| Engineering-metrics tools (LinearB, Swarmia, DX) | Engineering data only, and most allow per-person reports |

None of them find repeated manual steps and hand back a ready-to-use rule, and none measure whether a decision worked.

### What it does

**Analysis tools (read-only):**

| Tool | Answers | Returns |
|---|---|---|
| `query_activity` | How much work happened, and where? | Event and work-item counts by team, activity, source, type, day or week |
| `get_cycle_time` | How long does work take? | Resolution time, first response, time per status, reassignment and bounce-back rates |
| `find_bottlenecks` | Where does work lose time? | Stages ranked by share of time, the **team-controlled** bottleneck, stuck items, rework |
| `compare_periods` | Did it get better or worse? | Both periods, the change, and a significance test |
| `find_repetition` | What do people repeat by hand? | "After step A, a person does step B within minutes" patterns with count, consistency and gap |
| `rank_automation_candidates` | What should we automate first? | Ranked rules in plain English, where to build them, how often each would fire wrongly, savings only as labelled estimates from your own assumptions |

**Decision tools:**

| Tool | Does |
|---|---|
| `record_decision` | Saves "we automated the escalated tag on 17 Oct", optionally linked to the repeated step it targets; text is scrubbed of secrets and contact details |
| `list_decisions` | Lists decisions and which are due for review |
| `check_decision` | Compares equal windows before and after the decision, with significance tests, and counts the targeted step done by people versus automation. Verdict: improved, worsened, mixed, no measurable change, inconclusive or too early |
| `delete_decision` | Removes a decision recorded by mistake |

**Resources:** `worktrace://metrics` (definitions of every metric) and `worktrace://sources` (what is connected, sync times, link coverage).

**Prompts:** `support_operations_review`, `delivery_flow_review`, `decision_review`.

### How it works

```
  Work tools          Importers                 Event store        Analytics           MCP server        AI assistant
 ┌──────────┐     ┌──────────────────┐       ┌─────────────┐    ┌──────────────┐    ┌────────────┐    ┌────────────┐
 │ Zendesk  │──▶  │ map to common    │  ──▶  │ DuckDB      │──▶ │ SQL + Python │──▶ │ 10 tools   │──▶ │ asks and   │
 │ Jira     │     │ events           │       │ events      │    │ no AI        │    │ 2 resources│    │ explains   │
 │ GitHub*  │     │ pseudonymise     │       │ objects     │    │ significance │    │ 3 prompts  │    │ never      │
 │ XES logs │     │ people, drop     │       │ links       │    │ tests        │    │            │    │ invents    │
 └──────────┘     │ content          │       │ decisions   │    └──────────────┘    └────────────┘    └────────────┘
                  └──────────────────┘       └─────────────┘
 * GitHub importer planned
```

1. **Importers** read each tool's history and map it to common events: `ticket_status_changed`, `ticket_group_changed`, `ticket_tag_added`, `issue_status_changed`, `pr_merged` and so on. People are replaced by HMAC pseudonyms *before* anything is stored. Ticket subjects, messages and attachments are never read into the store.
2. **The event store** (one DuckDB file) holds events, the work items they touch, links between tools (a pull request implements a Jira issue), each tool's status categories, sync state and the decision log. Every row carries a tenant id.
3. **Analytics** are plain SQL and Python. Statuses are grouped into categories: *new*, *in progress*, *waiting* (on the customer or a third party) and *done*, so customer waiting is never blamed on the team.
4. **The MCP server** returns every answer as `{data, meta}`. `meta` says whether the numbers are measured or estimated, the time window, the sample size, the method and any caveats.
5. **The AI assistant** decides which tools to call and explains the results. Its instructions say: never invent figures, never present estimates as measured, never infer individuals.

### Privacy rules (enforced in code and tested)

- **Processes, not people.** People are stored only as pseudonyms. No tool groups by person; asking for it is refused. Any group backed by fewer than 3 people is hidden. Customers are one shared anonymous party. Bots are excluded by default.
- **No content.** No ticket subjects, bodies, attachments or names.
- **Measured vs estimated.** Savings appear only as `estimate` blocks computed from assumptions the user gives (for example "1 minute per step") and are shown with them.
- **Elapsed time is not effort.** Durations are calendar time; WorkTrace never turns them into hours worked.
- **Not everything repeated is automatable.** Replies, notes, code reviews, resolving work and picking up work are excluded, with the reason shown.
- **Changes need a significance test** before they are called an improvement, and a decision check always says that before/after does not prove cause.

### Tech stack

| Layer | Choice |
|---|---|
| Language | Python 3.12+, managed with `uv` |
| MCP | Official Python SDK (`mcp` 2.x): structured tool output, tool errors, stdio and Streamable HTTP |
| Storage and analytics | DuckDB (embedded analytical database, one file), with automatic schema upgrades |
| HTTP for importers | `httpx`, with retries, rate-limit handling (`Retry-After`) and refusal to follow links to foreign hosts |
| Statistics | Own small, dependency-free implementations: percentiles, Mann-Whitney U, Poisson rate test, two-proportion test |
| Privacy | HMAC-SHA256 pseudonyms, small-group suppression, free-text scrubbing |
| Tests | pytest, 59 tests: exact values on hand-built histories, fake APIs built from vendor docs, synthetic data with planted problems, and end-to-end MCP protocol tests |
| Distribution | GitHub (`nithinskumar866/mcp`); runs locally today, hosted version planned |

### How it was validated

| Data | Result |
|---|---|
| **Synthetic helpdesk with planted problems** | Found all of them: tech queue as the team bottleneck (59% of its time in "open"), customers' waiting kept separate (about 50%), the manual "escalated" tag (88% consistent, about 1.5 minutes after the move), manual billing routing as a tag-conditioned rule, billing's slower first reply (3.5 h vs 1.9 h) |
| **Decision tracking** on a planted change | Manual tagging 39.7 a week → 0 (all by the trigger), tech median 68 h → 40 h, verdict *improved*; on the same data without the change: *no measurable change* |
| **Real: BPI Challenge 2013** (Volvo IT incident log, 7,545 completed incidents) | Median 15.2 h, 34% waiting, 51% reassigned, 17% bounced back, rework in 21% of incidents; only weak automation candidates, which is correct for that data |
| **Real: Apache Kafka Jira** | 86% of lead time in not-started statuses; throughput up 40% and statistically significant; no automation candidates |

### Use cases

1. **Monthly support review:** "Where are tickets slow, and what should we automate?" Answer: half the time is customer waiting; tech's queue is the team's own bottleneck; automate the escalated tag (41 a week, 88% consistent).
2. **Before building a trigger:** check the wrong-fire rate. 12% of moves had no tag, so check those tickets first.
3. **A month after:** "Did the trigger work?" The decision check shows manual tagging dropped to zero and states what it can't prove.
4. **Is it us or the customer?** Separate team time from waiting on customers before anyone is blamed.
5. **Escalations to engineering:** a support ticket and its linked Jira issue count as one piece of work.
6. **Engineering flow (later):** where Jira issues wait, review delays on pull requests, before/after a process change.

---

## 6. Side by side

| | contextbaton | WorkTrace |
|---|---|---|
| Problem | Lost context and reasons | Invisible flow, repeated manual work, unproven changes |
| Main user | A developer and their AI assistant | A support lead or manager, through their AI assistant |
| Unit of information | A note written by a person or AI | An event recorded by a tool |
| Where data lives | Markdown files in the git repo | A DuckDB database per organisation |
| Source of truth | What people wrote | What the tools recorded |
| Freshness | Flagged stale when related code changes | Re-imported from the tools |
| Privacy approach | Remove secrets from text | Pseudonymise people, store no content, hide small groups, scrub decision text |
| "Decision" means | A technical choice and its reasons | A process change and its measured effect |
| MCP tools | 5 | 10 |
| Language | TypeScript | Python |
| Runs | Locally, inside each repo | Locally today; hosted per organisation planned |
| Business model | Free, open source | Paid SaaS (free pilots now) |

---

## 7. How they work together

### Today: two servers, one assistant

An MCP client can connect to several servers at once. With both connected, the assistant chooses tools from each, and the person sees one conversation. Nothing in either codebase depends on the other.

**A day with both connected:**

| Time | Person asks | Assistant uses |
|---|---|---|
| 09:00 | "Where did I leave off, and is anything on fire?" | contextbaton `get_latest_handoff` + WorkTrace `find_bottlenecks` |
| 09:20 | "Why do we cap retries at 3?" | contextbaton `search_notes` |
| 11:30 | "Is anyone else adding `needs-qa` by hand after review?" | WorkTrace `find_repetition`, `rank_automation_candidates` |
| 11:45 | "We built the rule. Record it." | WorkTrace `record_decision` (team process); contextbaton `record_decision` (the technical note in the repo) |
| 15:00 | "Is review actually slower this month?" | WorkTrace `compare_periods` |
| 18:00 | "Write my handoff." | contextbaton `write_handoff` |
| +4 weeks | "Did our decisions work?" | WorkTrace `check_decision` |

### The shared idea: decisions

Both products record decisions, but for different purposes:

- **contextbaton:** *"We use Postgres because we need transactions; we considered DynamoDB."* The goal is to **remember the reasoning**.
- **WorkTrace:** *"From 17 Oct a trigger adds the escalated tag."* The goal is to **measure the effect**.

WorkTrace has already absorbed the part of contextbaton that matters to its buyers: the decision log, with measurement on top. That is the "combined product" in practice: **find what to automate, then prove it worked.**

### Integration levels

| Level | What | When |
|---|---|---|
| **1. Side by side** | Both servers connected to the same assistant | Works today |
| **2. Decision tracking in WorkTrace** | Record a process decision, check it later | **Done** |
| **3. WorkTrace reads contextbaton decisions** | Engineering decisions written in repos (`.context/decisions/`) imported into WorkTrace and measured | Only if customers ask |
| **4. One codebase** | Rewrite one product in the other's language | Not planned: weeks of work, no visible benefit to customers |

---

## 8. Why they are separate

1. **Different buyers.** contextbaton is for an individual developer and is used every day. WorkTrace is bought by a support or engineering lead and used weekly or monthly. One product with two buyers has a weak pitch for both.
2. **Different data and trust model.** contextbaton never leaves the repo: no cloud, no account, no database. WorkTrace imports organisation-wide event history with read-only tokens and will be hosted per organisation. Merging them would either weaken contextbaton's local-only promise or limit WorkTrace.
3. **Different business models.** contextbaton is a free, open-source tool in a crowded space (AI memory tools such as Copilot Memory, Cursor rules and Byterover, and decision-log products that have failed commercially, such as Loqbooq, which shut down in 2024). WorkTrace targets a real paid gap. Keeping contextbaton free builds credibility with developers without dragging WorkTrace into a crowded market.
4. **Different languages.** TypeScript and Python. Merging means rewriting one, with no new value for customers.
5. **Different release speeds.** Each can change without risking the other.
6. **The useful overlap is already shared:** decision tracking now lives in WorkTrace.

---

## 9. What they do not do

### contextbaton does not

- Measure anything. It stores what people write; it can't tell whether a note is true, only whether it might be stale.
- Detect personal data such as emails or phone numbers (secrets only).
- Search by meaning. Search is by words.
- Sync anywhere except through git. There is no shared cloud memory across repos.
- Analyse teams or work flow.

### WorkTrace does not

- **Measure effort.** Durations are elapsed calendar time, never hours worked.
- **Report on individuals.** There is no per-person view, by design.
- **Read ticket content.** No subjects, messages, attachments or customer details, so it can't say *what* tickets are about.
- **Change anything in your tools.** It suggests triggers; people build them.
- **Prove cause.** A decision check shows whether numbers moved after a change, not why.
- **Run hosted yet.** Today it runs locally; a pilot is run with the customer on a call.
- **Import GitHub yet** (planned), or Freshdesk, Intercom or Jira Service Management (later, by demand).
- **Have live-account proof for Zendesk yet.** The Zendesk importer is tested against a fake API built from Zendesk's documentation; the first pilot will be the first live run. Detecting trigger changes (`via.channel = "rule"`) is the main assumption to confirm.

### Neither does, even together

- Replace a helpdesk, an issue tracker or a monitoring tool.
- Write code, close tickets or act on their own.
- Store or show who did what. contextbaton notes have an author field written by the person; WorkTrace has no individual view.
- Work without an AI assistant or the command line; there is no web dashboard yet (the launch page is marketing, not the product).

---

## 10. Where they fit in the market

From the market research (December 2026, five research areas):

| Neighbour | What they have | What they lack |
|---|---|---|
| Zendesk Explore / Zendesk AI | Reports, macro and trigger hygiene suggestions | Bottleneck finding, repeated-step mining into triggers, cross-tool view |
| Official MCP servers (Atlassian, GitHub, Intercom) | Search and edit records | Computed metrics; the AI does the maths |
| LinearB, Swarmia, DX | Engineering metrics over MCP | Support data, automation rules from observed steps, privacy by design |
| Celonis, UiPath | Process mining, automation ranking | Affordable, self-serve, ready-to-use rules |
| AI memory tools | Shared context for assistants | Any link to measured outcomes |

**Gaps WorkTrace fills:** repeated manual steps turned into ready-to-use rules; support and engineering in one analysis; customer waiting separated from team time; privacy by design; decisions checked against later numbers.

**Biggest risks:** Zendesk shipping its own analytics over MCP; LinearB extending its automation rules; Atlassian (which bought DX) covering Jira-only support teams.

**Naming note:** Worktrace.io is a different product (personal work logs). Public material uses "WorkTrace for support teams".

---

## 11. Status and roadmap

### Done

| | contextbaton | WorkTrace |
|---|---|---|
| Core | Notes, scrubbing, staleness, hook, CLI, 5 MCP tools | 10 MCP tools, 2 resources, 3 prompts |
| Data | Git-native | Zendesk, Jira and BPI 2013 importers; synthetic data with planted problems |
| Tests | About 120 | 59 |
| Repo | `nithinskumar866/climcp` | `nithinskumar866/mcp` |
| Launch material | README | README, demo page, launch page, outreach kit, launch kit, market research |

### Next

| When | What |
|---|---|
| Now | Early-access launch to support leads: LinkedIn, communities, Zendesk Community, Stack Overflow answers |
| First pilot | First live Zendesk import; confirm trigger detection; pilot runbook |
| After 2–3 pilots | Hosted version: Streamable HTTP, sign-in, one database per organisation, scheduled sync |
| Then | GitHub importer; more helpdesks by demand; pricing (flat per team, not per agent) |
| If asked | WorkTrace reads contextbaton's engineering decisions (integration level 3) |

---

## 12. Glossary

| Term | Meaning |
|---|---|
| **MCP** | Model Context Protocol: the open standard that lets AI assistants use outside programs |
| **MCP server / client** | The program offering tools / the AI application using them |
| **Tool / resource / prompt** | An action the AI can call / a document it can read / a ready-made instruction |
| **stdio / Streamable HTTP** | Local / web transport for MCP |
| **Handoff** | A contextbaton note: what was done, current state, next step, risks |
| **Event** | One recorded change in a tool: status changed, tag added, PR merged |
| **Work item** | A ticket, issue or pull request; a linked PR and issue count as one |
| **Lead time / resolution time** | From creation to done |
| **Waiting category** | Statuses such as *pending* and *on-hold*: waiting on the customer or a third party, not the team |
| **Team-controlled bottleneck** | The largest stage that is the team's own time |
| **Rework** | A reopened ticket, or a ticket bounced back to a group that already had it |
| **Repetition pattern** | "After step A, a person does step B on the same item within N minutes" |
| **Consistency** | Share of A steps followed by B |
| **Wrong-fire rate** | Share of A steps where people did *not* do B; a rule would be wrong that often |
| **Pseudonym (HMAC)** | A keyed hash that replaces a person's identity before storage |
| **Small-group suppression** | Hiding any result backed by fewer than 3 people |
| **Significance test / p-value** | Checks whether a difference is likely real rather than random; WorkTrace uses p < 0.05 |
| **Measured vs estimate** | Computed from recorded events vs computed from assumptions the user gave |
| **Decision check** | Before/after comparison of a recorded decision, with a verdict |
