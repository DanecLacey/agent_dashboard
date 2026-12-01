#!/usr/bin/env python3
"""
database.py - schema + connection helpers for the agent dashboard.

The DB may live on a shared filesystem (e.g. NFS) and be written to from
several hosts at once. That has two consequences that drive every choice below:

  * WAL mode is NOT safe on NFS (it needs shared memory between processes on
    the same host). We stay in the default rollback-journal mode
    (journal_mode=DELETE), which relies on fcntl() locks that NFSv3/v4 with
    working lockd handle correctly across hosts.
  * Writers will occasionally collide. Every connection gets a generous
    busy_timeout, and write helpers retry with jitter on "database is locked".
    Keep transactions short.

Usage:
    python3 database.py            # create / migrate tables
    python3 database.py --info     # show row counts
    python3 database.py --prune 30 # delete history/progress older than 30 days

Override the DB location with the DASHBOARD_DB environment variable.
"""
import argparse
import os
import random
import sqlite3
import sys
import time

DEFAULT_DB = os.path.join(os.path.dirname(os.path.abspath(__file__)), "dashboard.db")
DB_PATH = os.environ.get("DASHBOARD_DB", DEFAULT_DB)

SCHEMA = """
CREATE TABLE IF NOT EXISTS agents (
    agent_id        TEXT PRIMARY KEY,          -- unique per run: name@host:pid:ts
    name            TEXT NOT NULL,
    node            TEXT NOT NULL,             -- short hostname of the machine
    pid             INTEGER,
    pbs_jobid       TEXT,                      -- set if the agent runs inside a PBS job
    skills          TEXT,                      -- comma-separated, for future routing
    status          TEXT NOT NULL DEFAULT 'initializing',  -- initializing|running|idle|waiting|awaiting_input|completed|failed|stopped
    current_task    TEXT,
    started_at      REAL NOT NULL,             -- unix epoch seconds
    last_heartbeat  REAL NOT NULL,
    ended_at        REAL,
    tmux_session    TEXT,                        -- 'sess:win' if run inside tmux (auto-discovered rows)
    custom_name     TEXT,                        -- display name set via identify; survives scanner upserts
    parent_pid      INTEGER                      -- pid of the spawning claude session, for subagent trees
);
CREATE INDEX IF NOT EXISTS idx_agents_heartbeat ON agents(last_heartbeat);

CREATE TABLE IF NOT EXISTS progress (
    task_id     INTEGER PRIMARY KEY AUTOINCREMENT,
    agent_id    TEXT NOT NULL,
    agent_name  TEXT NOT NULL,
    task_name   TEXT NOT NULL,
    topic       TEXT,                          -- free-form grouping, e.g. "FUN3D", "parsing"
    percent     REAL NOT NULL DEFAULT 0,       -- 0..100
    done_units  REAL,                          -- optional: units completed
    total_units REAL,                          -- optional: total units
    status      TEXT NOT NULL DEFAULT 'active',  -- active|completed|failed|cancelled
    message     TEXT,
    started_at  REAL NOT NULL,
    updated_at  REAL NOT NULL,
    finished_at REAL
);
CREATE INDEX IF NOT EXISTS idx_progress_status ON progress(status, updated_at);
CREATE INDEX IF NOT EXISTS idx_progress_agent  ON progress(agent_id);

CREATE TABLE IF NOT EXISTS history (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    ts          REAL NOT NULL,
    agent_id    TEXT,
    agent_name  TEXT,
    node        TEXT,
    event       TEXT NOT NULL,                 -- agent_start|agent_end|task_start|task_complete|task_failed|info|warning|error
    task_name   TEXT,
    topic       TEXT,
    message     TEXT,
    duration_s  REAL                           -- for task_complete / agent_end
);
CREATE INDEX IF NOT EXISTS idx_history_ts    ON history(ts);
CREATE INDEX IF NOT EXISTS idx_history_event ON history(event);

CREATE TABLE IF NOT EXISTS achievements (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    ts           REAL NOT NULL,
    agent_id     TEXT,
    agent_name   TEXT,
    title        TEXT NOT NULL,
    description  TEXT,
    category     TEXT NOT NULL DEFAULT 'milestone',  -- milestone|complex_task|efficiency_record|fun
    metric_name  TEXT,                               -- for records, e.g. "files_per_sec"
    metric_value REAL
);
CREATE INDEX IF NOT EXISTS idx_ach_ts ON achievements(ts);

CREATE TABLE IF NOT EXISTS messages (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    ts          REAL NOT NULL,
    sender      TEXT NOT NULL,                 -- agent name or "human"
    agent_id    TEXT,
    channel     TEXT NOT NULL DEFAULT 'general',
    body        TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_msg_channel ON messages(channel, id);

CREATE TABLE IF NOT EXISTS pings (
    ping_id         INTEGER PRIMARY KEY AUTOINCREMENT,
    agent_id        TEXT NOT NULL,
    requested_at    REAL NOT NULL,
    responded_at    REAL,
    response_status TEXT,
    response_task   TEXT,
    timeout_s       REAL NOT NULL DEFAULT 60
);
CREATE INDEX IF NOT EXISTS idx_pings_agent ON pings(agent_id, requested_at);
"""

# One-time status-vocabulary migration: (old, new) applied only if old rows exist.
STATUS_MIGRATION = (
    ("starting", "initializing"),
    ("input", "awaiting_input"),
    ("finished", "completed"),
    ("crashed", "failed"),
)


