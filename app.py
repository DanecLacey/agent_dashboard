"""
app.py - Streamlit dashboard for Claude agents running on one or more hosts.

    python3 -m streamlit run app.py --server.port 8501 --server.address 127.0.0.1 --server.headless true
"""
import os
import subprocess
import time
from datetime import datetime

import pandas as pd
import requests
import streamlit as st

import database
import pbs_jobs
from discover_agents import bad_name

st.set_page_config(page_title="Agent Dashboard", page_icon="🤖", layout="wide")
st.cache_resource(database.init_db)()  # once per server process, not every rerun

ACTIVE = ("initializing", "running", "idle", "waiting", "awaiting_input")
STATUS_ICON = {"initializing": "🟡", "running": "🟢", "idle": "⚪", "waiting": "🟠", "awaiting_input": "✋",
               "completed": "✅", "failed": "🔴", "stopped": "⏹️", "lost": "👻"}
EVENT_ICON = {"agent_start": "🚀", "agent_end": "🏁", "task_start": "▶️", "task_complete": "✅",
              "task_failed": "❌", "task_cancelled": "⏹️", "info": "ℹ️", "warning": "⚠️", "error": "🔴"}
ACH_ICON = {"milestone": "🏁", "complex_task": "🧠", "efficiency_record": "⚡", "fun": "🎉"}
STATUS_COLOR = {"running": "green", "idle": "gray", "waiting": "orange", "initializing": "yellow",
                "awaiting_input": "orange", "lost": "red", "failed": "red", "completed": "blue",
                "stopped": "gray"}


# --------------------------------------------------------------------------- helpers
@st.cache_data(ttl=2, show_spinner=False)
def query(sql, params=()):
    conn = database.connect()
    try:
        return pd.read_sql_query(sql, conn, params=params)
    finally:
        conn.close()


def write(sql, params=()):
    database.execute_write(sql, params)
    query.clear()


def fmt_dur(seconds):
    if seconds is None or pd.isna(seconds):
        return "—"
    s = int(seconds)
    d, s = divmod(s, 86400)
    h, s = divmod(s, 3600)
    m, s = divmod(s, 60)
    if d:
        return f"{d}d {h}h {m}m"
    if h:
        return f"{h}h {m}m"
    if m:
        return f"{m}m {s}s"
    return f"{s}s"


def to_local(col):
    return pd.to_datetime(col.map(lambda t: datetime.fromtimestamp(t) if pd.notna(t) else pd.NaT))


def load_agents(stale_after):
    df = query("SELECT * FROM agents ORDER BY started_at DESC")
    if df.empty:
        return df
    if "custom_name" in df.columns:
        df["name"] = df["custom_name"].fillna(df["name"])
    now = time.time()
    df["hb_age"] = now - df["last_heartbeat"]
    lost = df["status"].isin(ACTIVE) & (df["hb_age"] > stale_after)
    df.loc[lost, "status"] = "lost"
    df["uptime_s"] = df["ended_at"].fillna(now) - df["started_at"]
    df["uptime"] = df["uptime_s"].map(fmt_dur)
    df["heartbeat"] = df["hb_age"].map(lambda a: fmt_dur(a) + " ago")
    df["state"] = df["status"].map(lambda s: f"{STATUS_ICON.get(s, '•')} {s}")
    df["live"] = df["status"].isin(ACTIVE)
    return df


@st.cache_data(ttl=30, show_spinner=False)
def load_pbs(include_finished):
    try:
        jobs, raw = pbs_jobs.get_jobs(include_finished)
        return jobs, raw, None
    except Exception as e:  # qstat missing, PBS server down, timeout...
        return [], "", str(e)


def kill_agent(agent_id):
    """Kill an agent via the dashboard API (SIGTERM then SIGKILL, ssh for remote nodes)."""
    port = os.environ.get("DASHBOARD_API_PORT", "8502")
    url = f"http://127.0.0.1:{port}/agents/{agent_id}/kill"
    headers = {"X-Dashboard-Token": os.environ["DASHBOARD_API_TOKEN"]} \
        if os.environ.get("DASHBOARD_API_TOKEN") else {}
    r = requests.post(url, headers=headers, timeout=90)
    r.raise_for_status()
    return r.json()


