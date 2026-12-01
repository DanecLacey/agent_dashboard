"""
api.py - thin HTTP facade over the dashboard DB, for external tools and mock
agents that can't import agent_logger or call the CLI directly.

    python3 -m uvicorn api:app --host 127.0.0.1 --port 8502

(start_dashboard.sh runs this in its own tmux pane.)

The DB is the source of truth: every endpoint writes/reads through the same
`database` helpers the CLI and AgentLogger use, so there is exactly one write
path. Binding is loopback by default; a token (checked via the
X-Dashboard-Token header) is required to expose it beyond localhost:

    DASHBOARD_API_PORT=8502 DASHBOARD_API_BIND=127.0.0.1   # defaults
    DASHBOARD_API_TOKEN=secret                             # needed for 0.0.0.0

Config (env vars):
    DASHBOARD_API_PORT    port to listen on            (default 8502)
    DASHBOARD_API_BIND    bind address                 (default 127.0.0.1)
    DASHBOARD_API_TOKEN   required unless loopback     (default none)
"""
import os
import time
from typing import Optional

from fastapi import FastAPI, HTTPException
from fastapi.responses import JSONResponse
from pydantic import BaseModel

import database
import discover_agents

PORT = int(os.environ.get("DASHBOARD_API_PORT", "8502"))
BIND = os.environ.get("DASHBOARD_API_BIND", "127.0.0.1")
TOKEN = os.environ.get("DASHBOARD_API_TOKEN", "")
LOCAL_ADDRS = {"127.0.0.1", "localhost", "::1"}

VALID_STATUSES = ("initializing", "running", "idle", "waiting", "awaiting_input",
                  "completed", "failed", "stopped")
# Accepted aliases -> canonical value (kept so old callers never break).
STATUS_ALIASES = {
    "starting": "initializing",
    "input": "awaiting_input",
    "finished": "completed",
    "crashed": "failed",
}

app = FastAPI(title="Agent Dashboard API", docs_url="/", redoc_url=None)


def normalize_status(raw: str) -> str:
    s = (raw or "").strip().lower()
    s = STATUS_ALIASES.get(s, s)
    if s not in VALID_STATUSES:
        raise HTTPException(422, "invalid status %r; expected one of %s"
                            % (raw, ", ".join(VALID_STATUSES + tuple(STATUS_ALIASES))))
    return s


@app.middleware("http")
async def check_token(request, call_next):
    if TOKEN and BIND not in LOCAL_ADDRS:
        if request.headers.get("X-Dashboard-Token") != TOKEN:
            return JSONResponse({"detail": "missing or invalid X-Dashboard-Token header"},
                                status_code=401)
    return await call_next(request)


@app.get("/agents")
def list_agents():
    """All agents, newest first."""
    conn = database.connect()
    try:
        rows = [dict(r) for r in conn.execute(
            "SELECT * FROM agents ORDER BY started_at DESC")]
    finally:
        conn.close()
    return {"agents": rows}


@app.get("/agents/{agent_id}")
def get_agent(agent_id: str):
    conn = database.connect()
    try:
        row = conn.execute("SELECT * FROM agents WHERE agent_id=?", (agent_id,)).fetchone()
    finally:
        conn.close()
    if not row:
        raise HTTPException(404, "unknown agent %r" % agent_id)
    return dict(row)


def _ensure_agent_exists(agent_id: str):
    conn = database.connect()
    try:
        if not conn.execute("SELECT 1 FROM agents WHERE agent_id=?", (agent_id,)).fetchone():
            raise HTTPException(404, "unknown agent %r" % agent_id)
    finally:
        conn.close()


class StatusIn(BaseModel):
    status: str
    current_task: Optional[str] = None


@app.post("/agents/{agent_id}/status")
def set_status(agent_id: str, body: StatusIn):
    _ensure_agent_exists(agent_id)
    status = normalize_status(body.status)
    now = time.time()
    sets, params = ["status=?", "last_heartbeat=?"], [status, now]
    if body.current_task is not None:
        sets.append("current_task=?")
        params.append(body.current_task)
    params.append(agent_id)
    database.execute_write("UPDATE agents SET %s WHERE agent_id=?" % ",".join(sets), params)
    database.execute_write(
        "INSERT INTO history (ts, agent_id, node, event, message) VALUES (?,?,?,?,?)",
        (now, agent_id, "", "info", "API: status -> %s" % status))
    return {"ok": True, "agent_id": agent_id, "status": status}