def migrate_statuses(db_path=None):
    """Rename legacy status values to the canonical vocabulary. Idempotent."""
    conn = connect(db_path)
    try:
        conn.execute("BEGIN IMMEDIATE")
        for old, new in STATUS_MIGRATION:
            conn.execute("UPDATE agents SET status=? WHERE status=?", (new, old))
        conn.execute("COMMIT")
    finally:
        conn.close()


def connect(db_path=None, timeout=30.0):
    """Open a connection tuned for multi-host access over NFS."""
    path = db_path or DB_PATH
    conn = sqlite3.connect(path, timeout=timeout, isolation_level=None)  # autocommit; we BEGIN explicitly
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=DELETE")   # never WAL on NFS
    conn.execute("PRAGMA synchronous=FULL")
    conn.execute(f"PRAGMA busy_timeout={int(timeout * 1000)}")
    return conn


def execute_write(sql, params=(), db_path=None, retries=8, conn=None):
    """Run one write statement with retry/backoff on lock contention.

    Returns cursor.lastrowid. Pass an open `conn` to reuse it.
    """
    delay = 0.05
    for attempt in range(retries):
        own = conn is None
        c = connect(db_path) if own else conn
        try:
            c.execute("BEGIN IMMEDIATE")
            cur = c.execute(sql, params)
            c.execute("COMMIT")
            return cur.lastrowid
        except sqlite3.OperationalError as e:
            try:
                c.execute("ROLLBACK")
            except sqlite3.Error:
                pass
            msg = str(e).lower()
            if ("locked" in msg or "busy" in msg) and attempt < retries - 1:
                time.sleep(delay + random.uniform(0, delay))
                delay = min(delay * 2, 2.0)
                continue
            raise
        finally:
            if own:
                c.close()


def init_db(db_path=None):
    path = db_path or DB_PATH
    os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
    existed = os.path.exists(path)
    conn = connect(path)
    try:
        conn.executescript(SCHEMA)
    finally:
        conn.close()
    if not existed:
        # Machines may be shared; keep other users out of your agents' logs.
        os.chmod(path, 0o600)
    migrate_statuses(db_path)
    return path


def request_ping(agent_id, timeout_s=60, db_path=None):
    """Record a dashboard-initiated ping; the agent answers on its next heartbeat."""
    return execute_write(
        "INSERT INTO pings (agent_id, requested_at, timeout_s) VALUES (?,?,?)",
        (agent_id, time.time(), timeout_s), db_path)


def respond_to_pings(agent_id, now=None, db_path=None):
    """Answer every pending ping for this agent.

    The response records the agent's status/current_task as they stand in the
    agents table right now (kept fresh by the agent's own heartbeats), so a
    stale claim is impossible. Returns the number answered.
    """
    now = time.time() if now is None else now
    conn = connect(db_path)
    try:
        conn.execute("BEGIN IMMEDIATE")
        pending = conn.execute(
            "SELECT ping_id FROM pings WHERE agent_id=? AND responded_at IS NULL", (agent_id,)).fetchall()
        if pending:
            agent = conn.execute(
                "SELECT status, current_task FROM agents WHERE agent_id=?", (agent_id,)).fetchone()
            conn.execute(
                "UPDATE pings SET responded_at=?, response_status=?, response_task=? "
                "WHERE agent_id=? AND responded_at IS NULL",
                (now, agent["status"] if agent else None,
                 agent["current_task"] if agent else None, agent_id))
        conn.execute("COMMIT")
        return len(pending)
    finally:
        conn.close()


def info(db_path=None):
    conn = connect(db_path)
    try:
        for t in ("agents", "progress", "history", "achievements", "messages", "pings"):
            n = conn.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0]
            print(f"  {t:<13} {n:>8} rows")
    finally:
        conn.close()


def prune(days, db_path=None):
    cutoff = time.time() - days * 86400
    conn = connect(db_path)
    try:
        conn.execute("BEGIN IMMEDIATE")
        h = conn.execute("DELETE FROM history WHERE ts < ?", (cutoff,)).rowcount
        p = conn.execute("DELETE FROM progress WHERE status != 'active' AND updated_at < ?", (cutoff,)).rowcount
        a = conn.execute("DELETE FROM agents WHERE last_heartbeat < ?", (cutoff,)).rowcount
        m = conn.execute("DELETE FROM messages WHERE ts < ?", (cutoff,)).rowcount
        pings = conn.execute(
            "DELETE FROM pings WHERE requested_at < ? OR (responded_at IS NOT NULL AND responded_at < ?)",
            (cutoff, cutoff)).rowcount
        conn.execute("COMMIT")
        conn.execute("VACUUM")
    finally:
        conn.close()
    print(f"Pruned: {h} history, {p} progress, {a} agents, {m} messages, {pings} pings "
          f"(achievements kept)")


if __name__ == "__main__":
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--db", default=None, help=f"database path (default: {DB_PATH})")
    ap.add_argument("--info", action="store_true", help="print row counts")
    ap.add_argument("--prune", type=float, metavar="DAYS", help="delete old history/progress/agents/messages")
    args = ap.parse_args()

    path = init_db(args.db)
    print(f"Database ready: {path}")
    if args.prune:
        prune(args.prune, args.db)
    if args.info or args.prune:
        info(args.db)
    sys.exit(0)
