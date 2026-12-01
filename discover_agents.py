#!/usr/bin/env python3
"""
discover_agents.py - auto-register Claude Code sessions as dashboard agents.

Scans this machine (and, optionally, other hosts over ssh) for the current
user's Claude Code processes and
upserts them into the dashboard `agents` table, so every session shows up
on the Live Agents tab without importing AgentLogger. Sessions that are
gone at the next scan are marked 'stopped' and drop off the live view.

One instance of this script is enough: it scans the host it runs on
directly and reaches any extra hosts over ssh (BatchMode), so run
it alongside the dashboard (start_dashboard.sh starts it in the tmux
session) or from cron on the dashboard node:

    python3 discover_agents.py --loop 60      # rescan every 60 s (default)
    python3 discover_agents.py                # single pass and exit
    python3 discover_agents.py --nodes a,b,c  # also scan hosts a, b, c over ssh

Extra hosts can also come from DASHBOARD_NODES (comma-separated). Remote
scans run this same script at the same path, so the dashboard directory
must be on a filesystem those hosts share.

Rows are keyed `auto:<node>:<pid>`; only the user's own processes are
seen, since /proc of other users is unreadable.
"""
import argparse
import calendar
import json
import os
import re
import signal
import socket
import subprocess
import sys
import time

_here = os.path.dirname(os.path.abspath(__file__))
if _here not in sys.path:
    sys.path.insert(0, _here)

import database  # noqa: E402

ACTIVE = ("initializing", "running", "idle", "waiting", "awaiting_input")
HELPER_FIRST_ARGS = ("bg-pty-host", "bg-spare")


def short(node):
    return node.split(".")[0]


def _boot_time():
    with open("/proc/stat") as f:
        for line in f:
            if line.startswith("btime"):
                return float(line.split()[1])
    return 0.0


def _start_ticks(pid_path):
    """/proc/<pid>/stat field 22: jiffies since boot."""
    with open(pid_path + "/stat") as f:
        fields = f.read().rsplit(")", 1)[1].split()
    return float(fields[19])


def _env_lookup(pid_path, name):
    with open(pid_path + "/environ", "rb") as f:
        for kv in f.read().decode(errors="replace").split("\0"):
            if kv.startswith(name + "="):
                return kv.split("=", 1)[1]
    return None


def _tmux_panemap():
    """{pane_pid: 'session:window'} for the user's tmux server ({} without tmux)."""
    try:
        p = subprocess.run(["tmux", "list-panes", "-a", "-F", "#{pane_pid} #{session_name}:#{window_index}"],
                           stdout=subprocess.PIPE, stderr=subprocess.PIPE, universal_newlines=True, timeout=10)
    except (OSError, subprocess.TimeoutExpired):
        return {}
    panes = {}
    for line in (p.stdout or "").splitlines():
        f = line.split()
        if len(f) >= 2 and f[0].isdigit():
            panes[int(f[0])] = f[1]
    return panes


def _tmux_session(pid, panes):
    """Walk the parent chain until a tmux pane shell (or init) is hit."""
    for _ in range(8):
        if pid in panes:
            return panes[pid]
        try:
            with open("/proc/%d/stat" % pid) as f:
                fields = f.read().rsplit(")", 1)[1].split()
            pid = int(fields[1])
            if pid <= 1:
                return None
        except (OSError, IndexError, ValueError):
            return None
    return None


def bad_name(name):
    """True for names that tell the user nothing: 'claude', bare numbers
    (tmux numbers its sessions 0,1,...), and pid fallbacks."""
    return (not name or name == "claude" or name.isdigit()
            or (name.startswith("claude-") and name[len("claude-"):].isdigit()))


def condense(text, words=6, chars=48):
    """First few words of a text, for display as a name or activity label."""
    text = " ".join(str(text).split())
    parts = text.split()
    out = " ".join(parts[:words])
    while len(out) > chars and len(parts) > 2:
        parts = parts[:-1]
        out = " ".join(parts)
    return out


