<p align="center">
  <img width="180" alt="logo" src="https://github.com/user-attachments/assets/e637d8e1-8b6f-4496-853e-079527038608" />

</p>

# XnTrader Community

[![Licence AGPL-3.0](https://img.shields.io/badge/licence-AGPL--3.0-blue.svg)](LICENSE)
[![CI](https://github.com/xentorius/xntrader-ivt/actions/workflows/ci.yml/badge.svg)](https://github.com/xentorius/xntrader-ivt/actions/workflows/ci.yml)
[![Wiki](https://img.shields.io/badge/docs-wiki-brightgreen.svg)](https://github.com/xentorius/xntrader-ivt/wiki)

Agent de trading algorithmique open-source pour la communauté **IVT** (InteractivTrading).

📖 **Documentation : [le wiki](https://github.com/xentorius/xntrader-ivt/wiki)** — présentation,
[la stratégie MS4H](https://github.com/xentorius/xntrader-ivt/wiki/La-stratégie-MS4H),
[créer sa première stratégie](https://github.com/xentorius/xntrader-ivt/wiki/Créer-sa-première-stratégie),
[contribuer](https://github.com/xentorius/xntrader-ivt/wiki/Contribuer-et-donner-son-feedback).

Il exécute la stratégie **MS4H** (analyse multi-timeframe 4H/15M par IA Claude) sur indices
et forex via le broker **Ouinex**, agrège les **briefings des coachs IVT**, génère une
**stratégie de la semaine** par IA, et fournit un **dashboard web** complet : trades, P&L,
briefings, coûts API et logs.

> ⚠️ **Avertissement** : le trading sur CFD comporte un risque élevé de perte en capital.
> Ce logiciel est fourni à titre éducatif, sans aucune garantie (licence AGPL-3.0).
> Commencez TOUJOURS en mode `simu` (aucun ordre réel), puis `demo`, avant d'envisager le mode `live`.

---

## Installation guidée avec Claude Code (recommandé — aucune connaissance Linux requise)

L'installation est accompagnée de A à Z par une IA qui vous pose des questions
et exécute les commandes pour vous.

1. **Installez Claude Code** (l'assistant en ligne de commande d'Anthropic) :
   suivez https://claude.com/claude-code — sur Ubuntu :
   ```bash
   curl -fsSL https://claude.ai/install.sh | bash
   ```
2. **Clonez ce projet** :
   ```bash
   git clone https://github.com/xentorius/xntrader-ivt.git
   cd xntrader-ivt
   ```
3. **Lancez Claude Code et tapez** :
   ```
   claude
   ```
   puis dans l'invite :
   ```
   install xntrader
   ```

Claude vous guide alors pas à pas : prérequis système, comptes et clés API
(Anthropic, Google Gemini, Ouinex, IVT), configuration, premier lancement en mode
simulation, services au démarrage, et — en option — exposition web du dashboard
avec Apache et certificat HTTPS.

## Installation manuelle (utilisateurs avancés)

```bash
sudo bash scripts/install_prereqs.sh     # paquets système (python3, ffmpeg…)
bash scripts/setup.sh                    # venv + dépendances + .env
nano .env                                # clés API et comptes (voir .env.example)
bash scripts/start_all.sh                # lancement manuel
# ou, pour des services au boot :
sudo bash scripts/install_services.sh
```

Dashboard : http://localhost:5050

## Ce que contient le projet

| Composant | Rôle |
|---|---|
| `scheduler/runner.py` | Boucle principale : stratégie MS4H + gestion du risque + journal |
| `agent/strategies/ms4h.py` | MS4H : analyse 4H/15M via Claude, signaux BUY/SELL/WAIT |
| `brokers/ouinex/` | Client REST + données de marché temps réel Ouinex |
| `xnbrief_ivt/` | Récupération + analyse IA des briefings coachs IVT, stratégie hebdo |
| `dashboard/web/` | Dashboard Flask : Trades, Stratégies, Logs, Coûts API, Briefings IVT, Stratégie Semaine |
| `journal/` | Journal SQLite des trades/décisions + suivi des coûts API |

## La stratégie MS4H en bref

- Analyse uniquement dans les **15 minutes suivant chaque close de bougie 4H** (8h/12h/16h/20h CET)
- Structure de marché 4H (HH/HL vs LH/LL) + confluences (EMA20, S/R, RSI, MACD), entrée confirmée sur 15M
- Filtres : confiance IA ≥ 8/10, R:R ≥ 2.5, max 2 positions, arrêt après 2 pertes consécutives
- Exécution en 2 tranches : TP1 puis TP2, avec **SL ramené au point d'entrée** (breakeven) quand TP1 est atteint
- Cooldown progressif après stop-loss pour éviter le sur-trading en range

## Modes d'exécution

| Mode | Ordres envoyés | Pour qui |
|---|---|---|
| `simu` | Aucun — trades simulés et journalisés, sorties SL/TP virtuelles | **Démarrage recommandé** |
| `demo` | Compte démo Ouinex (argent fictif) | Validation réelle sans risque |
| `live` | Compte réel Ouinex | Uniquement en connaissance de cause |

Le mode se change dans `.env` (`XN_MODE=simu`) puis `sudo systemctl restart xntrader-runner`.

## Prérequis et comptes nécessaires

- **Serveur Linux** Ubuntu 22.04+ (ou Debian) — un petit VPS 2 Go RAM suffit
- **Clé API Anthropic** (stratégie MS4H + synthèse hebdo) — https://console.anthropic.com
- **Clé API Google Gemini** (analyse des briefs, quasi gratuit) — https://aistudio.google.com/apikey
- **Compte Ouinex** + clés API (modes demo/live uniquement)
- **Compte IVT** (identifiants InteractivTrading, pour les briefings coachs)

## Licence

[AGPL-3.0](LICENSE) — vous pouvez utiliser, modifier et redistribuer ce logiciel,
à condition de republier vos modifications sous la même licence, y compris si vous
l'exposez comme service en ligne.
