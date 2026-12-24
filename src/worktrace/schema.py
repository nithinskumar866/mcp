"""Canonical event store schema.

Object-centric (in the spirit of OCEL 2.0): an event can touch several objects
(a Jira issue, a GitHub PR, ...) through `event_objects`, and objects are
related to each other through `object_links` produced by explicit correlation
rules. Every table is keyed by tenant_id so tenant isolation is structural.

Actors are pseudonymous: `actor_id` is an HMAC of the source identity, and no
names, emails or usernames are stored.
"""

DDL = """
CREATE TABLE IF NOT EXISTS actors (
    tenant_id   VARCHAR NOT NULL,
    actor_id    VARCHAR NOT NULL,
    source      VARCHAR NOT NULL,
    team        VARCHAR,
    is_bot      BOOLEAN NOT NULL DEFAULT FALSE,
    -- customers / requesters: outside the organisation. Never counted as staff, never a
    -- candidate for automation, and stored as one shared pseudonym per source.
    is_external BOOLEAN NOT NULL DEFAULT FALSE,
    PRIMARY KEY (tenant_id, actor_id)
);

CREATE TABLE IF NOT EXISTS objects (
    tenant_id     VARCHAR NOT NULL,
    object_id     VARCHAR NOT NULL,
    object_type   VARCHAR NOT NULL,   -- jira_issue | github_pr | support_ticket
    source        VARCHAR NOT NULL,   -- jira | github | ...
    external_key  VARCHAR NOT NULL,   -- e.g. PAY-123, org/repo#45
    title         VARCHAR,
    team          VARCHAR,            -- owning team (process owner, not a person)
    created_at    TIMESTAMP NOT NULL,
    attributes    JSON,
    PRIMARY KEY (tenant_id, object_id)
);

CREATE TABLE IF NOT EXISTS events (
    tenant_id        VARCHAR NOT NULL,
    event_id         VARCHAR NOT NULL,   -- stable, derived from source + source_event_id (idempotent re-ingest)
    source           VARCHAR NOT NULL,
    source_event_id  VARCHAR NOT NULL,
    activity         VARCHAR NOT NULL,   -- canonical activity name, see ACTIVITIES
    ts               TIMESTAMP NOT NULL, -- UTC
    actor_id         VARCHAR NOT NULL,
    team             VARCHAR,            -- denormalised owning team of the subject object
    attributes       JSON,
    PRIMARY KEY (tenant_id, event_id)
);

CREATE TABLE IF NOT EXISTS event_objects (
    tenant_id  VARCHAR NOT NULL,
    event_id   VARCHAR NOT NULL,
    object_id  VARCHAR NOT NULL,
    qualifier  VARCHAR NOT NULL,   -- 'subject' for the primary object of the event
    PRIMARY KEY (tenant_id, event_id, object_id)
);

CREATE TABLE IF NOT EXISTS object_links (
    tenant_id       VARCHAR NOT NULL,
    from_object_id  VARCHAR NOT NULL,
    to_object_id    VARCHAR NOT NULL,
    link_type       VARCHAR NOT NULL,  -- e.g. implements
    rule            VARCHAR NOT NULL,  -- correlation rule that produced the link
    confidence      DOUBLE NOT NULL,
    PRIMARY KEY (tenant_id, from_object_id, to_object_id, link_type)
);

-- Maps source-specific workflow statuses to categories (new | indeterminate | waiting | done;
-- waiting = on the customer or a third party, outside the team's control),
-- taken from the source itself where possible (Jira statusCategory).
CREATE TABLE IF NOT EXISTS status_map (
    tenant_id  VARCHAR NOT NULL,
    source     VARCHAR NOT NULL,
    status     VARCHAR NOT NULL,
    category   VARCHAR NOT NULL,
    PRIMARY KEY (tenant_id, source, status)
);

-- Team process decisions ("we automated the escalated tag"), checked later against the
-- measured metrics. Free text is scrubbed of secrets and contact details before storage.
CREATE TABLE IF NOT EXISTS decisions (
    tenant_id          VARCHAR NOT NULL,
    decision_id        VARCHAR NOT NULL,
    title              VARCHAR NOT NULL,
    rationale          VARCHAR,
    decided_on         TIMESTAMP NOT NULL,  -- when the change took effect (UTC)
    entity             VARCHAR NOT NULL,    -- work item type the decision affects
    teams              JSON,                -- owning teams in scope, NULL = all
    metrics            JSON NOT NULL,       -- compare_periods metrics to check
    stage              VARCHAR,             -- for metric stage_time
    pattern            VARCHAR,             -- find_repetition pattern the decision targets
    review_after_days  INTEGER NOT NULL,
    recorded_at        TIMESTAMP NOT NULL,
    PRIMARY KEY (tenant_id, decision_id)
);

-- An import in progress: where to pick up after an interruption. Deleted when the import
-- finishes, so a row here means "resume me".
CREATE TABLE IF NOT EXISTS import_progress (
    tenant_id    VARCHAR NOT NULL,
    source       VARCHAR NOT NULL,
    cursor       VARCHAR NOT NULL,   -- next page to fetch
    since        TIMESTAMP NOT NULL,
    tickets      INTEGER NOT NULL,
    events       INTEGER NOT NULL,
    started_at   TIMESTAMP NOT NULL,
    updated_at   TIMESTAMP NOT NULL,
    PRIMARY KEY (tenant_id, source)
);

-- Names WorkTrace reports mapped back to the source's ids (e.g. Zendesk group name -> id),
-- so an exported rule can carry the real id. Never people.
CREATE TABLE IF NOT EXISTS source_refs (
    tenant_id    VARCHAR NOT NULL,
    source       VARCHAR NOT NULL,
    kind         VARCHAR NOT NULL,   -- group | status | ...
    name         VARCHAR NOT NULL,
    external_id  VARCHAR NOT NULL,
    PRIMARY KEY (tenant_id, source, kind, name)
);

CREATE TABLE IF NOT EXISTS sync_state (
    tenant_id        VARCHAR NOT NULL,
    source           VARCHAR NOT NULL,
    last_synced_at   TIMESTAMP NOT NULL,
    mode             VARCHAR NOT NULL,  -- synthetic | backfill | webhook
    PRIMARY KEY (tenant_id, source)
);
"""

