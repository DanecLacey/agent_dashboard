"""HTTP API endpoints (FastAPI TestClient against a throwaway DB)."""
import time

from fastapi.testclient import TestClient

import database
from api import app

client = TestClient(app)


def _register(agent_id="api-agent"):
    if not any(a["agent_id"] == agent_id for a in client.get("/agents").json()["agents"]):
        database.execute_write(
            "INSERT INTO agents (agent_id, name, node, pid, status, started_at, last_heartbeat) "
            "VALUES (?,?,?,?, 'initializing', ?, ?)",
            (agent_id, agent_id, "localhost", 4242, time.time(), time.time()))
    return agent_id


def test_get_agents_includes_registered():
    _register("api-agent")
    ids = [a["agent_id"] for a in client.get("/agents").json()["agents"]]
    assert "api-agent" in ids


def test_set_status_normalizes_and_rejects_unknown():
    aid = _register("api-status")
    r = client.post("/agents/%s/status" % aid, json={"status": "running"})
    assert r.json()["status"] == "running"
    r = client.post("/agents/%s/status" % aid, json={"status": "input"})   # legacy alias
    assert r.json()["status"] == "awaiting_input"
    r = client.post("/agents/%s/status" % aid, json={"status": "bogus"})
    assert r.status_code == 422


def test_full_task_lifecycle_via_api():
    aid = _register("api-tasks")
    task = client.post("/agents/%s/tasks" % aid,
                       json={"task_name": "api sweep", "topic": "t", "total_units": 5}).json()
    tid = task["task_id"]
    client.post("/tasks/%d/progress" % tid, json={"done_units": 3})
    conn = database.connect()
    try:
        row = conn.execute("SELECT done_units, total_units, status FROM progress WHERE task_id=?",
                           (tid,)).fetchone()
        assert (row["done_units"], row["total_units"], row["status"]) == (3, 5, "active")
    finally:
        conn.close()
    r = client.post("/tasks/%d/finish" % tid, json={"status": "completed"})
    assert r.json()["ok"]
    r = client.post("/tasks/%d/finish" % tid, json={"status": "exploded"})
    assert r.status_code == 422


def test_ping_round_trip_via_api():
    aid = _register("api-ping")
    ping = client.post("/agents/%s/ping" % aid).json()
    assert ping["ok"] and ping["timeout_s"] == 60
    r = client.post("/agents/%s/pings/%d/respond" % (aid, ping["ping_id"]),
                    json={"status": "running", "current_task": "compiling"})
    assert r.json()["ok"]
    # A second response attempt is a no-op (ping already answered).
    r = client.post("/agents/%s/pings/%d/respond" % (aid, ping["ping_id"]),
                    json={"status": "idle"})
    assert r.json()["ok"]


def test_messages_and_achievements():
    aid = _register("api-msg")
    client.post("/agents/%s/messages" % aid, json={"body": "hello from the api"})
    msgs = client.get("/agents/%s/messages" % aid).json()["messages"]
    assert msgs[-1]["body"] == "hello from the api"
    r = client.post("/agents/%s/achievements" % aid,
                    json={"title": "api test passed", "category": "milestone"})
    assert r.json()["ok"]


def test_unknown_agent_404():
    assert client.get("/agents/nope").status_code == 404
    assert client.post("/agents/nope/status", json={"status": "running"}).status_code == 404
