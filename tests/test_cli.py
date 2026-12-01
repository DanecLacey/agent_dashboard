"""CLI state transitions (run dashboard_log.py as a subprocess, like real agents)."""
import os
import subprocess
import sys
from pathlib import Path

import database

CLI = str(Path(database.__file__).parent / "dashboard_log.py")


def run_cli(*args, cwd="/tmp"):
    env = dict(os.environ)
    env["DASHBOARD_DB"] = os.environ["DASHBOARD_DB"]
    return subprocess.run([sys.executable, CLI, *args], capture_output=True,
                          text=True, env=env, cwd=cwd, timeout=60)


def rows(sql, params=()):
    conn = database.connect()
    try:
        return [dict(r) for r in conn.execute(sql, params)]
    finally:
        conn.close()


def test_status_command_persists():
    run_cli("status", "running", "parsing logs")
    agent = rows("SELECT * FROM agents")[0]
    assert agent["status"] == "running"
    assert agent["current_task"] == "parsing logs"


def test_legacy_status_aliases_map_to_new_vocabulary():
    run_cli("status", "input")
    assert rows("SELECT status FROM agents")[0]["status"] == "awaiting_input"
    run_cli("status", "starting")
    assert rows("SELECT status FROM agents")[0]["status"] == "initializing"
    run_cli("status", "waiting")
    assert rows("SELECT status FROM agents")[0]["status"] == "waiting"


def test_task_progress_done_lifecycle():
    run_cli("task", "sweep", "--total", "4")
    tid = rows("SELECT task_id FROM progress")[0]["task_id"]
    run_cli("progress", "--task-id", str(tid), "--done", "2", "--msg", "halfway")
    run_cli("done", "--task-id", str(tid), "--msg", "sweep done")
    task, = rows("SELECT status, percent, message FROM progress")
    assert (task["status"], task["percent"], task["message"]) == ("completed", 100.0, "sweep done")


def test_ask_flips_to_awaiting_input_and_posts_question():
    run_cli("task", "sweep")
    run_cli("ask", "which branch should I target?")
    agent, = rows("SELECT status FROM agents")
    assert agent["status"] == "awaiting_input"
    msg, = rows("SELECT sender, channel, body FROM messages")
    assert (msg["channel"], msg["body"]) == ("requests", "which branch should I target?")
    # ...and the flip is logged as a resume
    run_cli("status", "running", "continuing on imex")
    agent, = rows("SELECT status FROM agents")
    assert agent["status"] == "running"


def test_heartbeat_answers_pending_pings():
    run_cli("heartbeat")
    agent, = rows("SELECT agent_id FROM agents")
    database.request_ping(agent["agent_id"])
    run_cli("heartbeat")
    ping, = rows("SELECT responded_at, response_status FROM pings")
    assert ping["responded_at"] is not None
    assert ping["response_status"] is not None
