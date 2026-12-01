"""Status-vocabulary migration + agent naming fallback."""
import os

import database
from discover_agents import bad_name, find_transcript, register, _resolve_lead_statuses, IDLE_AFTER


def test_lead_waiting_on_active_subagent_reads_running():
    now = 1000000.0
    lead = dict(pid=10, parent_pid=0, current_task="Agent: sweep", status="idle", _age=4000.0)
    sub = dict(pid=11, parent_pid=10, current_task="Bash: make -j 32", status="running", _age=5.0)
    _resolve_lead_statuses([lead, sub])
    assert lead["status"] == "running"
    assert lead["current_task"] == "subagent: Bash: make -j 32"
    assert sub["status"] == "running"          # child unaffected


def test_lead_with_finished_subagent_stays_idle():
    lead = dict(pid=10, parent_pid=0, current_task="Bash: ls", status="idle", _age=4000.0)
    sub = dict(pid=11, parent_pid=10, current_task="Bash: grep", status="idle", _age=IDLE_AFTER + 10)
    _resolve_lead_statuses([lead, sub])
    assert lead["status"] == "idle"            # subagent quiet too -> genuinely idle


def test_lead_own_recent_activity_wins_over_subagent_note():
    lead = dict(pid=10, parent_pid=0, current_task="Edit: solver.f90", status="running", _age=3.0)
    sub = dict(pid=11, parent_pid=10, current_task="Bash: make", status="running", _age=5.0)
    _resolve_lead_statuses([lead, sub])
    assert lead["current_task"] == "Edit: solver.f90"   # own activity still fresh
    assert lead["status"] == "running"


def test_nested_team_labels_from_deepest_active():
    lead = dict(pid=10, parent_pid=0, current_task=None, status="idle", _age=9000.0)
    mid = dict(pid=11, parent_pid=10, current_task="Agent: research", status="idle", _age=4000.0)
    leaf = dict(pid=12, parent_pid=11, current_task="Read: plan.md", status="running", _age=2.0)
    _resolve_lead_statuses([lead, mid, leaf])
    assert lead["status"] == "running"
    assert lead["current_task"] == "subagent: Read: plan.md"   # deepest active wins
    assert mid["status"] == "running"                          # active child keeps it alive
    assert mid["current_task"] == "subagent: Read: plan.md"


def test_migration_renames_legacy_statuses(tmp_path):
    db = str(tmp_path / "legacy.db")
    os.environ["DASHBOARD_DB"] = str(db)   # harmless: modules already imported
    database.init_db(db)
    conn = database.connect(db)
    try:
        now = 0.0
        for legacy in ("starting", "input", "finished", "crashed"):
            conn.execute(
                "INSERT INTO agents (agent_id, name, node, pid, status, started_at, last_heartbeat) "
                "VALUES (?,?,?,?,?,?,?)", (legacy + "@x", "n", "x", 1, legacy, now, now))
    finally:
        conn.close()
    database.migrate_statuses(db)
    conn = database.connect(db)
    try:
        statuses = sorted(r["status"] for r in conn.execute("SELECT status FROM agents"))
        assert statuses == sorted(["initializing", "awaiting_input", "completed", "failed"])
    finally:
        conn.close()
    # Idempotent: running it again changes nothing.
    database.migrate_statuses(db)
    conn = database.connect(db)
    try:
        assert conn.execute("SELECT COUNT(*) FROM agents").fetchone()[0] == 4
    finally:
        conn.close()


def test_bad_name_flags_generic_and_numeric_names():
    assert bad_name("claude")
    assert bad_name("4")
    assert bad_name("4242")
    assert bad_name("claude-4242")
    assert bad_name("")
    assert bad_name(None)
    assert not bad_name("esdirk-rotor-fix")
    assert not bad_name("dashboard")
    assert not bad_name("claude-mesh")   # tmux session with a real name


def test_find_transcript_matches_by_session_start(tmp_path):
    """Two sessions from the same project dir: match by first-entry timestamp."""
    import json as jsonlib
    import time as t

    d = tmp_path / "projects" / "-home-user"
    d.mkdir(parents=True)
    now = t.time()
    for i, (name, age_s) in enumerate((("older.jsonl", 7200), ("newer.jsonl", 0))):
        path = d / name
        with open(path, "w") as f:
            f.write(jsonlib.dumps({"type": "user", "timestamp":
                                   t.strftime("%Y-%m-%dT%H:%M:%S.000Z", t.gmtime(now - age_s))}) + "\n")
            f.write(jsonlib.dumps({"type": "assistant", "message": {"content": [
                {"type": "tool_use", "name": "Bash", "input": {"command": "ls"}}]}}) + "\n")
        os.utime(path, (now - age_s, now - age_s))
    started_old = now - 7200 + 30   # session began moments after its transcript
    assert find_transcript("/home/user", started_at=started_old,
                           projects_dir=str(tmp_path / "projects")).endswith("older.jsonl")
    started_new = now - 5
    assert find_transcript("/home/user", started_at=started_new,
                           projects_dir=str(tmp_path / "projects")).endswith("newer.jsonl")
    # No session start -> newest file.
    assert find_transcript("/home/user",
                           projects_dir=str(tmp_path / "projects")).endswith("newer.jsonl")


def _agent(pid, name, node="n1", **extra):
    a = dict(node=node, pid=pid, name=name, tmux=None, started_at=1.0, pbs_jobid=None)
    a.update(extra)
    return a


def _row(agent_id):
    conn = database.connect()
    try:
        r = conn.execute("SELECT name, custom_name, status, current_task FROM agents WHERE agent_id=?",
                         (agent_id,)).fetchone()
        return dict(r) if r else None
    finally:
        conn.close()


def test_scanner_heals_number_names_on_rescan():
    database.execute_write(
        "INSERT INTO agents (agent_id, name, node, pid, skills, status, started_at, last_heartbeat) "
        "VALUES ('auto:n1:100','4','n1',100,'','running',1,2)")
    register([_agent(100, "dashboard")], ["n1"])
    assert _row("auto:n1:100")["name"] == "dashboard"


def test_scanner_adopts_description_as_name():
    # Transcript-derived description: becomes both name and custom_name.
    register([_agent(300, "refactor the parser",
                     custom_name="refactor the parser",
                     current_task="Edit: parser.f90")], ["n1"])
    row = _row("auto:n1:300")
    assert row["name"] == "refactor the parser"
    assert row["custom_name"] == "refactor the parser"
    assert row["current_task"] == "Edit: parser.f90"


def test_scanner_current_task_updates_on_rescan():
    register([_agent(400, "sweep")], ["n1"])
    assert _row("auto:n1:400")["current_task"] is None
    register([_agent(400, "sweep", current_task="Bash: make -j 32")], ["n1"])
    assert _row("auto:n1:400")["current_task"] == "Bash: make -j 32"
    # ...and survives a scan where the transcript is silent.
    register([_agent(400, "sweep")], ["n1"])
    assert _row("auto:n1:400")["current_task"] == "Bash: make -j 32"


def test_scanner_never_clobbers_identified_names():
    database.execute_write(
        "INSERT INTO agents (agent_id, name, node, pid, skills, status, started_at, last_heartbeat, "
        "custom_name) VALUES ('auto:n1:200','my-agent','n1',200,'','running',1,2,'my-agent')")
    register([_agent(200, "whatever-derived", custom_name="my-agent")], ["n1"])
    row = _row("auto:n1:200")
    assert row["name"] == "my-agent"
    assert row["custom_name"] == "my-agent"
