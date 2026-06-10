#!/bin/bash
SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
ROOT="$(dirname "$SCRIPT_DIR")"
LOGS="$ROOT/logs"
STOP_ALL=${1:-""}

mkdir -p "$LOGS"
[ "$STOP_ALL" = "--stop" ] && { pkill -f "xnbrief_ivt/main.py" 2>/dev/null; echo "XnBrief arrêté"; exit 0; }

export PYTHONPATH="$ROOT"
cd "$ROOT"

echo "=== XnBrief IVT - Lancement ==="
nohup python main.py \
    >> "$LOGS/xnbrief_ivt_err.log" 2>&1 &
echo "PID=$! | log: $LOGS/xnbrief_ivt_err.log"