def derive_name(cwd, tmux=None, pid=0, activity=None):
    """Fallback display name when the transcript yields no description.

    Priority: the project directory the session runs in, then the tmux
    session name, then what its descendant processes are working on, and
    only as a last resort a pid-qualified fallback (unique, but meaningless).
    """
    home = os.path.realpath(os.path.expanduser("~")).rstrip("/")
    name = "claude" if os.path.realpath(cwd) == home else (os.path.basename(cwd) or "claude")
    if bad_name(name):
        for candidate in (tmux and tmux.split(":")[0], activity):
            if candidate and not bad_name(candidate):
                return candidate
        return "claude-%d" % pid
    return name


# --------------------------------------------------------------------------
# Transcript-derived names and activity.
#
# Every session's transcript lives in ~/.claude/projects/<cwd-with-dashes>/
# (on a shared home directory), so the scanner on any host can read what any session is
# doing: the opening prompt names the main task, the newest tool calls say
# what it is doing right now, and the file mtime says whether it is busy.
# --------------------------------------------------------------------------
TRANSCRIPTS_DIR = os.path.join(os.path.expanduser("~"), ".claude", "projects")
IDLE_AFTER = 900.0   # s of transcript silence before a session reads 'idle'
                     # (long builds/tests write nothing for many minutes)


def find_transcript(cwd, started_at=None, projects_dir=None, min_size=64):
    """Best transcript jsonl for a session launched from cwd at started_at.

    A project directory holds one jsonl per session (uuid-named); they are
    matched to processes by the timestamp of the file's first entry vs the
    process start time. Without a usable start time, fall back to newest.
    """
    projects = projects_dir or TRANSCRIPTS_DIR
    d = os.path.join(projects, cwd.replace("/", "-"))
    best, best_mtime, best_gap = None, 0.0, None
    try:
        entries = os.listdir(d)
    except OSError:
        return None
    for fn in entries:
        if not fn.endswith(".jsonl"):
            continue
        p = os.path.join(d, fn)
        try:
            st = os.stat(p)
        except OSError:
            continue
        if st.st_size < min_size:
            continue
        if started_at is None:
            if st.st_mtime > best_mtime:
                best, best_mtime = p, st.st_mtime
            continue
        t0 = _first_entry_ts(p)
        if t0 is None:
            continue
        # The transcript is born at/after process start (first entry lands a
        # moment later) and never long before it; ignore files from earlier
        # sessions in the same directory.
        if t0 < started_at - 60.0 or t0 > started_at + 600.0:
            continue
        gap = abs(t0 - started_at)
        if best_gap is None or gap < best_gap:
            best, best_gap = p, gap
    if best is None and started_at is not None:
        return find_transcript(cwd, None, projects_dir, min_size)   # newest fallback
    return best


_TS_RE = re.compile(r"(\d{4})-(\d{2})-(\d{2})T(\d{2}):(\d{2}):(\d{2})"
                    r"(?:\.(\d+))?(?:Z|[+-]\d{2}:?\d{2})?")


def _ts_to_epoch(ts):
    """Parse an ISO-8601 UTC timestamp without datetime.fromisoformat (py3.6)."""
    m = _TS_RE.match(str(ts))
    if not m:
        return None
    y, mo, d, h, mi, s = (int(m.group(i)) for i in range(1, 7))
    frac = float("0." + m.group(7)) if m.group(7) else 0.0
    return calendar.timegm((y, mo, d, h, mi, s)) + frac   # transcript stamps are UTC


def _first_entry_ts(path, nbytes=65536):
    """Epoch seconds of a transcript's first parseable entry (None if absent).

    Scans the first 64 KB line by line: a big first entry can push the
    timestamp past a single read.
    """
    try:
        with open(path, "rb") as f:
            head = f.read(nbytes).decode(errors="replace")
    except OSError:
        return None
    for line in head.splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            ts = json.loads(line).get("timestamp")
        except ValueError:
            continue   # truncated mid-entry; try the next line
        if not ts:
            continue
        epoch = _ts_to_epoch(ts)
        if epoch is not None:
            return epoch
    return None


def _user_text(entry):
    content = (entry.get("message") or {}).get("content")
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        for block in content:
            if isinstance(block, dict) and block.get("type") == "text":
                return block.get("text")
    return None


