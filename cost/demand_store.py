"""Data acquisition for demand forecasting: store every round's inputs and decisions.

The routing algorithm (routing.py) is reactive: it decides on what arrives. To forecast demand later we
need history, so after each round we store what the algorithm received and what it decided, in SQLite.

Metadata only: request sizes and labels, never the prompt or the answer (same line as B7).

    from inferentienet.demand_store import connect, record_completion, run_and_record
    out = run_and_record(inp)          # 1. router: route one round and store it
    con = connect()                    # 2. gateway/site: when a request is done, store how it ran
    record_completion(con, "r1", site="gem-shared", status="completed", dispatched_at=...,
                      started_at=..., finished_at=..., tokens_in=4000, tokens_out=812, work_s=17.1)

Tables (one row per round / request / site / org):
    rounds       when, rules version, network up, emergency mode, the full input as JSON (for replay)
    requests     the demand as asked (classified) + what happened to it (outcome, site, cost)
    site_states  each site's state before and after the round, and its capacity this slot
    budgets      external budget per org before and after
    own_queues   each org's own queue at the start of the round
    executions   how each request actually ran: left for the site, started, finished, real tokens, GPU work
Views:
    request_lifecycle one row per request: arrival -> decision -> left -> started -> finished, with
                      waiting time, processing time, total time, estimated vs real output tokens
    demand_per_slot   NEW demand per 15-minute slot per org / tier / data class / model class
    unmet_per_slot    requests that did not run (wait, moved_to_batch, alert, refused) per slot

Times are epoch seconds (UTC). A request is identified by (request_id, arrival_time): the arrival time is
kept when a request is carried over, so the pair stays the same for the request's whole life.
"""

from __future__ import annotations

import copy
import dataclasses
import json
import sqlite3
import time
from datetime import datetime, timezone
from pathlib import Path

from . import routing
from .model import World, load_world

DB_PATH = Path("demand_history.db")
REQUEST_FIELDS = {f.name for f in dataclasses.fields(routing.Request)}  # nothing else is ever stored
STATUSES = ("completed", "failed", "refused", "cancelled")