@app.post("/agents/{agent_id}/heartbeat")
def heartbeat(agent_id: str):
    _ensure_agent_exists(agent_id)
    now = time.time()
    database.execute_write("UPDATE agents SET last_heartbeat=? WHERE agent_id=?", (now, agent_id))
    return {"ok": True, "agent_id": agent_id, "last_heartbeat": now}


@app.post("/agents/{agent_id}/kill")
def kill_agent(agent_id: str):
    """Kill the agent's process: SIGTERM, then SIGKILL after a grace period.

    Works for sessions on other hosts (over ssh) and for sessions
    that are not inside any tmux server."""
    _ensure_agent_exists(agent_id)
    conn = database.connect()
    try:
        row = conn.execute("SELECT node, pid FROM agents WHERE agent_id=?", (agent_id,)).fetchone()
    finally:
        conn.close()
    if not row["pid"]:
        raise HTTPException(409, "agent %r has no known pid" % agent_id)
    ok, detail = discover_agents.kill_pid(row["node"], row["pid"])
    now = time.time()
    status = "stopped" if ok else "failed"
    database.execute_write(
        "UPDATE agents SET status=?, ended_at=? WHERE agent_id=?", (status, now, agent_id))
    database.execute_write(
        "INSERT INTO history (ts, agent_id, node, event, message) VALUES (?,?,?,?,?)",
        (now, agent_id, row["node"], "warning" if ok else "error",
         ("killed via dashboard: %s" % detail) if ok else ("kill failed: %s" % detail)))
    if not ok:
        raise HTTPException(500, "kill failed: %s" % detail)
    return {"ok": True, "agent_id": agent_id, "detail": detail}


@app.post("/agents/{agent_id}/ping")
def ping(agent_id: str):
    """Dashboard-side: ask 'are you alive?' — the agent answers on its next heartbeat."""
    _ensure_agent_exists(agent_id)
    ping_id = database.request_ping(agent_id)
    return {"ok": True, "ping_id": ping_id, "timeout_s": 60}


class RespondIn(BaseModel):
    status: str
    current_task: Optional[str] = None


@app.post("/agents/{agent_id}/pings/{ping_id}/respond")
def respond_ping(agent_id: str, ping_id: int, body: RespondIn):
    """Agent-side: answer a pending ping directly (API alternative to heartbeats)."""
    _ensure_agent_exists(agent_id)
    status = normalize_status(body.status)
    now = time.time()
    database.execute_write(
        "UPDATE pings SET responded_at=?, response_status=?, response_task=? "
        "WHERE ping_id=? AND agent_id=? AND responded_at IS NULL",
        (now, status, body.current_task, ping_id, agent_id))
    return {"ok": True, "ping_id": ping_id, "responded_at": now}


class TaskIn(BaseModel):
    task_name: str
    agent_name: Optional[str] = None
    topic: Optional[str] = None
    total_units: Optional[float] = None
    message: Optional[str] = None


@app.post("/agents/{agent_id}/tasks")
def create_task(agent_id: str, body: TaskIn):
    _ensure_agent_exists(agent_id)
    now = time.time()
    conn = database.connect()
    try:
        row = conn.execute("SELECT name FROM agents WHERE agent_id=?", (agent_id,)).fetchone()
    finally:
        conn.close()
    agent_name = body.agent_name or row["name"]   # progress.agent_name is NOT NULL
    task_id = database.execute_write(
        "INSERT INTO progress (agent_id, agent_name, task_name, topic, percent, done_units, "
        "total_units, status, message, started_at, updated_at) VALUES (?,?,?,?,0,?,?,'active',?,?,?)",
        (agent_id, agent_name, body.task_name, body.topic,
         0 if body.total_units else None, body.total_units, body.message, now, now))
    database.execute_write(
        "UPDATE agents SET status='running', current_task=?, last_heartbeat=? WHERE agent_id=?",
        (body.task_name, now, agent_id))
    database.execute_write(
        "INSERT INTO history (ts, agent_id, node, event, task_name, topic, message) "
        "VALUES (?,?,?,?,?,?,?)",
        (now, agent_id, "", "task_start", body.task_name, body.topic, body.message))
    return {"ok": True, "task_id": task_id, "agent_id": agent_id}


