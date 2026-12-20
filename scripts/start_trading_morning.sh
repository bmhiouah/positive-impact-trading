#!/usr/bin/env bash
# Start the local paper cockpit. Never stop a listener or start the algo.
set -euo pipefail
umask 077
ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$ROOT"
PYTHON="${PIT_PYTHON:-$HOME/miniconda3/envs/py314/bin/python}"
PORT="${PIT_COCKPIT_PORT:-8501}"
[[ "$PORT" =~ ^[1-9][0-9]{0,4}$ && "$PORT" -lt 65536 ]] || exit 2
URL="http://127.0.0.1:$PORT/"
LOG_DIR="${TMPDIR:-/tmp}/positive-impact-trading"
mkdir -p "$LOG_DIR"
LOG="$LOG_DIR/cockpit-$PORT.log"
STAMP="$LOG_DIR/cockpit-$PORT.instance"
REV="$(git -C "$ROOT" rev-parse --verify HEAD)"
APP="$ROOT/marketmind/cockpit/app.py"

listener() {
  /usr/sbin/lsof -nP -t -iTCP:"$PORT" -sTCP:LISTEN 2>/dev/null | sort -u || true
}

matches() {
  local pid="$1" command
  [[ "$pid" =~ ^[0-9]+$ && -f "$STAMP" ]] || return 1
  [[ "$(cat "$STAMP")" == "$pid $REV $ROOT" ]] || return 1
  command="$(ps -p "$pid" -o command=)" || return 1
  [[ "$command" == *" -m streamlit run $APP --server.port $PORT "* ]]
}

pid="$(listener)"
if [[ -n "$pid" ]]; then
  if ! matches "$pid"; then
    echo "Port $PORT is occupied by a different or unverified process. Left it running."
    exit 1
  fi
  echo "Reusing cockpit $pid at revision ${REV:0:8}"
else
  [[ -x "$PYTHON" && -f "$APP" ]] || { echo "Check PIT_PYTHON and the checkout."; exit 1; }
  export PIT_COCKPIT_REV="$REV"
  unset PIT_OFFLINE_AUDIT PIT_AUDIT_DB
  nohup "$PYTHON" -m streamlit run "$APP" --server.port "$PORT" \
    --server.address 127.0.0.1 --server.headless true --server.fileWatcherType none \
    --browser.gatherUsageStats false </dev/null >>"$LOG" 2>&1 &
  pid=$!
  disown || true
  for ((i = 0; i < 45; i++)); do
    [[ "$(listener)" == "$pid" ]] && break
    kill -0 "$pid" 2>/dev/null || break
    sleep 1
  done
  if [[ "$(listener)" != "$pid" ]]; then
    echo "Cockpit could not open port $PORT. See $LOG"
    exit 1
  fi
  printf '%s %s %s\n' "$pid" "$REV" "$ROOT" >"$STAMP"
  echo "Started cockpit $pid at revision ${REV:0:8}"
fi

matches "$pid" && [[ "$(listener)" == "$pid" ]] || exit 1
# Test the Streamlit health endpoint only. Do not probe the broker's socket.
curl --noproxy '*' --fail --silent --max-time 5 "${URL}_stcore/health" >/dev/null
GATEWAY="${PIT_GATEWAY_APP:-$HOME/Applications/IB Gateway 10.51/IB Gateway 10.51.app}"
if [[ "${PIT_OPEN_GATEWAY:-1}" == 1 && -z "${PIT_PREVIOUS_COCKPIT_PID:-}" && -d "$GATEWAY" ]] &&
    ! /usr/sbin/lsof -nP -iTCP:4002 -sTCP:LISTEN >/dev/null 2>&1; then
  open "$GATEWAY"
fi
echo "Opening $URL · Start algo requires a separate click."
open "$URL"
