"""Ping round-trip: request -> agent heartbeat answers -> resolved/timeout."""
import time

from agent_logger import AgentLogger
import database


def fetch_pings(agent_id):
    conn = database.connect()
    try:
        return [dict(r) for r in conn.execute(
            "SELECT * FROM pings WHERE agent_id=? ORDER BY requested_at", (agent_id,))]
    finally:
        conn.close()


def test_heartbeat_loop_answers_pending_ping():
    # heartbeat_interval=0.1 s so the background thread answers quickly.
    with AgentLogger("ping-me", heartbeat_interval=0.1) as log:
        database.request_ping(log.agent_id)
        deadline = time.time() + 5
        while time.time() < deadline:
            rows = fetch_pings(log.agent_id)
            if rows[0]["responded_at"] is not None:
                break
            time.sleep(0.05)
        row, = fetch_pings(log.agent_id)
        assert row["responded_at"] is not None
        # The response mirrors the agent's live status at answer time.
        assert row["response_status"] in ("initializing", "running", "idle")
        assert row["response_task"] is None


def test_heartbeat_responds_only_after_ping_exists():
    with AgentLogger("ping-later", heartbeat_interval=0.1) as log:
        pass
    time.sleep(0.3)   # let the loop tick once with no ping pending
    assert fetch_pings(log.agent_id) == []
    database.request_ping(log.agent_id)
    # No heartbeat runs after close(); the ping stays pending -> timeout path.
    rows = fetch_pings(log.agent_id)
    assert rows[0]["responded_at"] is None
    assert time.time() - rows[0]["requested_at"] < rows[0]["timeout_s"]


def test_request_ping_default_timeout_is_60():
    with AgentLogger("ping-timeout", heartbeat_interval=0) as log:
        pid = database.request_ping(log.agent_id)
        row, = fetch_pings(log.agent_id)
        assert row["timeout_s"] == 60
        assert row["responded_at"] is None
        assert row["ping_id"] == pid