def first_user_text(path, max_lines=500, max_bytes=4_000_000):
    """The session's opening prompt, condensed (None if it has none yet)."""
    if not path:
        return None
    consumed = 0
    try:
        with open(path, "r", errors="replace") as f:
            for i, line in enumerate(f):
                if i >= max_lines or consumed >= max_bytes:
                    break
                consumed += len(line)
                line = line.strip()
                if not line:
                    continue
                try:
                    entry = json.loads(line)
                except ValueError:
                    continue
                if entry.get("type") != "user" or entry.get("isMeta") or entry.get("isSidechain"):
                    continue
                text = _user_text(entry)
                if not text or not text.strip():
                    continue
                text = text.strip()
                if text.startswith("<") or text.startswith("Caveat:"):
                    continue   # command wrappers / system reminders, not the task
                return condense(text)
    except OSError:
        pass
    return None


_TOOL_TARGET_KEYS = ("file_path", "notebook_path", "command", "url", "pattern",
                     "path", "skill", "query", "description", "prompt")


def _tool_label(name, input_):
    if not isinstance(input_, dict):
        return name or "tool"
    for key in _TOOL_TARGET_KEYS:
        val = input_.get(key)
        if isinstance(val, str) and val.strip():
            return "%s: %s" % (name, condense(val, words=4, chars=40))
    return name or "tool"


def _read_tail(path, nbytes=65536, max_lines=80):
    try:
        size = os.path.getsize(path)
        with open(path, "rb") as f:
            if size > nbytes:
                f.seek(size - nbytes)
            data = f.read().decode(errors="replace")
    except OSError:
        return []
    return [l for l in data.splitlines() if l.strip()][-max_lines:]


def last_activity(path):
    """Label for the most recent thing the session did (None if nothing)."""
    if not path:
        return None
    label = None
    for line in _read_tail(path):   # chronological; keep the newest tool call
        try:
            entry = json.loads(line)
        except ValueError:
            continue
        if entry.get("type") != "assistant":
            continue
        for block in ((entry.get("message") or {}).get("content") or []):
            if isinstance(block, dict) and block.get("type") == "tool_use":
                label = _tool_label(block.get("name"), block.get("input"))
    return label


def _proc_tree(uid):
    """{pid: (ppid, cwd)} for this user's processes, for descendant walks."""
    procs = {}
    for entry in os.listdir("/proc"):
        if not entry.isdigit():
            continue
        p = "/proc/" + entry
        try:
            if os.stat(p).st_uid != uid:
                continue
            with open(p + "/stat") as f:
                fields = f.read().rsplit(")", 1)[1].split()
            ppid = int(fields[1])
            try:
                cwd = os.readlink(p + "/cwd")
            except OSError:
                cwd = None
            procs[int(entry)] = (ppid, cwd)
        except (OSError, IndexError, ValueError):
            continue
    return procs


def _activity_name(procs, root_pid, home):
    """Best guess at what a session is working on: the most common
    non-generic working directory among its descendant processes."""
    children = {}
    for pid, (ppid, _cwd) in procs.items():
        children.setdefault(ppid, []).append(pid)
    counts = {}
    seen = {root_pid}
    stack = [root_pid]
    while stack:
        for child in children.get(stack.pop(), ()):
            if child in seen:
                continue
            seen.add(child)
            stack.append(child)
            cwd = procs[child][1]
            if not cwd or os.path.realpath(cwd) == home:
                continue
            base = os.path.basename(cwd.rstrip("/"))
            if base and not bad_name(base):
                counts[base] = counts.get(base, 0) + 1
    if not counts:
        return None
    return max(counts.items(), key=lambda kv: (kv[1], kv[0]))[0]


