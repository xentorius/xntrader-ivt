#!/usr/bin/env bash
# Lancement manuel (sans systemd) : runner + dashboard + xnbrief en arrière-plan.
#   bash scripts/start_all.sh          → démarre tout
#   bash scripts/start_all.sh --stop   → arrête tout
set -euo pipefail
cd "$(dirname "$0")/.."
ROOT="$(pwd)"
PY="$ROOT/.venv/bin/python"
mkdir -p logs

stop_all() {
    echo "── Arrêt XnTrader…"
    pkill -f "scheduler/runner.py" 2>/dev/null && echo "  runner arrêté" || echo "  runner non actif"
    pkill -f "dashboard.web.wsgi\|dashboard/web/app.py" 2>/dev/null && echo "  dashboard arrêté" || echo "  dashboard non actif"
    pkill -f "xnbrief_ivt.*main.py" 2>/dev/null && echo "  xnbrief arrêté" || echo "  xnbrief non actif"
}

if [[ "${1:-}" == "--stop" ]]; then
    stop_all
    exit 0
fi

if [[ ! -x "$PY" ]]; then
    echo "❌ venv manquant — lancez d'abord : bash scripts/setup.sh"
    exit 1
fi
if [[ ! -f .env ]]; then
    echo "❌ .env manquant — copiez .env.example vers .env et remplissez-le."
    exit 1
fi

PORT="$(grep -E '^DASHBOARD_PORT=' .env | cut -d= -f2 || true)"
PORT="${PORT:-5050}"

echo "── Démarrage runner (mode défini par XN_MODE dans .env)…"
PYTHONPATH="$ROOT" nohup "$PY" -u scheduler/runner.py --yes >> logs/runner.log 2>&1 &

echo "── Démarrage dashboard (port $PORT)…"
PYTHONPATH="$ROOT" nohup "$PY" dashboard/web/app.py >> logs/dashboard.log 2>&1 &

echo "── Démarrage xnbrief (briefings IVT)…"
( cd xnbrief_ivt && PYTHONPATH="$ROOT/xnbrief_ivt:$ROOT" nohup "$PY" -u main.py >> "$ROOT/logs/xnbrief.log" 2>&1 & )

sleep 2
echo "✅ Lancé. Dashboard : http://localhost:$PORT"
echo "Logs : tail -f logs/runner.log logs/xnbrief.log"