SCHEMA = """
CREATE TABLE IF NOT EXISTS rounds (
    round_id          INTEGER PRIMARY KEY AUTOINCREMENT,
    now               REAL    NOT NULL UNIQUE,  -- epoch s, start of the round
    slot_start_utc    TEXT    NOT NULL,         -- ISO time, 15-minute slot
    hour_utc          REAL    NOT NULL,         -- the hour the algorithm used
    weekday           INTEGER NOT NULL,         -- 0 = Monday
    rules_version     TEXT,
    network_up        INTEGER NOT NULL,
    emergency_active  INTEGER NOT NULL,
    input_json        TEXT    NOT NULL          -- everything the algorithm received
);

CREATE TABLE IF NOT EXISTS requests (
    round_id            INTEGER NOT NULL REFERENCES rounds(round_id) ON DELETE CASCADE,
    request_id          TEXT    NOT NULL,
    is_new              INTEGER NOT NULL,  -- 1 = arrived this slot; 0 = carried over (do not count twice)
    org                 TEXT    NOT NULL,
    task                TEXT    NOT NULL,
    use_case            TEXT,
    session_id          TEXT,
    data_class_given    TEXT,              -- as sent
    tier_asked          TEXT,              -- as sent
    tokens_in           INTEGER NOT NULL,
    max_tokens          INTEGER,
    arrival_time        REAL    NOT NULL,
    -- demand as classified (step 1), before any downsizing or deferring
    data_class          TEXT    NOT NULL,
    tier                TEXT    NOT NULL,
    data_group          TEXT    NOT NULL,  -- must_stay | gov_only | outside_ok
    model_class         TEXT    NOT NULL,
    tokens_out_est      INTEGER NOT NULL,
    work_s              REAL    NOT NULL,  -- reference GPU-seconds
    deadline_at         REAL    NOT NULL,
    -- what the algorithm decided
    outcome             TEXT    NOT NULL,
    site                TEXT,
    model               TEXT,
    model_class_served  TEXT,
    smaller_model       INTEGER NOT NULL,
    tier_served         TEXT,
    work_s_served       REAL,
    cost_eur            REAL,
    PRIMARY KEY (round_id, request_id)
);

CREATE TABLE IF NOT EXISTS site_states (
    round_id            INTEGER NOT NULL REFERENCES rounds(round_id) ON DELETE CASCADE,
    site_id             TEXT    NOT NULL,
    kind                TEXT,
    owner               TEXT,
    capacity_s          REAL,              -- this slot's capacity (reference GPU-seconds)
    utilisation         REAL,
    accepting           INTEGER,
    capacity_share      REAL,
    wait_s_json         TEXT,
    guest_by_org_json   TEXT,
    utilisation_after   REAL,
    guest_s_after       REAL,
    critical_lane_after REAL,
    PRIMARY KEY (round_id, site_id)
);

CREATE TABLE IF NOT EXISTS budgets (
    round_id       INTEGER NOT NULL REFERENCES rounds(round_id) ON DELETE CASCADE,
    org            TEXT    NOT NULL,
    budget_before  REAL,
    budget_after   REAL,
    PRIMARY KEY (round_id, org)
);

CREATE TABLE IF NOT EXISTS own_queues (
    round_id  INTEGER NOT NULL REFERENCES rounds(round_id) ON DELETE CASCADE,
    org       TEXT    NOT NULL,
    priority  REAL    NOT NULL,
    work_s    REAL    NOT NULL,
    PRIMARY KEY (round_id, org, priority)
);

CREATE TABLE IF NOT EXISTS executions (
    request_id      TEXT    NOT NULL,
    arrival_time    REAL    NOT NULL,  -- with request_id: the request
    site            TEXT    NOT NULL,  -- where it really ran (can be a backup site, G1)
    model           TEXT,
    status          TEXT    NOT NULL CHECK (status IN ('completed', 'failed', 'refused', 'cancelled')),
    dispatched_at   REAL,              -- left the router / queue, sent to the site
    started_at      REAL,              -- the site started processing
    finished_at     REAL,              -- output delivered
    tokens_in       INTEGER,           -- input tokens as the site counted them
    tokens_out      INTEGER,           -- output tokens really produced
    work_s          REAL,              -- GPU-seconds the provider measured (the bill uses this)
    reason          TEXT,              -- short code if failed/refused, e.g. 'A1 partner limit'; never content
    recorded_at     REAL    NOT NULL,
    PRIMARY KEY (request_id, arrival_time)
);

CREATE INDEX IF NOT EXISTS requests_org ON requests(org, tier);
CREATE INDEX IF NOT EXISTS requests_id ON requests(request_id, arrival_time);

CREATE VIEW IF NOT EXISTS demand_per_slot AS
SELECT r.slot_start_utc, r.hour_utc, r.weekday,
       q.org, q.tier, q.data_class, q.model_class,
       COUNT(*)            AS n_requests,
       SUM(q.tokens_in)      AS tokens_in,
       SUM(q.tokens_out_est) AS tokens_out_est,
       SUM(q.work_s)         AS work_s
FROM requests q JOIN rounds r USING (round_id)
WHERE q.is_new = 1
GROUP BY r.round_id, q.org, q.tier, q.data_class, q.model_class;

CREATE VIEW IF NOT EXISTS unmet_per_slot AS
SELECT r.slot_start_utc, q.org, q.tier, q.outcome,
       COUNT(*) AS n_requests, SUM(q.work_s) AS work_s
FROM requests q JOIN rounds r USING (round_id)
WHERE q.outcome IN ('wait', 'moved_to_batch', 'alert', 'refused')
GROUP BY r.round_id, q.org, q.tier, q.outcome;

CREATE VIEW IF NOT EXISTS request_lifecycle AS
WITH seen AS (
    SELECT q.request_id, q.arrival_time,
           COUNT(*)    AS rounds_seen,
           MAX(r.now)  AS last_round,
           MAX(CASE WHEN q.outcome IN ('local', 'government', 'outside') THEN r.now END) AS decided_at
    FROM requests q JOIN rounds r USING (round_id)
    GROUP BY q.request_id, q.arrival_time
)
SELECT s.request_id,
       q.org, q.task, q.data_class, q.tier, q.model_class,
       s.arrival_time,
       datetime(s.arrival_time, 'unixepoch')  AS arrival_utc,
       s.rounds_seen,
       q.outcome                              AS last_outcome,
       s.decided_at,
       q.site                                 AS planned_site,
       e.site                                 AS ran_at,
       e.model, e.status,
       e.dispatched_at,                       -- left
       e.started_at,
       e.finished_at,                         -- output time
       datetime(e.finished_at, 'unixepoch')   AS finished_utc,
       e.started_at  - s.arrival_time         AS wait_s,
       e.finished_at - e.started_at           AS processing_s,
       e.finished_at - s.arrival_time         AS total_s,
       q.tokens_in                            AS tokens_in_sent,
       e.tokens_in                            AS tokens_in_measured,
       q.tokens_out_est,
       e.tokens_out,
       q.work_s                               AS work_s_est,
       e.work_s                               AS work_s_measured,
       q.cost_eur                             AS cost_eur_est,
       e.reason
FROM seen s
JOIN rounds lr ON lr.now = s.last_round
JOIN requests q ON q.round_id = lr.round_id AND q.request_id = s.request_id AND q.arrival_time = s.arrival_time
LEFT JOIN executions e ON e.request_id = s.request_id AND e.arrival_time = s.arrival_time;
"""