def local_agents():
    """Claude Code sessions on this node: [{node, pid, name, tmux, started_at, pbs_jobid, parent_pid}].

    parent_pid is set when the session was spawned by another *session*
    (an Agent-tool subagent / teammate); helper-hosted sessions (bg-pty-host
    relays) get no parent — helpers are supervisors, not leads.
    """
    node = short(socket.gethostname())
    uid = os.getuid()
    btime = _boot_time()
    tck = os.sysconf("SC_CLK_TCK")
    panes = _tmux_panemap()
    procs = _proc_tree(uid)
    home = os.path.realpath(os.path.expanduser("~")).rstrip("/")
    found = []
    for pid in os.listdir("/proc"):
        if not pid.isdigit():
            continue
        p = "/proc/" + pid
        try:
            if os.stat(p).st_uid != uid:
                continue
            with open(p + "/cmdline", "rb") as f:
                argv = [a for a in f.read().decode(errors="replace").split("\0") if a]
            if not argv or os.path.basename(argv[0]).split(".")[0] != "claude":
                continue
            # helpers, not sessions: bg-pty-host / bg-spare relays, cc daemon
            if argv[1:2] and (argv[1] in HELPER_FIRST_ARGS or argv[1:3] == ["daemon", "run"]):
                continue
            cwd = os.readlink(p + "/cwd")
            started = btime + _start_ticks(p) / tck
            jobid = _env_lookup(p, "PBS_JOBID")
        except (OSError, IndexError, ValueError):
            continue
        tmux = _tmux_session(int(pid), panes)
        parent_pid = procs.get(int(pid), (0, None))[0]   # ppid from the tree
        path = find_transcript(cwd, started_at=started)
        main = first_user_text(path)
        activity = last_activity(path) if path else None
        try:
            age = time.time() - os.stat(path).st_mtime if path else None
        except OSError:
            age = None
        found.append({
            "node": node,
            "pid": int(pid),
            "name": main or derive_name(cwd, tmux, int(pid), _activity_name(procs, int(pid), home)),
            "custom_name": main,          # description-derived: counts as identified
            "status": "running" if age is not None and age < IDLE_AFTER else "idle",
            "current_task": activity,
            "_age": age,
            "tmux": tmux,
            "started_at": started,
            "pbs_jobid": jobid,
            "parent_pid": parent_pid,
        })
    _resolve_lead_statuses(found)
    for e in found:
        e.pop("_age", None)   # internal; never emitted in scan JSON
    return found


def _resolve_lead_statuses(entries):
    """A lead whose own transcript went quiet may still be busy: waiting on a
    live subagent. Second pass over the scan results: when a session has an
    ACTIVE descendant session, the lead reads as running and its task label
    points at the subagent doing the work. Mutates entries."""
    by_pid = {e["pid"]: e for e in entries}
    children = {}
    for e in entries:
        p = e.get("parent_pid")
        if p in by_pid:   # parent is a session -> e is its subagent
            children.setdefault(p, []).append(e["pid"])
    for lead in entries:
        # Newest activity among descendants (transitively — teams nest).
        best_age, best_task = None, None
        stack = list(children.get(lead["pid"], ()))
        seen = set(stack)
        while stack:
            child = by_pid[stack.pop()]
            age = child.get("_age")
            if age is not None and (best_age is None or age < best_age):
                best_age, best_task = age, child.get("current_task")
            for grand in children.get(child["pid"], ()):
                if grand not in seen:
                    seen.add(grand)
                    stack.append(grand)
        if best_age is None or best_age >= IDLE_AFTER:
            continue
        if lead.get("_age") is None or lead["_age"] >= IDLE_AFTER:
            lead["status"] = "running"
            lead["current_task"] = ("subagent: %s" % best_task) if best_task \
                else "waiting on subagent"


def remote_agents(node, timeout=40):
    """Scan via ssh; the login banner pollutes stdout so extract the JSON block."""
    cmd = ["ssh", "-o", "BatchMode=yes", "-o", "StrictHostKeyChecking=accept-new",
           "-o", "ConnectTimeout=10", node, "python3", _here + "/discover_agents.py", "--scan"]
    try:
        p = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                           universal_newlines=True, timeout=timeout)  # py3.6-compatible
    except (OSError, subprocess.TimeoutExpired):
        return None
    m = re.search(r"@@AGENTS_BEGIN@@\n(.*)\n@@AGENTS_END@@", p.stdout, re.S)
    if not m:
        return None
    try:
        return json.loads(m.group(1))
    except ValueError:
        return None


