"""
agent_logger.py - drop-in reporter that pushes agent state to the dashboard DB.

    import sys; sys.path.insert(0, "/path/to/dashboard")   # or set PYTHONPATH
    from agent_logger import AgentLogger

    with AgentLogger("parser-bot", skills=["parsing", "io"]) as log:
        log.start_task("Parse input deck", topic="FUN3D", total=10000)
        for i, f in enumerate(files):
            ...
            log.advance()                      # +1 unit -> percent computed from total
        log.complete_task()
        log.log_achievement("Parsed 10k files!", category="complex_task")
        log.record("files_per_sec", 812.5)     # auto-achievement if it beats the best

    # or simply
    log.update_progress(50)                    # percent on the current task

Design rules:
  * It never raises into your agent. DB problems are printed to stderr and
    the call is dropped (pass strict=True to get exceptions while debugging).
  * Progress writes are throttled (min_interval seconds) so a tight loop that
    calls update_progress() 10k times only hits the (possibly shared) DB every few
    seconds. Completion / failure always write immediately.
  * A daemon thread sends a heartbeat every `heartbeat_interval` seconds, so
    the dashboard can tell a quiet agent from a dead one.
  * Compatible with Python >= 3.6.
"""
import atexit
import os
import socket
import sys
import threading
import time
import traceback

_here = os.path.dirname(os.path.abspath(__file__))
if _here not in sys.path:
    sys.path.insert(0, _here)

import database  # noqa: E402

ACTIVE_STATUSES = ("initializing", "running", "idle", "waiting", "awaiting_input")


class _Task(object):
    """Handle returned by AgentLogger.task(); also usable as a context manager."""

    def __init__(self, logger, task_id):
        self._log = logger
        self.task_id = task_id

    def update(self, percent=None, message=None, done=None, total=None):
        self._log.update_progress(percent, task_id=self.task_id, message=message, done=done, total=total)

    def advance(self, n=1, message=None):
        self._log.advance(n, task_id=self.task_id, message=message)

    def complete(self, message=None):
        self._log.complete_task(task_id=self.task_id, message=message)

    def fail(self, error=None):
        self._log.fail_task(task_id=self.task_id, error=error)

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        if self.task_id not in self._log._tasks:
            return False  # already completed/failed explicitly
        if exc_type is None:
            self.complete()
        elif issubclass(exc_type, KeyboardInterrupt):
            self._log._finish_task(self.task_id, "cancelled", "interrupted")
        else:
            self.fail("%s: %s" % (exc_type.__name__, exc))
        return False


