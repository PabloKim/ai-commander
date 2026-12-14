#!/usr/bin/env bash
# AI-Mem single launcher for Linux and macOS (same commands as AI-Mem.bat on Windows).
#   ./ai-mem.sh              Runner + dashboard in the browser; Ctrl+C ends both
#   ./ai-mem.sh server       Runner + dashboard, no browser
#   ./ai-mem.sh dashboard    Dashboard only (free port chosen automatically)
#   ./ai-mem.sh check        Check Python/Git/AI sign-in/workspace; shows what to fix (no AI call)
#   ./ai-mem.sh probe NAME   One short real call to claude|gpt|gemini|kilo (uses one call of quota)
#   ./ai-mem.sh backup       Back up settings; ./ai-mem.sh backups; ./ai-mem.sh restore NAME
#   ./ai-mem.sh test         Run all tests; result saved to logs/
# The dashboard listens on 127.0.0.1 only. Nothing is opened to the network by this script.
set -u
cd "$(dirname "$0")" || exit 1
if [ ! -f tools/ai-collab/runner.py ]; then
  echo "[ERROR] AI-Mem Runner was not found." >&2; exit 1
fi
PY=""
for c in python3 python; do
  if command -v "$c" >/dev/null 2>&1 && "$c" -c 'import sys; sys.exit(sys.version_info < (3, 10))' 2>/dev/null; then
    PY="$c"; break
  fi
done
if [ -z "$PY" ]; then
  echo "[ERROR] Python 3.10 or newer is required (python.org, or: apt install python3 / brew install python)." >&2
  exit 1
fi
export PYTHONDONTWRITEBYTECODE=1 PYTHONIOENCODING=utf-8
CMD="${1:-run}"
case "$CMD" in
  check|probe|backup|backups|restore)
    exec "$PY" tools/ai-collab/install.py "$@" ;;
  dashboard)
    exec "$PY" tools/ai-collab/dashboard.py --open ;;
  test)
    mkdir -p logs
    LOG="logs/tests_$(hostname)_$(date +%Y%m%d_%H%M%S).txt"
    { echo "AI-Mem ai-collab tests | PC $(hostname) | commit $(git rev-parse --short HEAD 2>/dev/null) | $(date)"
      "$PY" --version
      "$PY" -m unittest discover -s tools/ai-collab/tests -p 'test_*.py'; } > "$LOG" 2>&1
    RC=$?
    tail -n 4 "$LOG"
    [ "$RC" = 0 ] && echo "[PASS] Saved: $LOG" || echo "[FAIL] Saved: $LOG"
    exit "$RC" ;;
  run|server) ;;
  *) echo "[ERROR] Unknown option \"$CMD\". Use: run, server, dashboard, check, probe, backup, backups, restore, test" >&2
     exit 2 ;;
esac
if ! command -v git >/dev/null 2>&1; then
  echo "[ERROR] Git is required (macOS: xcode-select --install, Linux: apt install git)." >&2; exit 2
fi
if [ "$CMD" = server ]; then
  exec "$PY" tools/ai-collab/supervisor.py serve
fi
OPEN=""; STOPWITH=""
if [ "$CMD" = run ]; then OPEN="--open"; STOPWITH="--stop-with-dashboard"; fi
mkdir -p logs
"$PY" tools/ai-collab/dashboard.py $OPEN >> logs/dashboard.log 2>&1 &
DASH=$!
trap 'kill "$DASH" 2>/dev/null; exit 130' INT TERM
while true; do
  # Settings backup before each update (unchanged settings are not copied again; never blocks).
  "$PY" tools/ai-collab/install.py backup --label update --quiet >/dev/null 2>&1
  if ! git pull --ff-only --quiet; then
    echo "[WAIT] $(date) Cannot fast-forward AI-Mem; local files preserved. Retry in 5 min."
    sleep 300; continue
  fi
  echo "AI-Mem Runner started $(date). Stop with Ctrl+C."
  "$PY" tools/ai-collab/runner.py watch --interval 120 $STOPWITH
  RC=$?
  case "$RC" in
    0) kill "$DASH" 2>/dev/null; exit 0 ;;
    130) kill "$DASH" 2>/dev/null; exit 130 ;;
    3) echo "[UPDATE] $(date) New Runner code on main. Restarting now." ;;
    *) echo "[RESTART] $(date) Runner exited with code $RC. Restart in 5 min."; sleep 300 ;;
  esac
done
