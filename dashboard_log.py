#!/usr/bin/env python3
"""
dashboard_log.py - CLI for Claude agents to report to the agent dashboard.

    python3 path/to/dashboard/dashboard_log.py <command> ...

Commands:
    identify NAME                 set your display name on the dashboard
    status STATUS [TASK]          running|idle|waiting|awaiting_input (+"what you're on")
    task NAME [--topic T] [--total N] [--msg M]   register a task you start
    progress [--pct P] [--done N] [--add N] [--total N] [--msg M]   update your current task
    done [--msg M]                mark current task completed
    fail [--error E]              mark current task failed
    note TEXT [--level info|warning|error]        one-line history entry
    achievement TITLE [--desc D] [--category C] [--metric N --value V]
    record NAME VALUE             efficiency record (only kept if it beats best)
    ask QUESTION                  you're blocked on the human -> message board
    post BODY [--channel C]       post to the message board
    read [--channel C] [--all]    read new message-board messages
    heartbeat                     just prove you're alive

Identity is automatic: the CLI walks its process ancestry to the Claude Code
process that spawned it, so all calls from one session map to the same row
keyed auto:<node>:<claude-pid> (the same row the discovery scanner keeps).
Failures never crash the caller: problems go to stderr, exit stays 0.
"""
import argparse
import os
import socket
import sys
import time

_here = os.path.dirname(os.path.abspath(__file__))
if _here not in sys.path:
    sys.path.insert(0, _here)

import database  # noqa: E402

STATUSES = ("running", "idle", "waiting", "awaiting_input", "initializing")
# Old terms kept working so existing scripts/callers never break.
STATUS_ALIASES = {"starting": "initializing", "input": "awaiting_input",
                  "finished": "completed", "crashed": "failed"}


def short(host):
    return host.split(".")[0]


def _home_relative_name(cwd):
    home = os.path.realpath(os.path.expanduser("~")).rstrip("/")
    return "claude" if os.path.realpath(cwd) == home else (os.path.basename(cwd) or "claude")


def find_identity():
    """(node, claude_pid or None). Walk parents until the claude process."""
    node = short(socket.gethostname())
    pid = os.getppid()
    for _ in range(12):
        try:
            with open("/proc/%d/cmdline" % pid, "rb") as f:
                argv0 = f.read().split(b"\0")[0].decode(errors="replace")
        except OSError:
            return node, None
        if os.path.basename(argv0).split(".")[0] == "claude":
            return node, pid
        try:
            with open("/proc/%d/stat" % pid) as f:
                pid = int(f.read().rsplit(")", 1)[1].split()[1])
        except (OSError, IndexError, ValueError):
            return node, None
        if pid <= 1:
            return node, None
    return node, None


class Ctx(object):
    def __init__(self, args):
        self.node, self.claude_pid = find_identity()
        self.cwd = os.getcwd()
        if self.claude_pid:
            self.agent_id = "auto:%s:%d" % (self.node, self.claude_pid)
        else:
            self.agent_id = "cli:%s:%s" % (self.node, _home_relative_name(self.cwd))
        self._arg_name = getattr(args, "name", None)
        self._derived_name = _home_relative_name(self.cwd)
        self._row = "unfetched"
        self.now = time.time()

    @property
    def name(self):
        """Display name: custom_name (set by identify) > stored name > cwd-derived."""
        row = self._fetch_row()
        if row:
            return row["custom_name"] or row["name"]
        return self._derived_name

    def _fetch_row(self):
        if self._row == "unfetched":
            conn = database.connect()
            try:
                self._row = conn.execute("SELECT name, custom_name FROM agents WHERE agent_id=?",
                                         (self.agent_id,)).fetchone()
            finally:
                conn.close()
        return self._row

    def row_exists(self):
        return bool(self._fetch_row())

    def ensure_row(self):
        """Insert the agents row if missing (scanner normally pre-creates it)."""
        if self.row_exists():
            return
        database.execute_write(
            "INSERT INTO agents (agent_id, name, node, pid, status, started_at, last_heartbeat) "
            "VALUES (?,?,?,?, 'running', ?, ?)",
            (self.agent_id, self.name, self.node, self.claude_pid, self.now, self.now))
        self._row = {"name": self.name}

    def touch(self):
        self.ensure_row()
        database.execute_write("UPDATE agents SET last_heartbeat=? WHERE agent_id=?",
                               (self.now, self.agent_id))

    def set_state(self, status=None, current_task="keep", clear_task=False):
        self.ensure_row()
        sets, params = ["last_heartbeat=?"], [self.now]
        if status:
            sets.append("status=?")
            params.append(status)
        if clear_task:
            sets.append("current_task=NULL")
        elif current_task != "keep":
            sets.append("current_task=?")
            params.append(current_task)
        params.append(self.agent_id)
        database.execute_write("UPDATE agents SET %s WHERE agent_id=?" % ",".join(sets), params)