def ping_state(agent_id):
    df = query("SELECT requested_at, responded_at, response_status, response_task, timeout_s "
               "FROM pings WHERE agent_id=? ORDER BY requested_at DESC LIMIT 1", (agent_id,))
    if df.empty:
        return None, None
    row = df.iloc[0]
    if pd.notna(row["responded_at"]):
        return "responded", row
    if time.time() - row["requested_at"] > row["timeout_s"]:
        return "timeout", row
    return "pending", row


def run_every(fn):
    """Wrap a view in a fragment so it auto-refreshes without resetting the rest of the page."""
    return st.fragment(run_every=REFRESH)(fn)


# --------------------------------------------------------------------------- sidebar
with st.sidebar:
    st.title("🤖 Agent Dashboard")
    choice = st.selectbox("Auto-refresh", ["Off", "5 s", "10 s", "30 s", "60 s"], index=2)
    REFRESH = None if choice == "Off" else int(choice.split()[0])
    if st.button("🔄 Refresh now", width="stretch"):
        query.clear()
        load_pbs.clear()
        st.rerun()
    STALE = st.number_input("Mark agent lost after no heartbeat for (s)", 30, 3600, 120, step=30,
                            help="Agents send a heartbeat every 30 s by default.")
    show_ended = st.toggle("Show finished agents", value=False)
    pbs_hist = st.toggle("PBS: include finished jobs (qstat -x)", value=False)

    with st.expander("🛠️ Maintenance"):
        if st.button("Mark lost agents as 'lost' in DB"):
            write("UPDATE agents SET status='lost', ended_at=last_heartbeat "
                  f"WHERE status IN ({','.join('?' * len(ACTIVE))}) AND last_heartbeat < ?",
                  (*ACTIVE, time.time() - STALE))
            st.toast("Lost agents updated")
        if st.button("Remove ended agents > 1 day old"):
            write(f"DELETE FROM agents WHERE status NOT IN ({','.join('?' * len(ACTIVE))}) "
                  "AND last_heartbeat < ?", (*ACTIVE, time.time() - 86400))
            st.toast("Old agents removed")
        days = st.number_input("Prune history older than (days)", 1, 3650, 30)
        if st.button("Prune"):
            database.prune(days)
            query.clear()
            st.toast(f"Pruned rows older than {days} days")
    st.caption(f"DB: `{database.DB_PATH}`")


# --------------------------------------------------------------------------- header KPIs
@run_every
def header():
    agents = load_agents(STALE)
    live = agents[agents["live"]] if not agents.empty else agents
    since = time.time() - 86400
    active_tasks = query("SELECT COUNT(*) n FROM progress WHERE status='active'")["n"][0]
    errors = query("SELECT COUNT(*) n FROM history WHERE event IN ('error','task_failed') AND ts > ?", (since,))["n"][0]
    done = query("SELECT COUNT(*) n FROM history WHERE event='task_complete' AND ts > ?", (since,))["n"][0]
    ach = query("SELECT COUNT(*) n FROM achievements")["n"][0]
    jobs, _, _ = load_pbs(False)
    running = sum(j["state"] == "R" for j in jobs)
    queued = sum(j["state"] == "Q" for j in jobs)

    c = st.columns(6)
    c[0].metric("Live agents", len(live), help="Agents with a recent heartbeat")
    c[1].metric("Nodes", live["node"].nunique() if not live.empty else 0)
    c[2].metric("Active tasks", int(active_tasks))
    c[3].metric("Completed (24h)", int(done))
    c[4].metric("Errors (24h)", int(errors), delta=None if not errors else "check History",
                delta_color="inverse")
    c[5].metric("PBS jobs R / Q", f"{running} / {queued}")
    st.caption(f"Updated {datetime.now():%H:%M:%S}" + (f" · refreshing every {REFRESH}s" if REFRESH else ""))


header()