def _ensure_columns():
    """Add columns the DB may predate (idempotent)."""
    conn = database.connect()
    try:
        cols = {r["name"] for r in conn.execute("PRAGMA table_info(agents)")}
        for col in ("tmux_session", "custom_name"):
            if col not in cols:
                conn.execute("ALTER TABLE agents ADD COLUMN %s TEXT" % col)
        if "parent_pid" not in cols:
            conn.execute("ALTER TABLE agents ADD COLUMN parent_pid INTEGER")
    finally:
        conn.close()


def register(agents, ok_nodes):
    """Upsert the seen agents; mark unseen auto rows on scanned nodes stopped."""
    now = time.time()
    seen = []
    # Processes that already report via AgentLogger have their own row keyed
    # name@node:pid:ts; skip auto rows for those so they don't appear twice.
    pids = sorted({a["pid"] for a in agents})
    conn = database.connect()
    logger_pids = set()
    try:
        if pids:
            marks = ",".join("?" * len(pids))
            for r in conn.execute("SELECT node, pid FROM agents WHERE agent_id NOT LIKE 'auto:%%' "
                                  "AND pid IN (%s)" % marks, pids):
                logger_pids.add((r["node"], r["pid"]))
    finally:
        conn.close()
    for a in agents:
        if (a["node"], a["pid"]) in logger_pids:
            continue
        aid = "auto:%s:%d" % (a["node"], a["pid"])
        seen.append(aid)
        status = a.get("status", "running")
        custom_name = a.get("custom_name")
        activity = a.get("current_task")
        # Sources and precedence:
        #   * name — identify (custom_name) wins; else the transcript-derived
        #     description of the session's task; else heal generic leftovers
        #     ('claude', bare tmux numbers, pid fallbacks).
        #   * status — awaiting_input/waiting are sticky (agent-declared);
        #     otherwise busy-ness comes from the transcript's mtime.
        #   * current_task — the transcript's latest activity wins; the last
        #     agent-declared label is kept only when the transcript is silent.
        database.execute_write(
            "INSERT INTO agents (agent_id, name, node, pid, pbs_jobid, skills, status, "
            "current_task, started_at, last_heartbeat, tmux_session, custom_name, parent_pid) "
            "VALUES (?,?,?,?,?,'',?,?,?,?,?,?,?) "
            "ON CONFLICT(agent_id) DO UPDATE SET "
            "pid=excluded.pid, "
            "pbs_jobid=excluded.pbs_jobid, "
            "parent_pid=excluded.parent_pid, "
            "name=CASE "
            "WHEN agents.custom_name IS NOT NULL THEN agents.name "
            "WHEN excluded.custom_name IS NOT NULL THEN excluded.custom_name "
            "WHEN agents.name = 'claude' OR agents.name GLOB '[0-9]*' "
            "OR agents.name GLOB 'claude-[0-9]*' THEN excluded.name "
            "ELSE agents.name END, "
            "custom_name=COALESCE(agents.custom_name, excluded.custom_name), "
            "status=CASE WHEN agents.status IN ('awaiting_input','waiting') "
            "THEN agents.status ELSE excluded.status END, "
            "current_task=COALESCE(excluded.current_task, agents.current_task), "
            "last_heartbeat=excluded.last_heartbeat, tmux_session=excluded.tmux_session, ended_at=NULL",
            (aid, a["name"], a["node"], a["pid"], a["pbs_jobid"], status, activity,
             a["started_at"], now, a["tmux"], custom_name, a.get("parent_pid")))
    if not ok_nodes:
        return len(seen), 0
    gone = ACTIVE + ("lost",)  # processes the scanner no longer sees are gone, whatever the row said
    placeholders = lambda n: ",".join("?" * n)
    sql = ("UPDATE agents SET status='stopped', ended_at=? "
           "WHERE agent_id LIKE 'auto:%%' AND status IN (" + placeholders(len(gone)) + ")"
           + " AND node IN (" + placeholders(len(ok_nodes)) + ")")
    params = [now] + list(gone) + list(ok_nodes)
    if seen:
        sql += " AND agent_id NOT IN (" + placeholders(len(seen)) + ")"
        params += seen
    conn = database.connect()
    try:
        stopped = max(0, conn.execute(sql, params).rowcount)
    finally:
        conn.close()
    return len(seen), stopped


