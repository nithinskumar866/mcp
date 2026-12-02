"""Deterministic synthetic helpdesk (Zendesk-like) event generator with known ground truth.

Groups: tier1 (front line), billing, tech (tier 2). Statuses follow Zendesk:
new -> open -> pending (waiting on customer) / hold (waiting on third party) -> solved -> closed.

Injected, so the analytics can be checked against it:

* tech queue is slow: escalated tickets wait ~30h in `open` before tech picks them up
  (the team-controlled bottleneck), and tech parks tickets on `hold` for engineering.
* customers are slow too: `pending` (waiting on customer) is long, but it is not the
  team's time, so it must not be reported as the team's bottleneck.
* manual routing: tickets the customer tags `billing` on the web form are moved to the
  billing group by a tier1 agent a few minutes after triage, every time.
* manual tag: after escalating to tech, the agent always adds the tag `escalated`.
* ping-pong: ~15% of escalated tickets are bounced back to tier1 and escalated again.
* a Zendesk trigger (bot) closes solved tickets after 4 days: already automated.

Customers are one shared external pseudonym; no ticket subjects or bodies are generated.
"""

from __future__ import annotations

import random
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone

import duckdb

from worktrace.ingest.store import EventWriter
from worktrace.privacy import pseudonymize

SOURCE = "zendesk"
STATUSES = {"new": "new", "open": "indeterminate", "pending": "waiting", "hold": "waiting",
            "solved": "done", "closed": "done"}
GROUPS = {"tier1": 8, "billing": 5, "tech": 5}
CATEGORY_MIX = (("billing", 0.25), ("technical", 0.35), ("how_to", 0.40))


@dataclass
class SupportConfig:
    days: int = 90
    seed: int = 42
    end: datetime | None = None
    tenant_id: str = "demo-support"
    tickets_per_day: float = 25.0
    # Optional process changes, to give decision tracking a known "after" (ground truth):
    # from this time a trigger (bot) adds the escalated tag instead of the agent ...
    escalation_trigger_from: datetime | None = None
    # ... and from this time tech picks up escalations faster (queue median 30h -> 12h).
    tech_queue_fix_from: datetime | None = None


def generate_support(con: duckdb.DuckDBPyConnection, cfg: SupportConfig, pseudonym_key: bytes) -> dict:
    end = cfg.end or datetime.now(timezone.utc).replace(tzinfo=None, minute=0, second=0, microsecond=0)
    start = end - timedelta(days=cfg.days)
    gen = _Helpdesk(random.Random(cfg.seed), EventWriter(con, cfg.tenant_id), pseudonym_key, end)
    gen.trigger_from, gen.queue_fix_from = cfg.escalation_trigger_from, cfg.tech_queue_fix_from
    for status, category in STATUSES.items():
        gen.w.status_category(SOURCE, status, category)
    t = start
    while True:
        t += timedelta(hours=gen.rng.expovariate(cfg.tickets_per_day / 24))
        if t > end:
            break
        gen.ticket(t)
    counts = gen.w.flush()
    con.execute("INSERT OR REPLACE INTO sync_state VALUES (?, ?, ?, 'synthetic')", [cfg.tenant_id, SOURCE, end])
    return {"window": {"start": start.isoformat(), "end": end.isoformat()}, "tickets": gen.n_tickets, **counts}


