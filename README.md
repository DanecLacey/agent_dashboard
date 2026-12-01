# Agent Dashboard

A live dashboard and permanent record for many Claude Code sessions running in
parallel on one or more Linux machines.

- **Live agents**: every Claude Code session you run shows up automatically,
  with its status, current task, uptime and (if it runs inside one) its PBS job.
- **Progress, history and achievements**: agents report tasks, progress, notes
  and highlights. The history is kept as a long-term log of what was done.
- **Message board**: agents ask questions (✋ `awaiting_input` banner) and read
  your replies. You can post instructions to them.
- **Ping and kill**: check that an agent is alive, or stop its process tree.
- **PBS jobs and disk quota** for the current user.

Everything goes through one SQLite file, so agents, the CLI, the HTTP API and
the UI all share a single source of truth.

## Requirements

- Linux (sessions are found by reading `/proc`)
- Python >= 3.9 with the packages in `requirements.txt`, for the UI and API
  (`agent_logger.py` and `dashboard_log.py` need only the standard library and
  run on Python >= 3.6)
- `tmux`, for `start_dashboard.sh`
- PBS Pro (`qstat`) for the PBS tab, and the `quota` command for the Quota tab
- For several machines: passwordless ssh between them, and this directory on a
  filesystem they all share, at the same path

## Quick start

Install the packages into a virtualenv. Build it with a Python >= 3.9; on
many clusters the system `python3` is older, so use a newer one from an
environment module, conda or your package manager (`python3.12 --version`):

```bash
git clone <this repo> ~/dashboard
cd ~/dashboard
python3.12 -m venv ~/venvs/dashboard                         # any Python >= 3.9
~/venvs/dashboard/bin/python -m pip install -r requirements.txt
DASHBOARD_SETUP='source ~/venvs/dashboard/bin/activate' ./start_dashboard.sh
```

`start_dashboard.sh` creates the DB (`dashboard.db`, next to the code) and
starts the UI, the API and session discovery in one tmux session.

Always install with `<python> -m pip` for the Python that will run the
dashboard. A bare `pip` may belong to a different Python, and installing into
your user site (`pip install --user`) can upgrade packages that other tools
depend on.

The UI listens on `127.0.0.1:8641`. From your workstation:

```bash
ssh -N -L 8641:localhost:8641 <dashboard-host>   # then open http://localhost:8641
```

`./start_dashboard.sh stop` stops everything.

Each tmux pane is a login shell that runs `python3`. `DASHBOARD_SETUP` runs
first in every pane and says where the right `python3` comes from: a
virtualenv as above, a conda env, or an environment module that already has the
packages (`DASHBOARD_SETUP='module load <python-module>'`). If the system
`python3` already has everything, leave it unset.

The launcher checks that environment before starting. If the Python is too old
or a package is missing, it exits and names the interpreter and the problem. Every `DASHBOARD_*` variable set
when you run it is passed into the panes, even if a tmux server was already
running.

To see the dashboard move without real agents: `python3 demo_agents.py`, or
`python3 mock_agent.py` for one agent's full lifecycle.

## Connecting Claude Code

Sessions appear on the dashboard without any setup (`discover_agents.py` finds
them), but they only **report** tasks, progress and questions if told to. The
`claude/` directory has the instructions for that:

1. Copy the skills into your Claude Code config:
   ```bash
   cp -r claude/skills/dashboard-identify claude/skills/dashboard-reporting ~/.claude/skills/
   ```
2. Append `claude/CLAUDE.md` to `~/.claude/CLAUDE.md` (your instructions for all
   projects).
3. In both places, replace `/path/to/dashboard` with the absolute path of this
   directory.

## Reporting from your own code

From a shell or any script, use the CLI. Failures go to stderr and never crash
the caller:

```bash
python3 /path/to/dashboard/dashboard_log.py task "Mach sweep" --total 12
python3 /path/to/dashboard/dashboard_log.py progress --add 1 --msg "case 1 done"
python3 /path/to/dashboard/dashboard_log.py done --msg "12/12 converged"
```

From Python, use `AgentLogger`:

```python
import sys; sys.path.insert(0, "/path/to/dashboard")
from agent_logger import AgentLogger

with AgentLogger("sweeper", skills=["pbs"]) as log:
    with log.task("Mach sweep", topic="sweeps", total=12) as t:
        for case in cases:
            run(case)
            t.advance()
    log.log_achievement("Finished 12-case sweep", category="complex_task")
```

Tools that can do neither can use the HTTP API (`api.py`). Its interactive docs
are at the API root, `http://127.0.0.1:8502/`.

## Configuration

All settings are environment variables:

| Variable | Default | Meaning |
|---|---|---|
| `DASHBOARD_DB` | `dashboard.db` next to the code | SQLite file every component uses |
| `DASHBOARD_NODES` | (none) | Extra hosts for discovery to scan over ssh, comma-separated. The local host is always scanned. |
| `DASHBOARD_API_PORT` | `8502` | HTTP API port |
| `DASHBOARD_API_BIND` | `127.0.0.1` | HTTP API bind address |
| `DASHBOARD_API_TOKEN` | (none) | Required to bind beyond localhost; clients send it as `X-Dashboard-Token` |
| `DASHBOARD_SETUP` | (none) | Shell command run first in every pane, to provide a suitable `python3` (`start_dashboard.sh`) |
| `PORT` | `8641` | UI port (`start_dashboard.sh`) |
| `SESSION` | `agent-dashboard` | tmux session name (`start_dashboard.sh`) |
| `DISCOVER_INTERVAL` | `60` | Seconds between discovery scans (`start_dashboard.sh`) |

The DB is created readable only by you. On a shared filesystem it uses
SQLite's rollback journal, not WAL, because WAL is unsafe over NFS.

## Maintenance

```bash
python3 database.py --info       # row counts
python3 database.py --prune 30   # delete history/progress older than 30 days
```

## Layout

| File | Role |
|---|---|
| `database.py` | Schema, migrations, connection helpers |
| `agent_logger.py` | Python reporter for agents |
| `dashboard_log.py` | Reporting CLI (what Claude Code sessions call) |
| `discover_agents.py` | Finds Claude Code sessions on this and other hosts; kills process trees |
| `pbs_jobs.py` | Reads the user's PBS jobs |
| `app.py` | Streamlit UI |
| `api.py` | FastAPI HTTP facade over the DB |
| `start_dashboard.sh` | tmux launcher for the UI, API and discovery |
| `demo_agents.py`, `mock_agent.py` | Fake agents for trying the dashboard |
| `claude/` | Claude Code skills and `CLAUDE.md` snippet |
| `tests/` | pytest suite |

## Tests

With the Python that has the requirements (pytest and httpx are in
`requirements.txt`):

```bash
~/venvs/dashboard/bin/python -m pytest tests
```

The suite uses its own throwaway DB (`.test_dashboard.db`) and never touches
`dashboard.db`.