def kill_pid(node, pid, grace=2.0):
    """Deep-kill a dashboard agent: the session, its descendants, and any
    supervisor processes that would respawn it (bg-pty-host relays and the
    cc daemon — the reason a killed agent 'comes back').

    Works whether or not the session lives in a tmux server; remote nodes
    are reached over ssh. Returns (ok, detail)."""
    pid = int(pid)
    if node != short(socket.gethostname()):
        # Run the same logic natively on the remote node.
        try:
            p = subprocess.run(
                ["ssh", "-o", "BatchMode=yes", "-o", "StrictHostKeyChecking=accept-new",
                 "-o", "ConnectTimeout=10", node, sys.executable or "python3",
                 _here + "/discover_agents.py", "--kill", str(pid), "--grace", str(grace)],
                stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                universal_newlines=True, timeout=grace + 40)
        except (OSError, subprocess.TimeoutExpired) as e:
            return False, "ssh failed: %s" % e
        if p.returncode != 0:
            return False, (p.stderr.strip() or "remote kill failed")
        return True, (p.stdout.strip().splitlines() or ["killed over ssh"])[-1]
    try:
        ok, detail = _deep_kill_local(pid, grace)
    except Exception as e:
        return False, "kill failed: %s" % e
    return ok, detail


def _argv_of(pid):
    try:
        with open("/proc/%d/cmdline" % pid, "rb") as f:
            argv = [a for a in f.read().decode(errors="replace").split("\0") if a]
        return argv or None
    except OSError:
        return None


def _is_claude_helper(argv):
    """bg-pty-host / bg-spare relays and the cc daemon: supervisors that
    respawn their hosted sessions when killed."""
    if not argv:
        return False
    base = os.path.basename(argv[0]).split(".")[0]
    if base != "claude":
        return False
    return any(tok in ("bg-pty-host", "bg-spare") for tok in argv[1:2]) \
        or argv[1:3] == ["daemon", "run"]


def _ppid_of(pid):
    """Fresh ppid read for one pid (0 if unreadable)."""
    try:
        with open("/proc/%d/stat" % pid) as f:
            return int(f.read().rsplit(")", 1)[1].split()[1])
    except (OSError, IndexError, ValueError):
        return 0


def _is_alive(pid):
    """True only for a running process: zombies (killed, unreaped) are dead."""
    try:
        with open("/proc/%d/stat" % pid) as f:
            state = f.read().rsplit(")", 1)[1].split()[0]
        return state != "Z"
    except OSError:
        return False


def _deep_kill_local(target, grace):
    target = int(target)
    # One pass over /proc: pid -> ppid (used for descendants and ancestors).
    procs = {}
    for entry in os.listdir("/proc"):
        if not entry.isdigit():
            continue
        pid = int(entry)
        try:
            with open("/proc/%d/stat" % pid) as f:
                procs[pid] = int(f.read().rsplit(")", 1)[1].split()[1])
        except (OSError, IndexError, ValueError):
            continue
    if target not in procs and not _is_alive(target):
        return True, "already gone"
    children = {}
    for pid, ppid in procs.items():
        children.setdefault(ppid, []).append(pid)
    # Descendants (children first, so nothing is orphaned mid-kill).
    descendants, stack = [], [target]
    while stack:
        for child in children.get(stack.pop(), ()):
            if child != target and child not in descendants:
                descendants.append(child)
                stack.append(child)
    # Ancestor helpers that would respawn the target (never a plain session:
    # killing a team lead is the human's call, not the button's).
    respawners = []
    pid = target
    for _ in range(12):
        # procs may miss a pid whose stat read raced the map build; retry fresh
        # so the respawner chain is never dead-ended by a transient miss.
        ppid = procs.get(pid)
        if ppid is None:
            ppid = _ppid_of(pid)
        if ppid <= 1:
            break
        argv = _argv_of(ppid)
        if _is_claude_helper(argv):
            respawners.append(ppid)
        elif argv:   # a real process but not a helper: stop walking
            break
        pid = ppid
    victims = list(dict.fromkeys(descendants + [target] + respawners))
    for pid in victims:
        try:
            os.kill(pid, signal.SIGTERM)
        except (ProcessLookupError, PermissionError):
            pass
    time.sleep(grace)
    detail = []
    for pid in victims:
        if not _is_alive(pid):
            continue
        try:
            os.kill(pid, signal.SIGKILL)
            if pid == target:
                detail.append("SIGKILL")
            else:
                detail.append("SIGKILL %d" % pid)
        except (ProcessLookupError, PermissionError):
            pass
    if respawners:
        detail.append("%d respawner(s) killed" % len(respawners))
    if _is_alive(target):
        return False, "still alive: %s" % (", ".join(detail) or "no signal delivered")
    return True, ", ".join(detail) or "terminated"