# --------------------------------------------------------------------------- awaiting-input banner
@run_every
def awaiting_input_banner():
    """Prominent callout for any agent blocked on the human, so it can't be missed."""
    df = query("SELECT agent_id, name, status, current_task FROM agents WHERE status='awaiting_input'")
    if df.empty:
        return
    for _, a in df.iterrows():
        q = query("SELECT ts, body FROM messages WHERE agent_id=? AND channel='requests' "
                  "ORDER BY id DESC LIMIT 1", (a["agent_id"],))
        question = q["body"].iloc[0] if not q.empty else "(no question recorded)"
        age = fmt_dur(time.time() - q["ts"].iloc[0]) if not q.empty else ""
        st.error(f"✋ **{a['name']}** is waiting for your input" + (f" (asked {age} ago)" if age else "")
                 + f" — _{question}_", icon=None)
        st.caption(f"Reply on the 💬 Message Board tab (channel `requests`), or answer agent `{a['agent_id']}` there.")


awaiting_input_banner()

tab_agents, tab_prog, tab_hist, tab_ach, tab_pbs, tab_quota, tab_msg = st.tabs(
    ["🟢 Live Agents", "📊 Progress", "📜 History", "🏆 Achievements", "🖥️ PBS Jobs", "💾 Quota", "💬 Message Board"])


# --------------------------------------------------------------------------- live agents
@run_every
def agents_view():
    df = load_agents(STALE)
    if df.empty:
        st.info("No agents have reported yet. Import `AgentLogger` in an agent script to get started "
                "(see the README section at the bottom of this tab).")
    else:
        live = df[df["live"] | (df["status"] == "lost")]
        if live.empty:
            st.info("No agents currently running.")
        # Subagent tree: pid -> name of every live agent, so children can be
        # labelled with their lead and leads can show a count.
        pid_to_name = dict(zip(live["pid"], live["name"]))
        sub_counts = live["parent_pid"].value_counts().to_dict()
        for node, group in live.groupby("node", sort=True):
            st.markdown(f"#### 🖥️ {node}  ·  {len(group)} agent(s)")
            cols = st.columns(min(4, len(group)))
            for i, (_, a) in enumerate(group.iterrows()):
                with cols[i % len(cols)].container(border=True):
                    cn = a.get("custom_name")
                    unnamed = (cn is None or pd.isna(cn)) and bad_name(a["name"])
                    st.markdown(f"**{a['name']}**" + ("  ✏️ unnamed" if unnamed else ""))
                    st.badge(a["status"], icon=None, color=STATUS_COLOR.get(a["status"], "gray"))
                    st.caption(f"⏱️ up {a['uptime']} · 💓 {a['heartbeat']}")
                    st.write(f"📌 {a['current_task'] or '_no active task_'}")
                    meta = [f"pid {a['pid']}"]
                    if a["tmux_session"]:
                        meta.append(f"🪟 tmux:{a['tmux_session']}")
                    if a["pbs_jobid"]:
                        meta.append(f"PBS {a['pbs_jobid'].split('.')[0]}")
                    if a["skills"]:
                        meta.append(f"skills: {a['skills']}")
                    st.caption(" · ".join(meta))
                    with st.popover("✏️ Rename"):
                        new_name = st.text_input("Name", value=a["name"],
                                                 key=f"rn_{a['agent_id']}")
                        if st.button("Save name", key=f"rns_{a['agent_id']}") \
                                and new_name.strip():
                            database.execute_write(
                                "UPDATE agents SET name=?, custom_name=? WHERE agent_id=?",
                                (new_name.strip(), new_name.strip(), a["agent_id"]))
                            query.clear()
                            st.rerun()
                    parent_pid = a.get("parent_pid")
                    if pd.notna(parent_pid) and parent_pid in pid_to_name and pid_to_name[parent_pid] != a["name"]:
                        st.caption(f"↳ subagent of **{pid_to_name[parent_pid]}**")
                    n_subs = sub_counts.get(a["pid"], 0)
                    if n_subs:
                        st.caption(f"🧩 {n_subs} subagent(s) — see cards labelled below")
                    if unnamed:
                        st.caption("run `dashboard_log.py identify \"<name>\"` to fix")
                    state, prow = ping_state(a["agent_id"])
                    if state == "pending":
                        st.caption("📡 ping sent — awaiting response…")
                    elif state == "responded":
                        st.caption(f"📡 ping answered: {prow['response_status'] or '?'} "
                                   f"{fmt_dur(time.time() - prow['responded_at'])} ago")
                    elif state == "timeout":
                        st.caption("📡 ping timed out — agent may be stuck")
                    kill_key = f"kill_{a['agent_id']}"
                    b1, b2 = st.columns(2)
                    if b1.button("📡 Ping", key=f"ping_{a['agent_id']}"):
                        database.request_ping(a["agent_id"])
                        query.clear()
                        st.rerun()
                    if b2.button("🔪 Kill", key=kill_key):
                        if st.session_state.get(kill_key + "_confirm"):
                            st.session_state.pop(kill_key + "_confirm")
                            try:
                                kill_agent(a["agent_id"])
                                st.toast(f"Killed {a['name']}")
                            except Exception as e:
                                st.error(f"Kill failed: {e}")
                            query.clear()
                            st.rerun()
                        else:
                            st.session_state[kill_key + "_confirm"] = True
                            st.rerun()
                    if st.session_state.get(kill_key + "_confirm"):
                        st.caption("Click 🔪 Kill again to terminate the process.")

        table = df if show_ended else df[df["live"] | (df["status"] == "lost")]
        if not table.empty:
            with st.expander("All agents (table)", expanded=show_ended):
                t = table.assign(started=to_local(table["started_at"]))
                st.dataframe(t[["state", "name", "node", "pid", "tmux_session", "pbs_jobid", "skills", "current_task",
                                "uptime", "heartbeat", "started"]], hide_index=True,
                             column_config={"started": st.column_config.DatetimeColumn(format="MMM D HH:mm:ss")})

    with st.expander("ℹ️ Hooking up an agent"):
        st.code('''import sys; sys.path.insert(0, "path/to/dashboard")
from agent_logger import AgentLogger

with AgentLogger("fun3d-sweeper", skills=["fun3d", "pbs"]) as log:
    with log.task("Mach sweep", topic="FUN3D", total=12) as t:
        for case in cases:
            run(case); t.advance()
    log.log_achievement("Finished 12-case sweep", category="complex_task")''', language="python")