class _Helpdesk:
    def __init__(self, rng: random.Random, writer: EventWriter, key: bytes, end: datetime) -> None:
        self.rng, self.w, self.end = rng, writer, end
        self.trigger_from: datetime | None = None
        self.queue_fix_from: datetime | None = None
        self.n_events = 0
        self.n_tickets = 0
        self.agents = {
            g: [writer.actor(pseudonymize(key, SOURCE, f"{g}-agent-{i}"), SOURCE, g) for i in range(n)]
            for g, n in GROUPS.items()
        }
        self.customer = writer.actor(pseudonymize(key, SOURCE, "external:requester"), SOURCE, None,
                                     is_external=True)
        self.trigger_bot = writer.actor(pseudonymize(key, SOURCE, "zendesk-trigger"), SOURCE, None, is_bot=True)

    def dur(self, median_h: float, sigma: float = 0.6) -> timedelta:
        return timedelta(hours=median_h * self.rng.lognormvariate(0, sigma))

    def ticket(self, created: datetime) -> None:
        rng = self.rng
        self.n_tickets += 1
        n = self.n_tickets
        category = rng.choices([c for c, _ in CATEGORY_MIX], [w for _, w in CATEGORY_MIX])[0]
        events: list[tuple] = []
        state = {"status": "new", "group": "tier1"}

        def ev(activity, ts, actor, **attrs):
            events.append((activity, ts, actor, state["group"], attrs))

        def status(to, ts, actor):
            ev("ticket_status_changed", ts, actor, **{"from": state["status"], "to": to})
            state["status"] = to

        def group(to, ts, actor):
            ev("ticket_group_changed", ts, actor, **{"from": state["group"], "to": to})
            state["group"] = to

        def agent(g):
            return rng.choice(self.agents[g])

        ev("ticket_created", created, self.customer, status="new", channel=rng.choice(["web", "email"]))
        ev("ticket_tag_added", created, self.customer, tag=category)  # from the web-form field

        # tier1 triage
        t = created + self.dur(1.5)
        a = agent("tier1")
        status("open", t, a)

        if category == "billing":
            # manual routing on first touch, every time, before anyone replies
            t += timedelta(minutes=2 + 10 * rng.random())
            group("billing", t, a)
            t += self.dur(2)
            a = agent("billing")
            ev("ticket_replied", t, a)  # first response comes from billing
            t += self.dur(4)
        else:
            t += self.dur(0.3, 0.4)
            ev("ticket_replied", t, a)  # first response

        if category == "technical":
            t += self.dur(1)
            if rng.random() < 0.7:
                group("tech", t, a)
                if self.trigger_from and t >= self.trigger_from:
                    ev("ticket_tag_added", t, self.trigger_bot, tag="escalated")  # automated
                else:
                    ev("ticket_tag_added", t + timedelta(minutes=1 + rng.random()), a, tag="escalated")
                fixed = self.queue_fix_from and t >= self.queue_fix_from
                t += self.dur(12 if fixed else 30)  # tech queue: the planted team-controlled bottleneck
                a = agent("tech")
                ev("ticket_note_added", t, a)
                if rng.random() < 0.15:  # ping-pong back to tier1, then escalated again
                    group("tier1", t + timedelta(minutes=5), a)
                    t += self.dur(3)
                    a1 = agent("tier1")
                    group("tech", t, a1)
                    t += self.dur(8)
                    a = agent("tech")
                if rng.random() < 0.4:
                    status("hold", t, a)  # waiting on engineering
                    t += self.dur(24)
                    status("open", t, a)
                t += self.dur(3)
        else:
            t += self.dur(0.5)

        # waiting on the customer
        if rng.random() < 0.5:
            ev("ticket_replied", t, a)
            status("pending", t, a)
            t += self.dur(18, 0.8)
            ev("ticket_replied", t, self.customer)
            status("open", t, self.customer)  # Zendesk reopens on requester reply
            t += self.dur(2)

        ev("ticket_replied", t, a)
        status("solved", t, a)
        if rng.random() < 0.04:  # customer says it is not fixed
            t += self.dur(20)
            ev("ticket_replied", t, self.customer)
            status("open", t, self.customer)
            t += self.dur(3)
            ev("ticket_replied", t, a)
            status("solved", t, a)
        status("closed", t + timedelta(days=4), self.trigger_bot)

        events = [e for e in events if e[1] <= self.end]  # the future has not happened yet
        object_id = f"{SOURCE}:{n}"
        current_group = next((e[4]["to"] for e in reversed(events) if e[0] == "ticket_group_changed"), "tier1")
        self.w.object(object_id, "support_ticket", SOURCE, f"#{n}", created, title=None, team=current_group,
                      attributes={"category": category})
        for activity, ts, actor, team, attrs in events:
            self.n_events += 1
            self.w.event(f"{SOURCE}-{self.n_events:08d}", SOURCE, activity, ts, actor, object_id,
                         team=team, attributes=attrs)
