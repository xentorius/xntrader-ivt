#!/usr/bin/env bash
# Installe les prérequis système (Ubuntu/Debian). À lancer avec sudo :
#   sudo bash scripts/install_prereqs.sh [--with-apache]
set -euo pipefail

if [[ $EUID -ne 0 ]]; then
    echo "❌ Lancez ce script avec sudo : sudo bash scripts/install_prereqs.sh"
    exit 1
fi

echo "── Mise à jour des paquets…"
apt-get update -qq

echo "── Installation : python3, venv, pip, git, ffmpeg (transcription vidéo), sqlite3…"
apt-get install -y -qq python3 python3-venv python3-pip git ffmpeg sqlite3 curl

if [[ "${1:-}" == "--with-apache" ]]; then
    echo "── Installation Apache + certbot (exposition web du dashboard)…"
    apt-get install -y -qq apache2 certbot python3-certbot-apache
    a2enmod proxy proxy_http >/dev/null
    systemctl reload apache2
fi

echo "✅ Prérequis installés."
python3 --version
ffmpeg -version | head -1