def connect(path: Path | str = DB_PATH) -> sqlite3.Connection:
    con = sqlite3.connect(path)
    con.execute("PRAGMA foreign_keys = ON")
    con.executescript(SCHEMA)
    return con


def record_round(con: sqlite3.Connection, inp: dict, out: dict, world: World, rules: dict) -> int:
    """Store one round. Recording the same round (same 'now') again replaces it. Returns round_id.

    inp must be the input as it was BEFORE the round: run_round changes some of its dicts in place
    (guest_by_org), so route a deep copy, as run_and_record does.
    """
    now = float(inp["now"])
    probe = routing.Round(world, rules, now, {}, {}, {})  # only for classify() and the hour
    when = datetime.fromtimestamp(now - now % routing.SLOT_S, tz=timezone.utc)
    emergency = inp.get("emergency_mode") or {}
    decisions = {d["id"]: d for d in out["decisions"]}

    with con:  # one transaction: a round is stored completely or not at all
        con.execute("DELETE FROM rounds WHERE now = ?", (now,))
        round_id = con.execute(
            "INSERT INTO rounds (now, slot_start_utc, hour_utc, weekday, rules_version, network_up,"
            " emergency_active, input_json) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (
                now,
                when.isoformat(),
                probe.hour,
                when.weekday(),
                rules.get("version"),
                int(inp.get("network_up", inp.get("broker1_up", True))),
                int(bool(emergency.get("active"))),
                json.dumps(_clean(inp), sort_keys=True),
            ),
        ).lastrowid

        for q in inp["requests"]:
            req = routing.Request(**{k: v for k, v in q.items() if not k.startswith("_")})
            c = routing.classify(probe, req)
            d = decisions[req.id]
            con.execute(
                "INSERT INTO requests VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?,"
                " ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    round_id,
                    req.id,
                    int(c["arrival"] > now - routing.SLOT_S),
                    req.org,
                    req.task,
                    req.use_case,
                    req.session_id,
                    req.data_class,
                    req.tier,
                    req.tokens_in,
                    req.max_tokens,
                    c["arrival"],
                    c["data_class"],
                    c["tier"],
                    c["group"],
                    c["model_class"],
                    c["tokens_out"],
                    c["work"],
                    c["deadline_at"],
                    d["outcome"],
                    d["site"],
                    d["model"],
                    d["model_class"],
                    int(d["smaller_model"]),
                    d["tier"],
                    d["work_s"],
                    d["cost_eur"],
                ),
            )

        for sid, site in world.network.sites.items():
            before = inp["sites"].get(sid, {})
            after = out["sites_after"][sid]
            con.execute(
                "INSERT INTO site_states VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    round_id,
                    sid,
                    site.kind,
                    site.owner,
                    site.rate(probe.hour) * routing.SLOT_S * before.get("capacity_share", 1.0),
                    before.get("utilisation", 0.0),
                    int(before.get("accepting", True)),
                    before.get("capacity_share", 1.0),
                    json.dumps(before.get("wait_s", {})),
                    json.dumps(before.get("guest_by_org", {})),
                    after["utilisation"],
                    after["guest_s"],
                    after["critical_lane_s"],
                ),
            )

        b_in, b_out = inp.get("budget_left_eur", {}), out["budget_left_eur"]
        for org in sorted(set(b_in) | set(b_out)):
            con.execute(
                "INSERT INTO budgets VALUES (?, ?, ?, ?)", (round_id, org, b_in.get(org), b_out.get(org))
            )

        for org, queue in (inp.get("own_queue_s") or {}).items():
            for prio, w in queue.items():
                con.execute("INSERT INTO own_queues VALUES (?, ?, ?, ?)", (round_id, org, float(prio), w))
    return round_id