def scan_pass(nodes, now=None):
    """One full pass. Returns (agents_seen, nodes_scanned_ok)."""
    all_agents, ok_nodes = [], []
    mine = short(socket.gethostname())
    for a in local_agents():
        a["node"] = mine
        all_agents.append(a)
    ok_nodes.append(mine)
    for node in nodes:
        if node == mine:
            continue
        found = remote_agents(node)
        if found is not None:
            all_agents.extend(found)
            ok_nodes.append(node)
    # parent_pid: only when the parent is itself a session on the SAME node
    # (an Agent-tool subagent / teammate). Helper-hosted sessions
    # (bg-pty-host, cc daemon) deliberately get no parent — helpers are
    # supervisors, not leads, and would pollute the tree.
    per_node = {}
    for a in all_agents:
        per_node.setdefault(a["node"], set()).add(a["pid"])
    for a in all_agents:
        if a.get("parent_pid") not in per_node.get(a["node"], ()):
            a["parent_pid"] = None
    register(all_agents, ok_nodes)
    # Scanner-seen sessions are alive by definition: answer any dashboard
    # pings aimed at them. (Auto rows have no heartbeat loop of their own —
    # without this a ping would always expire to 'timed out'.)
    for a in all_agents:
        database.respond_to_pings("auto:%s:%d" % (a["node"], a["pid"]))
    return all_agents, ok_nodes


def main():
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--nodes", default=os.environ.get("DASHBOARD_NODES", ""),
                    help="comma-separated extra hosts to scan over ssh (this host is always scanned)")
    ap.add_argument("--loop", nargs="?", const=60, type=float, metavar="SECONDS",
                    help="keep rescanning forever (default interval 60 s)")
    ap.add_argument("--scan", action="store_true", help="internal: emit this node's agents as JSON")
    ap.add_argument("--kill", type=int, metavar="PID",
                    help="internal: deep-kill a process tree (session + respawners)")
    ap.add_argument("--grace", type=float, default=2.0, help="seconds between SIGTERM and SIGKILL")
    args = ap.parse_args()

    if args.scan:
        print("@@AGENTS_BEGIN@@")
        print(json.dumps(local_agents()))
        print("@@AGENTS_END@@")
        return

    if args.kill:
        ok, detail = _deep_kill_local(int(args.kill), args.grace)
        print("killed" if ok else "failed", "-", detail)
        sys.exit(0 if ok else 1)

    nodes = [short(n) for n in args.nodes.split(",") if n.strip()]
    _ensure_columns()
    agents, ok_nodes = scan_pass(nodes)
    print("[%s] %d agent(s) on %d/%d node(s)%s" % (
        time.strftime("%H:%M:%S"), len(agents), len(ok_nodes), len(nodes) + 1,
        "" if len(ok_nodes) == len(nodes) + 1 else "  (unreachable: %s)" % (set(nodes) - set(ok_nodes))))
    if not args.loop:
        return
    while True:
        time.sleep(args.loop)
        agents, ok_nodes = scan_pass(nodes)
        print("[%s] %d agent(s) on %d/%d node(s)" % (
            time.strftime("%H:%M:%S"), len(agents), len(ok_nodes), len(nodes) + 1), flush=True)


if __name__ == "__main__":
    main()
