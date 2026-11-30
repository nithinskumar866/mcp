"""BPI Challenge 2013 importer on a tiny invented XES file with the real layout."""

from __future__ import annotations

import gzip
import json
from datetime import datetime

from conftest import TENANT
from worktrace.analytics.common import Window
from worktrace.analytics.cycle_time import get_cycle_time
from worktrace.analytics.flow import find_bottlenecks
from worktrace.ingest.bpi2013 import import_bpi2013

NAMES = ["Zelda Invented", "Yorick Madeup", "Xena Fictional"]


def _event(ts, status, sub, group, who):
    return (f'<event><string key="org:group" value="{group}"/><string key="org:resource" value="{who}"/>'
            f'<string key="concept:name" value="{status}"/><string key="impact" value="Low"/>'
            f'<string key="product" value="PROD1"/><string key="lifecycle:transition" value="{sub}"/>'
            f'<date key="time:timestamp" value="{ts}"/></event>')


def _xes(tmp_path):
    traces = []
    for n in range(3):
        a, b, c = NAMES[n % 3], NAMES[(n + 1) % 3], NAMES[(n + 2) % 3]
        evs = [
            _event("2012-04-02T10:00:00+02:00", "Accepted", "In Progress", "G1", a),
            _event("2012-04-02T11:00:00+02:00", "Queued", "Awaiting Assignment", "G2", a),  # reassigned
            _event("2012-04-02T13:00:00+02:00", "Accepted", "Wait - User", "G2", b),
            _event("2012-04-03T13:00:00+02:00", "Accepted", "In Progress", "G2", b),
            _event("2012-04-03T14:00:00+02:00", "Queued", "Awaiting Assignment", "G1", c),  # bounced back
            _event("2012-04-03T15:00:00+02:00", "Completed", "In Call", "G1", c),
        ]
        traces.append(f'<trace><string key="concept:name" value="1-{n}"/>{"".join(evs)}</trace>')
    xml = ('<?xml version="1.0" encoding="UTF-8" ?><log xmlns="http://www.xes-standard.org/">'
           + "".join(traces) + "</log>")
    path = tmp_path / "bpi.xes.gz"
    with gzip.open(path, "wt", encoding="utf-8") as fh:
        fh.write(xml)
    return path


def test_import_and_analyse(con, tmp_path):
    summary = import_bpi2013(con, TENANT, _xes(tmp_path), b"k")
    assert summary == {"source": "bpi2013", "tickets": 3, "events": 3 * 8, "people": 3, "unmapped_statuses": []}
    dump = json.dumps(con.execute("SELECT * FROM events").fetchall(), default=str)
    dump += json.dumps(con.execute("SELECT * FROM actors").fetchall(), default=str)
    assert not any(n.split()[0] in dump for n in NAMES)  # first names never stored

    out = get_cycle_time(con, TENANT, Window(datetime(2012, 4, 1), datetime(2012, 5, 1)), entity="support_ticket")
    g = out["data"]["groups"][0]
    assert g["completed"] == 3  # "In Call" under Completed is done
    assert g["metrics"]["lead_time"]["p50_h"] == 29  # times converted from +02:00 to UTC consistently
    assert {s["stage"]: s["p50_h"] for s in g["stages"]}["Wait - User"] == 24
    assert out["data"]["bounced_back_ratio"] == 1.0

    fb = find_bottlenecks(con, TENANT, Window(datetime(2012, 4, 1), datetime(2012, 5, 1)), entity="support_ticket")
    assert {s["stage"]: s["category"] for s in fb["data"]["stages"]}["Wait - User"] == "waiting"
    assert fb["data"]["rework"]["top_backward_transitions"] == [{"from": "group G2", "to": "group G1", "count": 3}]
