"""Kill path: kill_pid on a live process + the API endpoint."""
import os
import socket
import subprocess
import time

import database
from discover_agents import kill_pid, short


def _spawn_sleeper():
    return subprocess.Popen(["sleep", "30"])


def test_kill_pid_terminates_local_process():
    proc = _spawn_sleeper()
    pid = proc.pid
    proc = subprocess.Popen(["sleep", "30"])
    pid = proc.pid
    try:
        os.kill(pid, 0)   # alive
    except ProcessLookupError:
        return   # nothing to test if it already died (unlikely)
    ok, _detail = kill_pid(short(socket.gethostname()), pid, grace=0.1)
    assert ok
    # poll() reaps the child; a zombie would otherwise look alive to os.kill.
    time.sleep(0.3)
    assert proc.poll() is not None, "process %d still alive after kill" % pid


def test_kill_pid_tolerates_already_dead():
    ok, detail = kill_pid(short(socket.gethostname()), 2 ** 22, grace=0.0)
    assert ok
    assert "gone" in detail or "not permitted" in detail


def _register_row(agent_id, pid):
    database.execute_write(
        "INSERT INTO agents (agent_id, name, node, pid, status, started_at, last_heartbeat) "
        "VALUES (?,?,?,?, 'running', ?, ?)",
        (agent_id, "sleeper", short(socket.gethostname()), pid, time.time(), time.time()))
    return agent_id


def test_api_kill_endpoint_marks_stopped():
    from fastapi.testclient import TestClient
    from api import app
    client = TestClient(app)
    proc = subprocess.Popen(["sleep", "30"])
    aid = _register_row("kill-me", proc.pid)
    r = client.post("/agents/%s/kill" % aid)
    assert r.status_code == 200, r.text
    assert r.json()["ok"]
    proc.poll()   # reap
    conn = database.connect()
    try:
        status = conn.execute("SELECT status FROM agents WHERE agent_id=?", (aid,)).fetchone()["status"]
    finally:
        conn.close()
    assert status == "stopped"


def test_api_kill_unknown_agent_404():
    from fastapi.testclient import TestClient
    from api import app
    client = TestClient(app)
    assert client.post("/agents/nope/kill").status_code == 404