with tab_agents:
    agents_view()


# --------------------------------------------------------------------------- progress
@run_every
def progress_view():
    active = query("SELECT * FROM progress WHERE status='active' ORDER BY topic, updated_at DESC")
    agents = load_agents(STALE)
    lost_ids = set(agents.loc[agents["status"] == "lost", "agent_id"]) if not agents.empty else set()
    now = time.time()

    if active.empty:
        st.info("No active tasks. Agents create them with `log.start_task(...)` or `log.update_progress(pct)`.")
    else:
        topics = sorted(active["topic"].fillna("(no topic)").unique())
        pick = st.pills("Topics", topics, selection_mode="multi", default=topics, key="topic_pills")
        active = active[active["topic"].fillna("(no topic)").isin(pick or [])]
        for topic, group in active.groupby(active["topic"].fillna("(no topic)"), sort=True):
            with st.container(border=True):
                st.markdown(f"##### 🗂️ {topic}")
                for _, t in group.iterrows():
                    pct = float(t["percent"] or 0)
                    elapsed = now - t["started_at"]
                    eta = (elapsed * (100 - pct) / pct) if pct > 0 else None
                    units = (f" · {t['done_units']:.0f}/{t['total_units']:.0f}"
                             if pd.notna(t["total_units"]) and pd.notna(t["done_units"]) else "")
                    stale = " · 👻 agent lost" if t["agent_id"] in lost_ids else ""
                    label = (f"**{t['task_name']}** — {t['agent_name']} · {pct:.1f}%{units} · "
                             f"elapsed {fmt_dur(elapsed)} · ETA {fmt_dur(eta)}{stale}")
                    st.progress(min(pct, 100) / 100, text=label)
                    if t["message"]:
                        st.caption(f"↳ {t['message']}  (updated {fmt_dur(now - t['updated_at'])} ago)")

    st.markdown("#### Recently finished (24h)")
    recent = query("SELECT agent_name, task_name, topic, status, percent, message, started_at, finished_at "
                   "FROM progress WHERE status!='active' AND finished_at > ? ORDER BY finished_at DESC LIMIT 200",
                   (now - 86400,))
    if recent.empty:
        st.caption("Nothing finished in the last 24 hours.")
    else:
        recent["duration"] = (recent["finished_at"] - recent["started_at"]).map(fmt_dur)
        recent["finished"] = to_local(recent["finished_at"])
        recent["status"] = recent["status"].map(lambda s: {"completed": "✅", "failed": "❌"}.get(s, "⏹️") + " " + s)
        st.dataframe(recent[["finished", "status", "agent_name", "task_name", "topic", "percent", "duration",
                             "message"]], hide_index=True,
                     column_config={
                         "percent": st.column_config.ProgressColumn("progress", min_value=0, max_value=100,
                                                                    format="%.0f%%"),
                         "finished": st.column_config.DatetimeColumn(format="MMM D HH:mm:ss")})