def _clean(inp: dict) -> dict:
    """The input as stored: requests keep only the known fields, so no text can slip in via extra keys."""
    reqs = [{k: v for k, v in q.items() if k in REQUEST_FIELDS} for q in inp.get("requests", [])]
    return {k: v for k, v in inp.items() if not k.startswith("_")} | {"requests": reqs}


def record_completion(
    con: sqlite3.Connection,
    request_id: str,
    *,
    site: str,
    status: str,
    dispatched_at: float | None = None,
    started_at: float | None = None,
    finished_at: float | None = None,
    tokens_in: int | None = None,
    tokens_out: int | None = None,
    work_s: float | None = None,
    model: str | None = None,
    reason: str | None = None,
    arrival_time: float | None = None,
    recorded_at: float | None = None,
) -> None:
    """Store how a request really ran (called by the gateway or the site when it is done).

    Only numbers, times and short codes: there is no parameter for the prompt or the answer. Recording
    the same request again replaces the earlier record. arrival_time may be left out: then the request's
    latest stored round is used.
    """
    if status not in STATUSES:
        raise ValueError(f"status must be one of {STATUSES}")
    if arrival_time is None:
        row = con.execute(
            "SELECT q.arrival_time FROM requests q JOIN rounds r USING (round_id)"
            " WHERE q.request_id = ? ORDER BY r.now DESC LIMIT 1",
            (request_id,),
        ).fetchone()
        if row is None:
            raise ValueError(f"request {request_id} was never routed")
        arrival_time = row[0]
    elif not con.execute(
        "SELECT 1 FROM requests WHERE request_id = ? AND arrival_time = ?", (request_id, arrival_time)
    ).fetchone():
        raise ValueError(f"request {request_id} arriving at {arrival_time} was never routed")
    times = [t for t in (arrival_time, dispatched_at, started_at, finished_at) if t is not None]
    if times != sorted(times):
        raise ValueError("times must run arrival <= dispatched <= started <= finished")
    if any(v is not None and v < 0 for v in (tokens_in, tokens_out, work_s)):
        raise ValueError("tokens and work cannot be negative")
    if reason is not None and len(reason) > 80:
        raise ValueError("reason is a short code, not a message")
    with con:
        con.execute(
            "INSERT OR REPLACE INTO executions VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                request_id,
                arrival_time,
                site,
                model,
                status,
                dispatched_at,
                started_at,
                finished_at,
                tokens_in,
                tokens_out,
                work_s,
                reason,
                recorded_at if recorded_at is not None else time.time(),
            ),
        )


def run_and_record(
    inp: dict, db_path: Path | str = DB_PATH, world: World | None = None, rules: dict | None = None
) -> dict:
    """Route one round with routing.run_round and store it. Returns the round's output unchanged."""
    world, rules = world or load_world(), rules or routing.load_rules()
    out = routing.run_round(copy.deepcopy(inp), world, rules)  # keep inp as received
    con = connect(db_path)
    try:
        record_round(con, inp, out, world, rules)
    finally:
        con.close()
    return out