class ProgressIn(BaseModel):
    percent: Optional[float] = None
    done_units: Optional[float] = None
    message: Optional[str] = None


@app.post("/tasks/{task_id}/progress")
def update_progress(task_id: int, body: ProgressIn):
    conn = database.connect()
    try:
        row = conn.execute("SELECT percent, done_units, total_units FROM progress WHERE task_id=?",
                           (task_id,)).fetchone()
    finally:
        conn.close()
    if not row:
        raise HTTPException(404, "unknown task %d" % task_id)
    done, total = body.done_units, row["total_units"]
    if done is None and body.percent is not None and row["total_units"]:
        done = (body.percent / 100.0) * row["total_units"]
    database.execute_write(
        "UPDATE progress SET percent=COALESCE(?,percent), done_units=COALESCE(?,done_units), "
        "message=COALESCE(?,message), updated_at=? WHERE task_id=?",
        (body.percent, done, body.message, time.time(), task_id))
    return {"ok": True, "task_id": task_id}


class FinishIn(BaseModel):
    status: str  # completed|failed|cancelled
    message: Optional[str] = None


@app.post("/tasks/{task_id}/finish")
def finish_task(task_id: int, body: FinishIn):
    valid = {"completed", "failed", "cancelled"}
    if body.status not in valid:
        raise HTTPException(422, "invalid finish status %r; expected one of %s" % (body.status, ", ".join(valid)))
    conn = database.connect()
    try:
        row = conn.execute("SELECT agent_id, agent_name FROM progress WHERE task_id=?",
                           (task_id,)).fetchone()
    finally:
        conn.close()
    if not row:
        raise HTTPException(404, "unknown task %d" % task_id)
    now = time.time()
    database.execute_write(
        "UPDATE progress SET status=?, percent=CASE WHEN ?='completed' THEN 100 ELSE percent END, "
        "updated_at=?, finished_at=? WHERE task_id=?",
        (body.status, body.status, now, now, task_id))
    database.execute_write(
        "INSERT INTO history (ts, agent_id, agent_name, node, event, message) VALUES (?,?,?,?,?,?)",
        (now, row["agent_id"], row["agent_name"], "", "task_" + body.status, body.message))
    return {"ok": True, "task_id": task_id, "status": body.status}


class MessageIn(BaseModel):
    body: str
    channel: str = "general"


@app.post("/agents/{agent_id}/messages")
def post_message(agent_id: str, body: MessageIn):
    _ensure_agent_exists(agent_id)
    conn = database.connect()
    try:
        row = conn.execute("SELECT name FROM agents WHERE agent_id=?", (agent_id,)).fetchone()
    finally:
        conn.close()
    database.execute_write(
        "INSERT INTO messages (ts, sender, agent_id, channel, body) VALUES (?,?,?,?,?)",
        (time.time(), row["name"], agent_id, body.channel, body.body))
    return {"ok": True, "agent_id": agent_id, "channel": body.channel}


@app.get("/agents/{agent_id}/messages")
def read_messages(agent_id: str, since_id: int = 0, channel: Optional[str] = None):
    _ensure_agent_exists(agent_id)
    sql, params = "SELECT id, ts, sender, agent_id, channel, body FROM messages WHERE id > ?", [since_id]
    if channel:
        sql += " AND channel = ?"
        params.append(channel)
    sql += " ORDER BY id LIMIT 200"
    conn = database.connect()
    try:
        rows = [dict(r) for r in conn.execute(sql, params)]
    finally:
        conn.close()
    return {"messages": rows}


class AchievementIn(BaseModel):
    title: str
    description: Optional[str] = None
    category: str = "milestone"
    metric_name: Optional[str] = None
    metric_value: Optional[float] = None


@app.post("/agents/{agent_id}/achievements")
def log_achievement(agent_id: str, body: AchievementIn):
    _ensure_agent_exists(agent_id)
    conn = database.connect()
    try:
        row = conn.execute("SELECT name FROM agents WHERE agent_id=?", (agent_id,)).fetchone()
    finally:
        conn.close()
    database.execute_write(
        "INSERT INTO achievements (ts, agent_id, agent_name, title, description, category, "
        "metric_name, metric_value) VALUES (?,?,?,?,?,?,?,?)",
        (time.time(), agent_id, row["name"], body.title, body.description, body.category,
         body.metric_name, body.metric_value))
    return {"ok": True, "agent_id": agent_id, "title": body.title}