def current_task(ctx, task_id=None):
    """Most recent still-open task row for this agent."""
    conn = database.connect()
    try:
        if task_id is not None:
            return conn.execute("SELECT task_id FROM progress WHERE task_id=? AND agent_id=?",
                                (task_id, ctx.agent_id)).fetchone()
        return conn.execute("SELECT task_id FROM progress WHERE agent_id=? AND status='active' "
                            "ORDER BY started_at DESC LIMIT 1", (ctx.agent_id,)).fetchone()
    finally:
        conn.close()


def cmd_status(ctx, args):
    status = STATUS_ALIASES.get(args.status, args.status)
    if status not in STATUSES:
        sys.stderr.write("[dashboard] status should be one of %s (got %r)\n" % (", ".join(STATUSES), args.status))
        return
    conn = database.connect()
    try:
        row = conn.execute("SELECT status FROM agents WHERE agent_id=?", (ctx.agent_id,)).fetchone()
    finally:
        conn.close()
    old = row["status"] if row else None
    ctx.set_state(status=status, current_task=args.task if args.task else "keep")
    if old != status:
        database.execute_write(
            "INSERT INTO history (ts, agent_id, agent_name, node, event, message) VALUES (?,?,?,?,?,?)",
            (ctx.now, ctx.agent_id, ctx.name, ctx.node, "info",
             "state -> %s%s" % (status, ": " + args.task if args.task else "")))


def cmd_task(ctx, args):
    tid = database.execute_write(
        "INSERT INTO progress (agent_id, agent_name, task_name, topic, percent, done_units, total_units, "
        "status, message, started_at, updated_at) VALUES (?,?,?,?,0,?,?,'active',?,?,?)",
        (ctx.agent_id, ctx.name, args.task, args.topic, 0 if args.total else None, args.total,
         args.msg, ctx.now, ctx.now))
    ctx.set_state(status="running", current_task=args.task, clear_task=True)
    database.execute_write(
        "INSERT INTO history (ts, agent_id, agent_name, node, event, task_name, topic, message) "
        "VALUES (?,?,?,?,?,?,?,?)",
        (ctx.now, ctx.agent_id, ctx.name, ctx.node, "task_start", args.task, args.topic, args.msg))
    print("task_id:", tid)


def cmd_progress(ctx, args):
    row = current_task(ctx, args.task_id)
    if not row:
        sys.stderr.write("[dashboard] no open task; start one with 'task' first\n")
        return
    conn = database.connect()
    try:
        t = conn.execute("SELECT done_units, total_units, percent FROM progress WHERE task_id=?",
                         (row["task_id"],)).fetchone()
    finally:
        conn.close()
    done, total = t["done_units"], t["total_units"]
    if args.done is not None:
        done = args.done
    elif args.add is not None:
        done = (done or 0) + args.add
    if args.total is not None:
        total = args.total
    pct = args.pct if args.pct is not None else (
        100.0 * done / total if done is not None and total else None)
    database.execute_write(
        "UPDATE progress SET percent=COALESCE(?,percent), done_units=?, total_units=COALESCE(?,total_units), "
        "message=COALESCE(?,message), updated_at=? WHERE task_id=?",
        (pct, done, total, args.msg, ctx.now, row["task_id"]))
    ctx.touch()


