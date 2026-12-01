#!/usr/bin/env bash
# Start (or attach to) the dashboard in a persistent tmux session.
#   ./start_dashboard.sh            # start on port 8501
#   PORT=8642 ./start_dashboard.sh
#   ./start_dashboard.sh stop
set -euo pipefail
DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
SESSION="${SESSION:-agent-dashboard}"
PORT="${PORT:-8501}"

if [[ "${1:-}" == "stop" ]]; then
    tmux kill-session -t "$SESSION" && echo "stopped $SESSION"; exit 0
fi

if tmux has-session -t "$SESSION" 2>/dev/null; then
    echo "Session '$SESSION' already running on $(hostname). Attach with: tmux attach -t $SESSION"
    exit 0
fi

tmux new-session -d -s "$SESSION" -c "$DIR" bash -lc "
  cd \"$DIR\"
  python3 database.py
  while true; do
    streamlit run app.py --server.port $PORT --server.address 127.0.0.1 --server.headless true \
      --browser.gatherUsageStats false
    echo 'streamlit exited; restarting in 5 s (Ctrl-C to stop)'; sleep 5
  done"

# Second pane: HTTP API
tmux split-window -d -t "$SESSION" -c "$DIR" bash -lc "
  cd \"$DIR\"
  while true; do
    uvicorn api:app --host \"\${DASHBOARD_API_BIND:-127.0.0.1}\" --port \"\${DASHBOARD_API_PORT:-8502}\"
    echo 'api exited; restarting in 5 s'; sleep 5
  done"

# Third pane: agent discovery loop (this host, plus any in DASHBOARD_NODES)
tmux split-window -d -t "$SESSION" -c "$DIR" bash -lc "
  cd \"$DIR\"
  python3 discover_agents.py --loop ${DISCOVER_INTERVAL:-60}; read -p 'discover exited'"

echo "Dashboard starting in tmux session '$SESSION' on $(hostname):$PORT (API on ${DASHBOARD_API_PORT:-8502})"
echo "From your workstation:  ssh -N -L $PORT:localhost:$PORT $(hostname)   then open http://localhost:$PORT"