with tab_prog:
    progress_view()


# --------------------------------------------------------------------------- history
with tab_hist:
    f1, f2, f3, f4 = st.columns([3, 2, 2, 1.3])
    search = f1.text_input("Search (message, task, agent, topic)", key="h_search")
    events = query("SELECT DISTINCT event FROM history ORDER BY event")["event"].tolist()
    ev_pick = f2.multiselect("Event types", events, key="h_events",
                             format_func=lambda e: f"{EVENT_ICON.get(e, '•')} {e}")
    names = query("SELECT DISTINCT agent_name FROM history WHERE agent_name IS NOT NULL ORDER BY 1")["agent_name"].tolist()
    ag_pick = f3.multiselect("Agents", names, key="h_agents")
    window = f4.selectbox("Window", ["1 h", "24 h", "7 d", "30 d", "All"], index=1, key="h_window")
    q1, q2 = st.columns([1, 5])
    errors_only = q1.toggle("Errors only", key="h_err")

    @run_every
    def history_view():
        secs = {"1 h": 3600, "24 h": 86400, "7 d": 7 * 86400, "30 d": 30 * 86400}.get(window)
        sql, params = "SELECT * FROM history WHERE 1=1", []
        if secs:
            sql += " AND ts > ?"
            params.append(time.time() - secs)
        if search:
            like = f"%{search}%"
            sql += " AND (message LIKE ? OR task_name LIKE ? OR agent_name LIKE ? OR topic LIKE ? OR node LIKE ?)"
            params += [like] * 5
        chosen = ["error", "task_failed"] if errors_only else ev_pick
        if chosen:
            sql += f" AND event IN ({','.join('?' * len(chosen))})"
            params += chosen
        if ag_pick:
            sql += f" AND agent_name IN ({','.join('?' * len(ag_pick))})"
            params += ag_pick
        sql += " ORDER BY ts DESC LIMIT 5000"
        df = query(sql, tuple(params))
        q2.caption(f"{len(df)} rows" + (" (capped at 5000)" if len(df) == 5000 else ""))
        if df.empty:
            st.info("No matching history.")
            return
        df["time"] = to_local(df["ts"])
        df["event"] = df["event"].map(lambda e: f"{EVENT_ICON.get(e, '•')} {e}")
        df["duration"] = df["duration_s"].map(lambda d: fmt_dur(d) if pd.notna(d) else "")
        st.dataframe(df[["time", "event", "agent_name", "node", "task_name", "topic", "duration", "message"]],
                     hide_index=True, height=520,
                     column_config={"time": st.column_config.DatetimeColumn(format="MMM D HH:mm:ss"),
                                    "message": st.column_config.TextColumn(width="large")})
        st.download_button("⬇️ Download CSV", df.drop(columns=["time"]).to_csv(index=False),
                           file_name="agent_history.csv", mime="text/csv")

    history_view()


