"""
pbs_jobs.py - query PBS Pro for the current user's jobs.

Lists job IDs with `qstat -w -u $USER`, then pulls full records with
`qstat -f -F dsv <ids>`. (`-F json` is not usable here: PBS 23.06 ignores it
when combined with -u, and with several IDs it only returns the first job.)
Jobs without a full record (e.g. purged history) keep the text-table columns.
"""
import getpass
import os
import re
import subprocess
import time

STATE_NAMES = {
    "Q": "Queued", "R": "Running", "H": "Held", "E": "Exiting", "F": "Finished",
    "B": "Array (begun)", "W": "Waiting", "T": "Transit", "S": "Suspended", "X": "Subjob done",
    "M": "Moved", "U": "User-suspended",
}


def _user():
    return os.environ.get("USER") or getpass.getuser()


def _hms_to_s(v):
    """'24:45:21' -> seconds; tolerates missing/odd values."""
    if not v:
        return None
    try:
        parts = [int(p) for p in str(v).split(":")]
    except ValueError:
        return None
    s = 0
    for p in parts:
        s = s * 60 + p
    return s


def _int(v):
    try:
        return int(v)
    except (TypeError, ValueError):
        return None


def _workdir(j):
    env = j.get("Variable_List")
    if isinstance(env, dict) and env.get("PBS_O_WORKDIR"):
        return env["PBS_O_WORKDIR"]
    return j.get("jobdir")


def raw_qstat(include_finished=False, timeout=20):
    """Plain-text output of `qstat -u $USER` (what you'd see in a terminal)."""
    cmd = ["qstat", "-w", "-u", _user()]
    if include_finished:
        cmd.insert(1, "-x")
    p = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
    return (p.stdout or "") + (p.stderr or "")


def _text_rows(raw):
    """Parse `qstat -w -u` table rows: Job ID, User, Queue, Name, SessID, NDS, TSK, Mem, Time, S, Elap."""
    rows = {}
    for line in raw.splitlines():
        f = line.split()
        if len(f) >= 11 and re.match(r"^\d+(\[\d*\])?\.", f[0]):
            rows[f[0]] = {"Job_Name": f[3], "queue": f[2], "job_state": f[9],
                          "Resource_List": {"nodect": _int(f[5]), "ncpus": _int(f[6]), "mem": f[7],
                                            "walltime": f[8]},
                          "resources_used": {"walltime": f[10] if f[10] != "--" else None}}
    return rows


def _split_unescaped(text, sep):
    """Split on `sep` unless it is backslash-escaped (DSV escapes delimiters in values)."""
    return [p.replace("\\" + sep, sep) for p in re.split(r"(?<!\\)" + re.escape(sep), text)]


def _parse_dsv(out):
    """`qstat -f -F dsv` -> {jobid: {attr: value}}, with dotted keys nested
    (resources_used.mem -> j["resources_used"]["mem"])."""
    jobs = {}
    for line in out.splitlines():
        if not line.startswith("Job Id:"):
            continue
        fields = _split_unescaped(line, "|")
        jobid = fields[0].split(":", 1)[1].strip()
        j = {}
        for f in fields[1:]:
            key, _, val = f.partition("=")
            if key == "Variable_List":
                val = dict(kv.partition("=")[::2] for kv in _split_unescaped(val, ","))
            if "." in key:
                outer, inner = key.split(".", 1)
                j.setdefault(outer, {})[inner] = val
            else:
                j[key] = val
        jobs[jobid] = j
    return jobs


def _full_records(ids, history, timeout):
    """Full attribute records for specific job IDs; {} on timeout/failure."""
    if not ids:
        return {}
    cmd = ["qstat", "-f", "-F", "dsv"] + (["-x"] if history else []) + ids
    try:
        p = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
    except subprocess.TimeoutExpired:
        return {}
    return _parse_dsv(p.stdout or "")


_finished_cache = {}  # jobid -> full record; finished jobs never change


def get_jobs(include_finished=False, timeout=20, history_budget=5.0, max_history=50):
    """Return (jobs, raw_text) for the user's jobs; jobs is a list of dicts.

    History lookups (qstat -x -f) are slow and erratic on the server, so
    finished jobs are fetched one at a time, newest first, for at most
    `history_budget` seconds per call and cached for the life of the process.
    The cache fills in over successive refreshes; uncached jobs keep their
    text-table columns.
    """
    raw = raw_qstat(include_finished, timeout)
    records = _text_rows(raw)
    live = [i for i, r in records.items() if r["job_state"] not in ("F", "X")]
    done = sorted((i for i, r in records.items() if r["job_state"] in ("F", "X")),
                  key=lambda i: -int(re.match(r"\d+", i).group()))[:max_history]
    for i in range(0, len(live), 200):
        records.update(_full_records(live[i:i + 200], False, timeout))

    deadline = time.time() + history_budget
    for jobid in done:
        if jobid not in _finished_cache:
            left = deadline - time.time()
            if left <= 0:
                break
            _finished_cache.update(_full_records([jobid], True, left))
        if jobid in _finished_cache:
            records[jobid] = _finished_cache[jobid]

    jobs = []
    for jobid, j in records.items():
        rl = j.get("Resource_List", {}) or {}
        ru = j.get("resources_used", {}) or {}
        req_wall = _hms_to_s(rl.get("walltime"))
        used_wall = _hms_to_s(ru.get("walltime"))
        exec_host = j.get("exec_host") or ""
        nodes = sorted({h.split("/")[0] for h in exec_host.split("+") if h})
        state = j.get("job_state", "?")
        jobs.append({
            "job_id": jobid.split(".")[0],
            "name": j.get("Job_Name"),
            "queue": j.get("queue"),
            "state": state,
            "state_name": STATE_NAMES.get(state, state),
            "nodes": _int(rl.get("nodect")),
            "ncpus": _int(rl.get("ncpus")),
            "mem_req": rl.get("mem"),
            "mem_used": ru.get("mem"),
            "cpu_pct": _int(ru.get("cpupercent")),
            "walltime_req": rl.get("walltime"),
            "walltime_used": ru.get("walltime"),
            "walltime_frac": (min(1.0, used_wall / req_wall) if req_wall and used_wall is not None else None),
            "exit_status": _int(j.get("Exit_status")),
            "submitted": j.get("qtime"),
            "started": j.get("stime"),
            "exec_hosts": ",".join(nodes[:4]) + (" +%d" % (len(nodes) - 4) if len(nodes) > 4 else ""),
            "workdir": _workdir(j),
            "comment": j.get("comment"),
        })
    order = {"R": 0, "E": 1, "Q": 2, "H": 3}
    jobs.sort(key=lambda r: (order.get(r["state"], 4), -int(re.match(r"\d+", r["job_id"]).group())))
    return jobs, raw