def cmd_finish(ctx, args, status, event):
    row = current_task(ctx, args.task_id)
    if not row:
        sys.stderr.write("[dashboard] no open task to finish\n")
        return
    msg = args.msg if status == "completed" else (args.error or args.msg)
    database.execute_write(
        "UPDATE progress SET status=?, percent=CASE WHEN ?='completed' THEN 100 ELSE percent END, "
        "message=COALESCE(?,message), updated_at=?, finished_at=? WHERE task_id=?",
        (status, status, msg, ctx.now, ctx.now, row["task_id"]))
    ctx.set_state(status="idle", clear_task=True)
    database.execute_write(
        "INSERT INTO history (ts, agent_id, agent_name, node, event, message) VALUES (?,?,?,?,?,?)",
        (ctx.now, ctx.agent_id, ctx.name, ctx.node, event, msg))


def cmd_note(ctx, args):
    database.execute_write(
        "INSERT INTO history (ts, agent_id, agent_name, node, event, message) VALUES (?,?,?,?,?,?)",
        (ctx.now, ctx.agent_id, ctx.name, ctx.node, args.level, args.text))
    ctx.touch()


def cmd_achievement(ctx, args):
    database.execute_write(
        "INSERT INTO achievements (ts, agent_id, agent_name, title, description, category, "
        "metric_name, metric_value) VALUES (?,?,?,?,?,?,?,?)",
        (ctx.now, ctx.agent_id, ctx.name, args.title, args.desc, args.category,
         args.metric, args.value))
    database.execute_write(
        "INSERT INTO history (ts, agent_id, agent_name, node, event, message) VALUES (?,?,?,?,?,?)",
        (ctx.now, ctx.agent_id, ctx.name, ctx.node, "info", "achievement: " + args.title))
    ctx.touch()


def cmd_record(ctx, args):
    def _best():
        conn = database.connect()
        try:
            return conn.execute("SELECT MAX(metric_value) FROM achievements "
                                "WHERE category='efficiency_record' AND metric_name=?",
                                (args.name,)).fetchone()[0]
        finally:
            conn.close()
    best = _best()
    if best is not None and args.value <= best:
        print("no record (best %.6g kept)" % best)
        return
    desc = "" if best is None else "previous best %.6g" % best
    database.execute_write(
        "INSERT INTO achievements (ts, agent_id, agent_name, title, description, category, "
        "metric_name, metric_value) VALUES (?,?,?,?,?,?,?,?)",
        (ctx.now, ctx.agent_id, ctx.name, "New record: %s = %.6g" % (args.name, args.value),
         desc, "efficiency_record", args.name, args.value))
    print("record set: %s = %.6g%s" % (args.name, args.value, "" if best is None else " (was %.6g)" % best))


def cmd_ask(ctx, args):
    ctx.set_state(status="awaiting_input", clear_task=False)
    database.execute_write("INSERT INTO messages (ts, sender, agent_id, channel, body) VALUES (?,?,?,?,?)",
                           (ctx.now, ctx.name, ctx.agent_id, "requests", args.question))
    database.execute_write(
        "INSERT INTO history (ts, agent_id, agent_name, node, event, message) VALUES (?,?,?,?,?,?)",
        (ctx.now, ctx.agent_id, ctx.name, ctx.node, "info", "needs input: " + args.question))
    database.respond_to_pings(ctx.agent_id)


def cmd_identify(ctx, args):
    """Set a stable display name. Stored in custom_name so even older scanner
    copies (which reset the `name` column) can't wipe it."""
    ctx.ensure_row()
    old = ctx.name
    database.execute_write("UPDATE agents SET custom_name=?, name=?, last_heartbeat=? WHERE agent_id=?",
                           (args.name, args.name, ctx.now, ctx.agent_id))
    ctx._row = {"name": args.name, "custom_name": args.name}
    database.execute_write(
        "INSERT INTO history (ts, agent_id, agent_name, node, event, message) VALUES (?,?,?,?,?,?)",
        (ctx.now, ctx.agent_id, args.name, ctx.node, "info",
         "identified as %r (was %r)" % (args.name, old)))


def cmd_post(ctx, args):
    database.execute_write("INSERT INTO messages (ts, sender, agent_id, channel, body) VALUES (?,?,?,?,?)",
                           (ctx.now, ctx.name, ctx.agent_id, args.channel, args.body))
    ctx.touch()


