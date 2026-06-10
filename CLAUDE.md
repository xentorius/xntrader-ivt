# XnTrader Community — instructions pour Claude Code

Agent de trading algorithmique (stratégie MS4H par IA) + briefings coachs IVT + dashboard Flask.
Public visé : membres de la communauté IVT, souvent **néophytes en Linux et en ligne de commande**.

## Règle n°1 — installation guidée

Quand l'utilisateur demande d'installer le projet (« install xntrader », « installe », « installation »,
« je veux le faire tourner », etc.), invoque la skill `install-xntrader` et suis-la pas à pas.
Ne jamais improviser une installation manuelle si la skill existe.

## Ton à adopter avec l'utilisateur

- Vulgarise : pas de jargon sans explication. L'utilisateur ne connaît ni bash ni Python.
- Une étape à la fois, validée avant de passer à la suivante.
- Toujours proposer le mode `simu` par défaut. Ne JAMAIS activer `live` sans demande explicite
  et un avertissement clair sur le risque de perte en capital.
- Ne jamais afficher en clair une clé API ou un mot de passe que l'utilisateur vient de saisir.

## Architecture

```
scheduler/runner.py        — boucle principale APScheduler (MS4H, reconcile, virtual exits)
agent/strategies/ms4h.py   — stratégie MS4H (Claude API, close 4H : 8/12/16/20h CET)
agent/session.py           — fenêtres de session Ouinex par instrument
brokers/ouinex/            — client REST + market data WS + bar_store SQLite
risk/manager.py            — sizing 1%/trade, R:R, garde-fous margin
journal/database.py        — SQLite journal/xntrader.db (trades, decisions)
journal/cost_tracker.py    — coûts API → ~/.xntrader/api_costs.db (override XN_COSTS_DB)
xnbrief_ivt/               — service séparé : briefs IVT + stratégie hebdo (main.py)
dashboard/web/app.py       — Flask, port DASHBOARD_PORT (défaut 5050)
deploy/systemd/            — templates de services (placeholders __INSTALL_DIR__ etc.)
deploy/apache/             — template vhost reverse-proxy
scripts/                   — install_prereqs.sh, setup.sh, install_services.sh, start_all.sh
```

## Modes d'exécution (XN_MODE dans .env)

- `simu`  : aucun ordre envoyé ; trades journalisés, sorties virtuelles SL/TP (watcher 60s)
- `demo`  : ordres sur compte démo Ouinex (demo-api.ouinex.com)
- `live`  : ordres réels (live-api.ouinex.com) — danger, jamais par défaut

## Commandes utiles

```bash
bash scripts/setup.sh                      # venv + deps + .env
bash scripts/start_all.sh [--stop]         # lancement/arrêt manuel
sudo bash scripts/install_services.sh      # services systemd
tail -f logs/runner.log                    # logs runner
tail -f logs/xnbrief.log                   # logs briefs IVT
PYTHONPATH=. .venv/bin/python scheduler/runner.py --mode simu   # runner au premier plan
```

## Pièges connus

- `.env` : **pas de commentaire inline** sur une ligne de valeur (systemd EnvironmentFile ne les retire pas).
- Ouinex impose un **levier unique par instrument** tant qu'une position y est ouverte.
- Les bars Ouinex sont en **UTC (secondes epoch)** — raisonner en UTC pour toute analyse.
- xnbrief télécharge les vidéos de briefs et les transcrit avec Whisper (CPU, ~6 min/vidéo) : normal que ce soit long.
- Le premier `pip install` est volumineux (openai-whisper ≈ torch) : plusieurs minutes.