# Canonical activity vocabulary. Connectors map source-specific events onto these.
ACTIVITIES: dict[str, str] = {
    "issue_created": "Jira issue created. attributes.status = initial status.",
    "issue_assigned": "Jira issue assigned.",
    "issue_status_changed": "Jira status transition. attributes.from / attributes.to.",
    "issue_label_added": "Label added to a Jira issue. attributes.label.",
    "issue_resolved": "Jira issue resolved (reached a done status).",
    "pr_opened": "GitHub pull request opened.",
    "pr_commit_pushed": "Commit pushed to an open pull request.",
    "pr_checks_completed": "CI checks finished on a pull request (usually a bot). attributes.conclusion.",
    "pr_reviewed": "Pull request review submitted. attributes.state = approved | changes_requested | commented.",
    "pr_merged": "Pull request merged.",
    "ticket_created": "Support ticket created. attributes.status = initial status, attributes.channel.",
    "ticket_status_changed": "Support ticket status change. attributes.from / attributes.to.",
    "ticket_assigned": "Support ticket assigned to an agent (who is not recorded).",
    "ticket_group_changed": "Support ticket moved to another group/queue. attributes.from / attributes.to.",
    "ticket_tag_added": "Tag added to a support ticket. attributes.tag.",
    "ticket_priority_changed": "Support ticket priority changed. attributes.to.",
    "ticket_replied": "Public reply on a support ticket (by staff, or by the customer if external).",
    "ticket_note_added": "Internal note on a support ticket.",
}

# Additive schema changes for databases created by older versions.
MIGRATIONS = [
    "ALTER TABLE actors ADD COLUMN IF NOT EXISTS is_external BOOLEAN DEFAULT FALSE",
]

# Work item types whose progress is a status workflow (status_map categories apply).
STATUS_WORKFLOWS: dict[str, tuple[str, str]] = {
    "jira_issue": ("issue_created", "issue_status_changed"),
    "support_ticket": ("ticket_created", "ticket_status_changed"),
}

STATUS_CATEGORIES = ("new", "indeterminate", "waiting", "done")
