#!/usr/bin/env bash
# Start (or attach to) the dashboard in a persistent tmux session.
#   ./start_dashboard.sh            # start on port 8501
#   PORT=8642 ./start_dashboard.sh
#   ./start_dashboard.sh stop
#
# Each pane is a login shell running `python3`. If that python3 lacks the
# requirements, DASHBOARD_SETUP is run first in every pane, e.g.
#   DASHBOARD_SETUP='source ~/venvs/dashboard/bin/activate' ./start_dashboard.sh
#   DASHBOARD_SETUP='module load python' ./start_dashboard.sh
set -euo pipefail
DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
SESSION="${SESSION:-agent-dashboard}"
PORT="${PORT:-8501}"
SETUP="${DASHBOARD_SETUP:-}"

# Panes get their environment from the tmux server, which may predate this
# shell, so pass every DASHBOARD_* variable set here into each pane.
for var in $(compgen -v | grep '^DASHBOARD_' || true); do
    SETUP="export $var=$(printf '%q' "${!var}")
$SETUP"
done

if [[ "${1:-}" == "stop" ]]; then
    tmux kill-session -t "$SESSION" && echo "stopped $SESSION"; exit 0
fi

if tmux has-session -t "$SESSION" 2>/dev/null; then
    echo "Session '$SESSION' already running on $(hostname). Attach with: tmux attach -t $SESSION"
    exit 0
fi

# Check, in the same environment the panes get, that python3 can run the UI and API.
if ! problem=$(bash -lc "$SETUP
python3 - <<'PY'
import sys
if sys.version_info < (3, 9):
    sys.exit('%s is Python %s; the UI and API need Python >= 3.9' % (sys.executable, sys.version.split()[0]))
missing = []
for mod in ('streamlit', 'uvicorn', 'fastapi', 'pandas', 'requests'):
    try:
        __import__(mod)
    except Exception as e:
        missing.append('%s (%s)' % (mod, e))
if missing:
    sys.exit('%s cannot import: %s' % (sys.executable, '; '.join(missing)))
PY" 2>&1 >/dev/null); then
    cat >&2 <<EOF
error: the dashboard panes cannot run the UI and API:
  $(printf '%s\n' "$problem" | tail -n 1)

The panes run 'python3' in a login shell (after DASHBOARD_SETUP, if set).
Give them a Python >= 3.9 that has the requirements. With a virtualenv:
  <python3.9+> -m venv ~/venvs/dashboard
  ~/venvs/dashboard/bin/python -m pip install -r requirements.txt
  DASHBOARD_SETUP='source ~/venvs/dashboard/bin/activate' $0
Or, if an environment module provides a suitable Python and packages:
  DASHBOARD_SETUP='module load <python-module>' $0
EOF
    exit 1
fi

tmux new-session -d -s "$SESSION" -c "$DIR" bash -lc "$SETUP
  cd \"$DIR\"
  python3 database.py
  while true; do
    python3 -m streamlit run app.py --server.port $PORT --server.address 127.0.0.1 --server.headless true \
      --browser.gatherUsageStats false
    echo 'streamlit exited; restarting in 5 s (Ctrl-C to stop)'; sleep 5
  done"

# Second pane: HTTP API
tmux split-window -d -t "$SESSION" -c "$DIR" bash -lc "$SETUP
  cd \"$DIR\"
  while true; do
    python3 -m uvicorn api:app --host \"\${DASHBOARD_API_BIND:-127.0.0.1}\" --port \"\${DASHBOARD_API_PORT:-8502}\"
    echo 'api exited; restarting in 5 s'; sleep 5
  done"

# Third pane: agent discovery loop (this host, plus any in DASHBOARD_NODES)
tmux split-window -d -t "$SESSION" -c "$DIR" bash -lc "$SETUP
  cd \"$DIR\"
  python3 discover_agents.py --loop ${DISCOVER_INTERVAL:-60}; read -p 'discover exited'"

echo "Dashboard starting in tmux session '$SESSION' on $(hostname):$PORT (API on ${DASHBOARD_API_PORT:-8502})"
echo "From your workstation:  ssh -N -L $PORT:localhost:$PORT $(hostname)   then open http://localhost:$PORT"
