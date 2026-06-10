#!/usr/bin/env bash
# Installe les services systemd (runner + dashboard + xnbrief) pour un
# démarrage automatique au boot. À lancer avec sudo depuis la racine :
#   sudo bash scripts/install_services.sh [utilisateur]
# [utilisateur] : compte Linux qui exécute les services (défaut : $SUDO_USER)
set -euo pipefail
cd "$(dirname "$0")/.."
INSTALL_DIR="$(pwd)"
RUN_USER="${1:-${SUDO_USER:-$USER}}"
DASHBOARD_PORT="$(grep -E '^DASHBOARD_PORT=' .env 2>/dev/null | cut -d= -f2 || true)"
DASHBOARD_PORT="${DASHBOARD_PORT:-5050}"

if [[ $EUID -ne 0 ]]; then
    echo "❌ Lancez ce script avec sudo."
    exit 1
fi

echo "── Installation des units systemd (user=$RUN_USER, dir=$INSTALL_DIR, port=$DASHBOARD_PORT)…"
for unit in xntrader-runner xntrader-dashboard xnbrief-ivt; do
    sed -e "s|__INSTALL_DIR__|$INSTALL_DIR|g" \
        -e "s|__RUN_USER__|$RUN_USER|g" \
        -e "s|__DASHBOARD_PORT__|$DASHBOARD_PORT|g" \
        "deploy/systemd/${unit}.service" > "/etc/systemd/system/${unit}.service"
done

systemctl daemon-reload
systemctl enable xntrader-runner xntrader-dashboard xnbrief-ivt

echo "── Démarrage des services…"
systemctl restart xntrader-dashboard xnbrief-ivt xntrader-runner

sleep 2
systemctl --no-pager --legend=false list-units 'xntrader-*' 'xnbrief-*' || true
echo "✅ Services installés. Dashboard : http://localhost:$DASHBOARD_PORT"
echo "Logs : tail -f $INSTALL_DIR/logs/runner.log"