class AgentLogger(object):
    def __init__(self, name, skills=None, db_path=None, heartbeat_interval=30.0,
                 min_interval=2.0, strict=False, quiet=False):
        self.name = name
        self.node = socket.gethostname().split(".")[0]
        self.pid = os.getpid()
        self.started_at = time.time()
        self.agent_id = "%s@%s:%d:%d" % (name, self.node, self.pid, int(self.started_at))
        self.skills = ",".join(skills) if isinstance(skills, (list, tuple, set)) else (skills or "")
        self.db_path = db_path or database.DB_PATH
        self.min_interval = float(min_interval)
        self.strict = strict
        self.quiet = quiet

        self._lock = threading.RLock()
        self._tasks = {}             # task_id -> dict(name, topic, percent, done, total, started, last_write, dirty)
        self._current_task_id = None
        self._closed = False
        self._last_msg_id = 0
        self._err_count = 0

        self._safe(database.init_db, self.db_path)
        self._write(
            "INSERT OR REPLACE INTO agents (agent_id, name, node, pid, pbs_jobid, skills, status, "
            "current_task, started_at, last_heartbeat) VALUES (?,?,?,?,?,?,?,?,?,?)",
            (self.agent_id, name, self.node, self.pid, os.environ.get("PBS_JOBID"), self.skills,
             "initializing", None, self.started_at, self.started_at))
        self._event("agent_start", message="skills: %s" % self.skills if self.skills else None)

        self._stop = threading.Event()
        self._hb_thread = None
        if heartbeat_interval and heartbeat_interval > 0:
            self._hb_thread = threading.Thread(target=self._hb_loop, args=(float(heartbeat_interval),),
                                               name="agent-logger-heartbeat", daemon=True)
            self._hb_thread.start()
        atexit.register(self._atexit)

    # ------------------------------------------------------------------ internals
    def _safe(self, fn, *args, **kwargs):
        try:
            return fn(*args, **kwargs)
        except Exception:
            if self.strict:
                raise
            self._err_count += 1
            # Avoid spamming: report the first few failures, then every 50th.
            if not self.quiet and (self._err_count <= 3 or self._err_count % 50 == 0):
                sys.stderr.write("[agent_logger] dashboard write failed (#%d): %s\n"
                                 % (self._err_count, traceback.format_exc(limit=1).strip().splitlines()[-1]))
            return None

    def _write(self, sql, params=()):
        return self._safe(database.execute_write, sql, params, self.db_path)

    def _event(self, event, message=None, task_name=None, topic=None, duration=None):
        self._write(
            "INSERT INTO history (ts, agent_id, agent_name, node, event, task_name, topic, message, duration_s) "
            "VALUES (?,?,?,?,?,?,?,?,?)",
            (time.time(), self.agent_id, self.name, self.node, event, task_name, topic, message, duration))

    def _hb_loop(self, interval):
        while not self._stop.wait(interval):
            self.heartbeat()
            self._flush_dirty()
            self._answer_pings()

    def _resolve(self, task_id):
        if task_id is None:
            task_id = self._current_task_id
        return task_id

    def _set_agent(self, status=None, current_task=None, clear_task=False):
        now = time.time()
        if clear_task:
            self._write("UPDATE agents SET status=COALESCE(?,status), current_task=NULL, last_heartbeat=? "
                        "WHERE agent_id=?", (status, now, self.agent_id))
        else:
            self._write("UPDATE agents SET status=COALESCE(?,status), current_task=COALESCE(?,current_task), "
                        "last_heartbeat=? WHERE agent_id=?", (status, current_task, now, self.agent_id))

    def _write_progress(self, task_id, t, message=None):
        now = time.time()
        self._write("UPDATE progress SET percent=?, done_units=?, total_units=?, "
                    "message=COALESCE(?,message), updated_at=? WHERE task_id=?",
                    (t["percent"], t["done"], t["total"], message, now, task_id))
        t["last_write"] = now
        t["dirty"] = False

    def _flush_dirty(self):
        with self._lock:
            for tid, t in list(self._tasks.items()):
                if t["dirty"]:
                    self._write_progress(tid, t)

    def _finish_task(self, task_id, status, message):
        with self._lock:
            t = self._tasks.pop(task_id, None)
            if t is None:
                return
            if status == "completed":
                t["percent"] = 100.0
                if t["total"] is not None:
                    t["done"] = t["total"]
            now = time.time()
            self._write("UPDATE progress SET status=?, percent=?, done_units=?, message=COALESCE(?,message), "
                        "updated_at=?, finished_at=? WHERE task_id=?",
                        (status, t["percent"], t["done"], message, now, now, task_id))
            event = {"completed": "task_complete", "failed": "task_failed"}.get(status, "task_" + status)
            self._event(event, message=message, task_name=t["name"], topic=t["topic"],
                        duration=now - t["started"])
            if self._current_task_id == task_id:
                self._current_task_id = next(reversed(list(self._tasks)), None) if self._tasks else None
            nxt = self._tasks.get(self._current_task_id)
            if nxt:
                self._set_agent("running", nxt["name"])
            else:
                self._set_agent("idle", clear_task=True)

    # ------------------------------------------------------------------ agent state
    def heartbeat(self, status=None, current_task=None):
        """Mark the agent alive. Called automatically by the background thread."""
        self._set_agent(status, current_task)
        self._answer_pings()

    def _answer_pings(self):
        """Respond to any dashboard-initiated pings awaiting an answer."""
        self._safe(database.respond_to_pings, self.agent_id)

    def set_status(self, status, current_task=None):
        """Free-form status, e.g. 'waiting' while blocked on a PBS job."""
        self._set_agent(status, current_task)

    # ------------------------------------------------------------------ tasks / progress
    def start_task(self, task_name, topic=None, total=None, message=None):
        """Register a new task and make it current. Returns its task_id."""
        now = time.time()
        tid = self._write(
            "INSERT INTO progress (agent_id, agent_name, task_name, topic, percent, done_units, total_units, "
            "status, message, started_at, updated_at) VALUES (?,?,?,?,0,?,?,'active',?,?,?)",
            (self.agent_id, self.name, task_name, topic, 0 if total else None, total, message, now, now))
        if tid is None:  # DB unavailable; track locally so the agent's calls still work
            tid = -int(now * 1000)
        with self._lock:
            self._tasks[tid] = dict(name=task_name, topic=topic, percent=0.0, done=0.0 if total else None,
                                    total=total, started=now, last_write=now, dirty=False)
            self._current_task_id = tid
        self._set_agent("running", task_name)
        self._event("task_start", message=message, task_name=task_name, topic=topic)
        return tid

    def task(self, task_name, topic=None, total=None):
        """Context-manager form: completes on success, fails on exception.

            with log.task("Mesh refinement", topic="FUN3D", total=5) as t:
                for lvl in range(5):
                    ...; t.advance()
        """
        return _Task(self, self.start_task(task_name, topic=topic, total=total))

    def switch_task(self, task_id):
        """Make an already-started task the 'current' one (for jumping between topics)."""
        with self._lock:
            if task_id in self._tasks:
                self._current_task_id = task_id
                self._set_agent("running", self._tasks[task_id]["name"])

    def update_progress(self, percent=None, task_id=None, message=None, done=None, total=None, force=False):
        """Set progress on a task (current one by default).

        Give `percent` (0-100) directly, or `done`/`total` units. If no task
        exists yet, one called 'work' is created so a bare
        logger.update_progress(50) just works.
        """
        with self._lock:
            task_id = self._resolve(task_id)
            if task_id is None or task_id not in self._tasks:
                task_id = self.start_task("work")
            t = self._tasks[task_id]
            if total is not None:
                t["total"] = float(total)
            if done is not None:
                t["done"] = float(done)
            if percent is None and t["total"]:
                percent = 100.0 * (t["done"] or 0) / t["total"]
            if percent is not None:
                t["percent"] = max(0.0, min(100.0, float(percent)))
            t["dirty"] = True
            if force or message or t["percent"] >= 100 or time.time() - t["last_write"] >= self.min_interval:
                self._write_progress(task_id, t, message)

    def advance(self, n=1, task_id=None, message=None):
        """Increment done units by n (requires a `total` on the task for a percentage)."""
        with self._lock:
            task_id = self._resolve(task_id)
            if task_id is None or task_id not in self._tasks:
                task_id = self.start_task("work")
            t = self._tasks[task_id]
            self.update_progress(task_id=task_id, done=(t["done"] or 0) + n, message=message)

    def complete_task(self, task_id=None, message=None):
        self._finish_task(self._resolve(task_id), "completed", message)

    def fail_task(self, task_id=None, error=None):
        self._finish_task(self._resolve(task_id), "failed", str(error) if error is not None else None)

    # ------------------------------------------------------------------ history log
    def info(self, message):
        self._event("info", message=message)

    def warning(self, message):
        self._event("warning", message=message)

    def error(self, message, exc_info=False):
        if exc_info:
            message = "%s\n%s" % (message, traceback.format_exc())
        cur = self._tasks.get(self._current_task_id) or {}
        self._event("error", message=message, task_name=cur.get("name"), topic=cur.get("topic"))

    # ------------------------------------------------------------------ achievements
    def log_achievement(self, title, description=None, category="milestone", metric_name=None, metric_value=None):
        """Categories shown specially on the dashboard: milestone, complex_task, efficiency_record, fun."""
        self._write(
            "INSERT INTO achievements (ts, agent_id, agent_name, title, description, category, metric_name, "
            "metric_value) VALUES (?,?,?,?,?,?,?,?)",
            (time.time(), self.agent_id, self.name, title, description, category, metric_name, metric_value))

    def record(self, metric_name, value, higher_is_better=True, unit=""):
        """Log an efficiency_record achievement only if `value` beats the all-time best.

        Returns True if a new record was set.
        """
        def _best():
            conn = database.connect(self.db_path)
            try:
                agg = "MAX" if higher_is_better else "MIN"
                return conn.execute("SELECT %s(metric_value) FROM achievements WHERE category='efficiency_record' "
                                    "AND metric_name=?" % agg, (metric_name,)).fetchone()[0]
            finally:
                conn.close()

        best = self._safe(_best)
        beaten = best is None or (value > best if higher_is_better else value < best)
        if beaten:
            prev = "" if best is None else " (previous best %g%s)" % (best, unit)
            self.log_achievement("New record: %s = %g%s" % (metric_name, value, unit), description=prev.strip(" ()")
                                 or "first recorded value", category="efficiency_record",
                                 metric_name=metric_name, metric_value=value)
        return beaten

    # ------------------------------------------------------------------ message board
    def post_message(self, body, channel="general"):
        self._write("INSERT INTO messages (ts, sender, agent_id, channel, body) VALUES (?,?,?,?,?)",
                    (time.time(), self.name, self.agent_id, channel, body))

    def read_messages(self, channel=None, since_id=None, limit=50, include_own=False):
        """Return messages newer than since_id (defaults to the last call's high-water mark)."""
        def _read():
            conn = database.connect(self.db_path)
            try:
                sql = "SELECT id, ts, sender, channel, body FROM messages WHERE id > ?"
                params = [self._last_msg_id if since_id is None else since_id]
                if channel:
                    sql += " AND channel = ?"
                    params.append(channel)
                if not include_own:
                    sql += " AND (agent_id IS NULL OR agent_id != ?)"
                    params.append(self.agent_id)
                sql += " ORDER BY id LIMIT ?"
                params.append(limit)
                return [dict(r) for r in conn.execute(sql, params).fetchall()]
            finally:
                conn.close()

        rows = self._safe(_read) or []
        if rows and since_id is None:
            self._last_msg_id = rows[-1]["id"]
        return rows

    # ------------------------------------------------------------------ shutdown
    def close(self, status="completed", message=None):
        """Shut down and record the final status. Legacy values are accepted and
        normalized: finished -> completed, crashed -> failed."""
        status = {"finished": "completed", "crashed": "failed"}.get(status, status)
        with self._lock:
            if self._closed:
                return
            self._closed = True
        self._stop.set()
        for tid in list(self._tasks):
            self._finish_task(tid, "failed" if status == "failed" else "cancelled",
                              message or "agent exited with task still open")
        now = time.time()
        self._write("UPDATE agents SET status=?, last_heartbeat=?, ended_at=? WHERE agent_id=?",
                    (status, now, now, self.agent_id))
        self._event("agent_end" if status != "failed" else "error", message=message or status,
                    duration=now - self.started_at)

    def _atexit(self):
        self.close("completed")

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        if exc_type is None:
            self.close("completed")
        elif issubclass(exc_type, KeyboardInterrupt):
            self.close("stopped", "KeyboardInterrupt")
        else:
            self.close("failed", "".join(traceback.format_exception(exc_type, exc, tb, limit=5)))
        return False
