# Pilot runbook: first import of a customer's Zendesk

One page for running a pilot on a real Zendesk account. Follow it in order. Everything here
is done **on a screen-share with the customer**, and by default **the importer runs on the
customer admin's computer**, so the token is typed there, never sent to you, and the data file
stays with them unless they choose to send it. (This is what the public launch page promises.)

## Before the call (you, 10 minutes)

- [ ] `uv sync` and `uv run pytest -q` pass on your machine.
- [ ] Pick a tenant id for the customer, e.g. `acme`. It appears in file names and nothing else.
- [ ] Send the admin the install steps a day ahead (they need Python 3.12+, uv and git; about
      10 minutes on Windows or Mac).
- [ ] On the call, the admin generates the pseudonym key on their own computer and keeps it in
      their password manager:
      `python -c "import secrets; print(secrets.token_hex(32))"`.
      The same key must be used for every import of this customer, or people get new pseudonyms
      and their history splits.
- [ ] Agree in writing (an email is fine): what is read (status, group, tag, assignment and
      priority changes; public/private reply events without their text), what is never read
      (subjects, messages, attachments, customer details), how long you keep the data, and that
      you will delete it on request with `worktrace delete-tenant`.

## On the call (30 minutes)

### 0. Install the importer on their computer (10 min)

```powershell
git clone https://github.com/nithinskumar866/mcp.git worktrace
cd worktrace
uv sync
```

### 1. They create a token (5 min)

Zendesk Admin Center → Apps and integrations → APIs → Zendesk API → **Add API token**.
They name it `WorkTrace pilot` and **copy it once**. Do not ask them to paste it in chat, email
or a document.

The incremental ticket export needs an **admin** account. If the person is not an admin, ask an
admin to create the token.

### 2. They set the environment (2 min)

In the PowerShell window that will run the import, **they** type, after **pausing the screen share** so the token is never visible to you:

```powershell
$env:ZENDESK_EMAIL = "their-admin@company.com"
$env:ZENDESK_API_TOKEN = "<paste>"
$env:WORKTRACE_PSEUDONYM_KEY = "<the key they just generated>"
```

These last only for that window. Nothing is written to disk.

### 3. Dry run first (2 min)

```powershell
uv run worktrace --db data/acme.duckdb --tenant acme import zendesk --subdomain acme --days 90 --dry-run
```

It checks access, counts tickets, estimates minutes, shows which fields would be read from a
sample ticket and which are never read, and writes nothing. Show them the `fields_read` block.

If it fails with "refused access", the token or email is wrong, or the account is not an admin.

### 4. Import (5 to 20 min, depending on volume)

```powershell
uv run worktrace --db data/acme.duckdb --tenant acme import zendesk --subdomain acme --days 90
```

Progress is printed per page. If it stops (network, rate limit, Ctrl+C):

```powershell
uv run worktrace --db data/acme.duckdb --tenant acme import zendesk --subdomain acme --resume
```

It continues from the last completed page without re-fetching earlier tickets.

Rate limits: the export is limited to 10 requests a minute; audits are paged per ticket.
2,000 tickets is roughly 10 to 15 minutes. The importer waits and retries on 429 automatically.

### 5. Look at the results together (15 min)

On their screen. If they have Claude Code or Claude Desktop, connect the server; otherwise run
`worktrace digest` and walk through the Markdown it prints. Only if they choose to, they send you
`data/acme.duckdb` afterwards (coded agents, no ticket text).

```powershell
uv run worktrace --db data/acme.duckdb --tenant acme serve
```

Ask, in this order:

1. "Where do our tickets spend time, and how much of that is waiting on customers?"
   → `find_bottlenecks` and `get_cycle_time` grouped by team.
2. "What do agents repeat by hand?" → `rank_automation_candidates` (no minutes_per_step yet).
3. For the top candidate, open the **wrong-fire rate** and ask them whether those cases make sense.
4. Only if they give a minutes-per-step number, re-run with `minutes_per_step` for the estimate.
5. If they decide to build a trigger, record it: `record_decision` with the pattern, so it can be
   checked in 30 days.

### 6. After the call (5 min)

- [ ] They revoke the API token in Zendesk (Admin Center → Zendesk API → the token → Delete),
      unless an incremental re-import is planned.
- [ ] They close the PowerShell window (the environment variables are gone with it).
- [ ] Book the follow-up 30 days after any trigger they switch on (`check_decision`).
      At the follow-up they create a fresh token, run the import with `--incremental` to fetch only
      the new weeks, then revoke the token again.
- [ ] Note the first three findings and what they said in the tracker.

## Things that go wrong

| Symptom | Cause | Fix |
|---|---|---|
| `refused access (403)` | not an admin, wrong email, or token not for this subdomain | admin creates the token; check `--subdomain` |
| `Invalid Zendesk subdomain` | typed `acme.zendesk.com` instead of `acme` | use just `acme` |
| Import very slow | large account, 10 export requests/min | let it run; use `--days 30` for a first look |
| Stopped halfway | network or rate limit | re-run with `--resume` |
| "fewer than 3 people" results withheld | small group or short window | widen `--days` or look at all groups |
| No automation candidates | genuinely little repetition, or statuses not categorised | check `worktrace://sources`; ask what they do by hand |
| Trigger changes counted as manual | unexpected `via` format on their account | export one audit (ids only) and send it to the developer |

## Deleting a customer's data

```powershell
uv run worktrace --db data/acme.duckdb --tenant acme delete-tenant
```

It asks for the tenant id to confirm (`--yes` skips the prompt). Then delete `data/acme.duckdb`
if nothing else is in it. Confirm the deletion to the customer in writing.
