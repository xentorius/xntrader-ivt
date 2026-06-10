#!/usr/bin/env bash
# Prépare l'environnement Python du projet (venv + dépendances + .env).
# À lancer SANS sudo, depuis la racine du projet :
#   bash scripts/setup.sh
set -euo pipefail
cd "$(dirname "$0")/.."

if [[ ! -d .venv ]]; then
    echo "── Création du virtualenv .venv…"
    python3 -m venv .venv
fi

echo "── Installation des dépendances Python (openai-whisper est volumineux, comptez quelques minutes)…"
.venv/bin/pip install --upgrade pip -q
.venv/bin/pip install -r requirements.txt

mkdir -p logs journal xnbrief_ivt/journal xnbrief_ivt/logs

if [[ ! -f .env ]]; then
    cp .env.example .env
    echo "── .env créé depuis .env.example — ÉDITEZ-LE avant de lancer : nano .env"
else
    echo "── .env existant conservé."
fi

echo "✅ Setup terminé."
echo "Prochaines étapes :"
echo "  1. nano .env            (clés API Anthropic/Gemini, compte Ouinex, compte IVT)"
echo "  2. bash scripts/start_all.sh           (lancement manuel)"
echo "     ou sudo bash scripts/install_services.sh   (services systemd au boot)"