# --------------------------------------------------------------------------- achievements
@run_every
def achievements_view():
    df = query("SELECT * FROM achievements ORDER BY ts DESC")
    if df.empty:
        st.info("No achievements yet. Try `log.log_achievement('Parsed 10k files!')` 🎉")
        return

    newest = int(df["id"].max())
    seen = st.session_state.get("ach_seen")
    if seen is not None and newest > seen:
        for _, a in df[df["id"] > seen].iterrows():
            st.toast(f"{ACH_ICON.get(a['category'], '🏆')} {a['agent_name']}: {a['title']}")
        st.balloons()
    st.session_state["ach_seen"] = newest

    st.markdown("#### ✨ Latest")
    cols = st.columns(3)
    for col, (_, a) in zip(cols, df.head(3).iterrows()):
        with col.container(border=True):
            st.markdown(f"### {ACH_ICON.get(a['category'], '🏆')} {a['title']}")
            st.caption(f"{a['agent_name']} · {datetime.fromtimestamp(a['ts']):%b %d %H:%M} · {a['category']}")
            if a["description"]:
                st.write(a["description"])

    left, right = st.columns(2)
    with left:
        st.markdown("#### ⚡ Records board")
        rec = df[df["category"] == "efficiency_record"].dropna(subset=["metric_name"])
        if rec.empty:
            st.caption("No records yet — use `log.record('files_per_sec', 812)`.")
        else:
            best = rec.sort_values("ts").groupby("metric_name").tail(1)  # latest record == current best
            best = best.assign(set_on=to_local(best["ts"]))
            st.dataframe(best[["metric_name", "metric_value", "agent_name", "set_on"]], hide_index=True,
                         column_config={"set_on": st.column_config.DatetimeColumn(format="MMM D HH:mm")})
    with right:
        st.markdown("#### 🥇 Leaderboard")
        board = (df.groupby("agent_name").agg(achievements=("id", "count"),
                                              records=("category", lambda c: (c == "efficiency_record").sum()))
                 .sort_values("achievements", ascending=False).reset_index())
        board.insert(0, "", ["🥇", "🥈", "🥉"][:len(board)] + [""] * max(0, len(board) - 3))
        st.dataframe(board, hide_index=True)

    with st.expander(f"All achievements ({len(df)})"):
        cats = sorted(df["category"].unique())
        pick = st.pills("Category", cats, selection_mode="multi", default=cats, key="ach_cats",
                        format_func=lambda c: f"{ACH_ICON.get(c, '🏆')} {c}")
        full = df[df["category"].isin(pick or [])].assign(time=to_local(df["ts"]))
        st.dataframe(full[["time", "category", "title", "agent_name", "description", "metric_name", "metric_value"]],
                     hide_index=True, column_config={"time": st.column_config.DatetimeColumn(format="MMM D HH:mm")})


with tab_ach:
    achievements_view()


# --------------------------------------------------------------------------- PBS
@run_every
def pbs_view():
    jobs, raw, err = load_pbs(pbs_hist)
    if err:
        st.error(f"qstat failed: {err}")
        return
    df = pd.DataFrame(jobs)
    counts = df["state_name"].value_counts() if not df.empty else pd.Series(dtype=int)
    c = st.columns(5)
    for col, name in zip(c, ["Running", "Queued", "Held", "Finished", "Exiting"]):
        col.metric(name, int(counts.get(name, 0)))
    st.caption("qstat results cached for 30 s.")

    if df.empty:
        st.info("No PBS jobs for this user." + ("" if pbs_hist else " Toggle 'include finished jobs' in the sidebar to see recent history."))
    else:
        agents = load_agents(STALE)
        if not agents.empty and agents["pbs_jobid"].notna().any():
            link = agents.dropna(subset=["pbs_jobid"]).assign(job_id=lambda a: a["pbs_jobid"].str.split(".").str[0])
            df = df.merge(link.groupby("job_id")["name"].agg(", ".join).rename("agents"), on="job_id", how="left")
        state_icon = {"R": "🟢", "Q": "🟡", "H": "⏸️", "F": "✅", "E": "🏁"}
        df["state"] = df.apply(lambda r: f"{state_icon.get(r['state'], '•')} {r['state_name']}", axis=1)
        cols = ["job_id", "name", "state", "queue", "nodes", "ncpus", "walltime_used", "walltime_req",
                "walltime_frac", "mem_used", "mem_req", "exec_hosts"]
        if "agents" in df:
            cols.append("agents")
        if pbs_hist:
            cols.append("exit_status")
        st.dataframe(df[cols + ["workdir"]], hide_index=True,
                     column_config={"walltime_frac": st.column_config.ProgressColumn(
                         "walltime used", min_value=0, max_value=1, format="percent")})

    with st.expander("Raw `qstat -u $USER` output"):
        st.code(raw.strip() or "(no jobs)", language=None)


