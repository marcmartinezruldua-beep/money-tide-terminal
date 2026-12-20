#!/bin/bash
# Starts the Money Tide engine in the background (if it isn't already running)
# and opens the dashboard. You can close this window afterwards.
cd "$(dirname "$0")"
export TIDE_HOME="$(pwd)/data"
mkdir -p data
URL="http://localhost:8765"
if curl -s -o /dev/null --max-time 2 "$URL/api/state"; then
  echo "Money Tide is already running."
else
  echo "Starting Money Tide in the background…"
  python3 -m pip install -q -r requirements.txt >/dev/null 2>&1 || python3 -m pip install -q --user -r requirements.txt >/dev/null 2>&1
  # start fully detached from this window (own session, no terminal attached)
  python3 -c 'import subprocess,sys; subprocess.Popen([sys.executable,"tide_terminal.py","--web","--no-open"], stdin=subprocess.DEVNULL, stdout=open("data/engine.log","a"), stderr=subprocess.STDOUT, start_new_session=True)'
  for i in $(seq 1 20); do curl -s -o /dev/null --max-time 1 "$URL/api/state" && break; sleep 0.5; done
fi
open "$URL"
echo "Dashboard: $URL"
echo "You can close this window. The dashboard keeps running until you restart the Mac"
echo "or double-click 'Stop Dashboard.command'."
sleep 2
osascript -e 'tell application "Terminal" to close (every window whose name contains "Open Dashboard")' >/dev/null 2>&1 &
exit 0