def cmd_read(ctx, args):
    conn = database.connect()
    try:
        sql, params = "SELECT id, ts, sender, channel, body FROM messages WHERE id > ?", []
        if args.since is not None:
            params.append(args.since)
        else:
            params.append(0)
        if args.channel:
            sql += " AND channel=?"
            params.append(args.channel)
        if not args.all:
            sql += " AND (agent_id IS NULL OR agent_id != ?)"
            params.append(ctx.agent_id)
        sql += " ORDER BY id DESC LIMIT ?"
        params.append(args.limit)
        rows = conn.execute(sql, params).fetchall()
    finally:
        conn.close()
    for r in rows:
        print("#%s [%s] %s: %s" % (r["id"], r["channel"], r["sender"], r["body"]))


def main():
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--name", help="override the agent display name")
    sub = ap.add_subparsers(dest="cmd")

    s = sub.add_parser("status", help="report what you are doing")
    s.add_argument("status"); s.add_argument("task", nargs="?")

    s = sub.add_parser("task", help="register a task you start")
    s.add_argument("task"); s.add_argument("--topic"); s.add_argument("--total", type=float)
    s.add_argument("--msg")

    s = sub.add_parser("progress", help="update your current task")
    s.add_argument("--pct", type=float); s.add_argument("--done", type=float)
    s.add_argument("--add", type=float); s.add_argument("--total", type=float)
    s.add_argument("--task-id", type=int); s.add_argument("--msg")

    for name, extra, help_ in (("done", "msg", "mark current task completed"),
                               ("fail", "error", "mark current task failed")):
        s = sub.add_parser(name, help=help_)
        s.add_argument("--" + extra)
        s.add_argument("--task-id", type=int)

    s = sub.add_parser("note", help="one-line history entry")
    s.add_argument("text"); s.add_argument("--level", default="info",
                                           choices=["info", "warning", "error"])

    s = sub.add_parser("achievement", help="log a highlight")
    s.add_argument("title"); s.add_argument("--desc")
    s.add_argument("--category", default="milestone",
                   choices=["milestone", "complex_task", "efficiency_record", "fun"])
    s.add_argument("--metric"); s.add_argument("--value", type=float)

    s = sub.add_parser("record", help="efficiency record (kept only if it beats best)")
    s.add_argument("name"); s.add_argument("value", type=float)

    s = sub.add_parser("ask", help="blocked on the human -> message board")
    s.add_argument("question")

    s = sub.add_parser("post", help="post to the message board")
    s.add_argument("body"); s.add_argument("--channel", default="general")

    s = sub.add_parser("read", help="read message-board messages")
    s.add_argument("--channel"); s.add_argument("--all", action="store_true")
    s.add_argument("--since", type=int, default=None); s.add_argument("--limit", type=int, default=20)

    s = sub.add_parser("identify", help="set your display name on the dashboard")
    s.add_argument("name")

    sub.add_parser("heartbeat", help="prove you're alive")

    args = ap.parse_args()
    if not args.cmd:
        ap.print_help()
        return
    ctx = Ctx(args)
    try:
        if args.cmd == "status":
            cmd_status(ctx, args)
        elif args.cmd == "task":
            cmd_task(ctx, args)
        elif args.cmd == "progress":
            cmd_progress(ctx, args)
        elif args.cmd == "done":
            cmd_finish(ctx, args, "completed", "task_complete")
        elif args.cmd == "fail":
            cmd_finish(ctx, args, "failed", "task_failed")
        elif args.cmd == "note":
            cmd_note(ctx, args)
        elif args.cmd == "achievement":
            cmd_achievement(ctx, args)
        elif args.cmd == "record":
            cmd_record(ctx, args)
        elif args.cmd == "ask":
            cmd_ask(ctx, args)
        elif args.cmd == "post":
            cmd_post(ctx, args)
        elif args.cmd == "read":
            cmd_read(ctx, args)
        elif args.cmd == "identify":
            cmd_identify(ctx, args)
        elif args.cmd == "heartbeat":
            ctx.touch()
            database.respond_to_pings(ctx.agent_id)
    except Exception as e:
        sys.stderr.write("[dashboard] %s\n" % e)
    sys.exit(0)


if __name__ == "__main__":
    main()
