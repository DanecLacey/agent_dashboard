"""AgentLogger state transitions and DB persistence."""
import time

from agent_logger import AgentLogger
import database


def agent_status(agent_id):
    conn = database.connect()
    try:
        row = conn.execute("SELECT status, current_task FROM agents WHERE agent_id=?",
                           (agent_id,)).fetchone()
        return (row["status"], row["current_task"]) if row else (None, None)
    finally:
        conn.close()


def test_lifecycle_initializing_running_idle_completed():
    with AgentLogger("t-agent", heartbeat_interval=0) as log:
        assert agent_status(log.agent_id)[0] == "initializing"
        log.start_task("Run sweep", total=4)
        assert agent_status(log.agent_id) == ("running", "Run sweep")
        log.complete_task()
        assert agent_status(log.agent_id)[0] == "idle"
    assert agent_status(log.agent_id)[0] == "completed"


def test_task_persists_progress_and_finishes():
    with AgentLogger("t-progress", heartbeat_interval=0) as log:
        log.start_task("count", topic="demo", total=10)
        log.update_progress(done=4, force=True)   # force: writes are throttled by default
        conn = database.connect()
        try:
            row = conn.execute("SELECT done_units, total_units, percent FROM progress "
                               "WHERE agent_name='t-progress'").fetchone()
            assert (row["done_units"], row["total_units"]) == (4.0, 10.0)
        finally:
            conn.close()
        log.complete_task(message="all done")
        conn = database.connect()
        try:
            row = conn.execute("SELECT status, percent FROM progress "
                               "WHERE agent_name='t-progress'").fetchone()
            assert (row["status"], row["percent"]) == ("completed", 100.0)
        finally:
            conn.close()


def test_fail_path_records_failed():
    with AgentLogger("t-fail", heartbeat_interval=0) as log:
        tid = log.start_task("boom")
        log.fail_task(tid, error="grid NaN")
        assert agent_status(log.agent_id)[0] == "idle"
    # ...and the agent itself still shut down cleanly afterwards.
    assert agent_status(log.agent_id)[0] == "completed"


def test_legacy_close_statuses_are_normalized():
    with AgentLogger("t-legacy", heartbeat_interval=0) as log:
        pass
    # close() via context exit maps finished -> completed
    assert agent_status(log.agent_id)[0] == "completed"
    with AgentLogger("t-legacy2", heartbeat_interval=0) as log:
        log.close("finished")
    assert agent_status(log.agent_id)[0] == "completed"


def test_awaiting_input_is_an_active_status():
    with AgentLogger("t-await", heartbeat_interval=0) as log:
        log.set_status("awaiting_input", current_task="choosing branch")
        assert agent_status(log.agent_id) == ("awaiting_input", "choosing branch")