with tab_pbs:
    pbs_view()


# --------------------------------------------------------------------------- disk quota
@st.cache_data(ttl=60, show_spinner=False)
def load_quotas():
    """Parse `quota` output (one row per filesystem with a limit)."""
    try:
        p = subprocess.run(["quota"], stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                           universal_newlines=True, timeout=15)
    except (OSError, subprocess.TimeoutExpired) as e:
        return None, str(e)
    rows = []
    for line in (p.stdout or "").splitlines():
        f = line.split()
        if len(f) >= 6 and f[0].startswith("/"):
            rows.append({"filesystem": f[0], "used": f[1], "pct": f[2], "soft": f[3],
                         "hard": f[4], "grace": f[5]})
    if not rows:
        return None, "unrecognized quota output:\n" + (p.stdout or "")
    return rows, None


@run_every
def quota_view():
    rows, err = load_quotas()
    if err:
        st.error(f"quota failed: {err}")
        return
    df = pd.DataFrame(rows)
    df["used_pct"] = pd.to_numeric(df["pct"].str.rstrip("%"), errors="coerce")
    st.dataframe(df[["filesystem", "used", "used_pct", "soft", "hard", "grace"]], hide_index=True,
                 column_config={"used_pct": st.column_config.ProgressColumn(
                     "% used", min_value=0, max_value=100, format="%.0f%%")})


with tab_quota:
    quota_view()


# --------------------------------------------------------------------------- message board
with tab_msg:
    channels = sorted(set(query("SELECT DISTINCT channel FROM messages")["channel"]) | {"general"})
    m1, m2 = st.columns([1, 3])
    chan = m1.selectbox("Channel", ["(all)"] + channels, key="msg_chan")

    with m2.form("post", clear_on_submit=True, border=False):
        p1, p2, p3 = st.columns([4, 1.4, 0.8], vertical_alignment="bottom")
        body = p1.text_input("Post a message to the agents", placeholder="e.g. pause after current case",)
        target = p2.text_input("to channel", value=chan if chan != "(all)" else "general")
        if p3.form_submit_button("Send") and body.strip():
            write("INSERT INTO messages (ts, sender, channel, body) VALUES (?,?,?,?)",
                  (time.time(), "human", target.strip() or "general", body.strip()))

    @run_every
    def messages_view():
        if chan == "(all)":
            df = query("SELECT * FROM messages ORDER BY id DESC LIMIT 200")
        else:
            df = query("SELECT * FROM messages WHERE channel=? ORDER BY id DESC LIMIT 200", (chan,))
        if df.empty:
            st.info("No messages yet. Agents post with `log.post_message('...')` and poll with "
                    "`log.read_messages()`.")
            return
        with st.container(height=560):
            for _, m in df.iloc[::-1].iterrows():
                human = m["sender"] == "human"
                with st.chat_message("user" if human else "assistant", avatar="🧑" if human else "🤖"):
                    st.caption(f"**{m['sender']}** · #{m['channel']} · {datetime.fromtimestamp(m['ts']):%b %d %H:%M:%S}")
                    st.write(m["body"])

    messages_view()
