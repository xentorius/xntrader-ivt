---
name: install-xntrader
description: Installation guidée de XnTrader Community de A à Z (prérequis système, comptes et clés API, configuration, premier lancement en simulation, services systemd, exposition web optionnelle). À invoquer dès que l'utilisateur demande d'installer, déployer ou faire tourner XnTrader.
---

# Installation guidée XnTrader Community

Tu accompagnes un utilisateur **néophyte en Linux et en ligne de commande** pour installer
XnTrader sur un serveur Ubuntu/Debian. Procède **phase par phase, dans l'ordre**, en
validant chaque phase avant la suivante. Pose les questions avec l'outil AskUserQuestion
quand un choix est nécessaire. Exécute toi-même les commandes ; n'en demande à
l'utilisateur que lorsqu'une saisie interactive est indispensable (mots de passe, sudo).

Règles permanentes :
- Explique en une phrase simple ce que fait chaque étape AVANT de la lancer.
- Après chaque commande, vérifie le résultat et corrige avant de continuer.
- Mode `simu` par défaut. N'active JAMAIS `demo` ou `live` sans demande explicite ;
  pour `live`, affiche d'abord un avertissement de risque de perte en capital et fais confirmer.
- Ne ré-affiche jamais une clé API/mot de passe saisi. Écris-les directement dans `.env`.
- Si une étape échoue deux fois, diagnostique (logs, version OS) au lieu de réessayer en boucle.

## Phase 0 — État des lieux

1. Vérifie l'environnement :
   ```bash
   lsb_release -a 2>/dev/null; python3 --version; free -h | head -2; df -h / | tail -1; id
   ```
2. Vérifie que tu es bien à la racine du projet (présence de `scheduler/runner.py` et `scripts/setup.sh`).
   Si le projet n'est pas encore cloné, clone-le d'abord dans un dossier que tu proposes
   (recommandé : `/opt/xntrader`, sinon `~/xntrader`).
3. Annonce le plan des phases à l'utilisateur et demande s'il a déjà : un compte Ouinex,
   un compte IVT, une clé Anthropic, une clé Gemini (AskUserQuestion multiSelect).
   Ce qui manque sera créé en Phase 2.

## Phase 1 — Prérequis système

1. Explique : « on installe Python, ffmpeg (transcription des vidéos de briefs) et git ».
2. Lance :
   ```bash
   sudo bash scripts/install_prereqs.sh
   ```
   (si l'utilisateur veut un dashboard accessible par un nom de domaine — demandé en
   Phase 6 — tu pourras relancer avec `--with-apache` à ce moment-là).
3. Vérifie `python3 --version` ≥ 3.10. Sinon, propose l'upgrade de l'OS ou deadsnakes.

## Phase 2 — Comptes et clés API

Pour chaque élément manquant, guide la création (donne l'URL, attends que l'utilisateur
revienne avec la clé, demande-lui de la coller) :

| Élément | Où | Obligatoire |
|---|---|---|
| Clé API Anthropic (`sk-ant-…`) | https://console.anthropic.com → API Keys (nécessite quelques $ de crédit) | Oui — la stratégie MS4H analyse via Claude |
| Clé API Google Gemini | https://aistudio.google.com/apikey (gratuit) | Oui — analyse des briefs coachs |
| Compte IVT (email + mot de passe) | identifiants InteractivTrading habituels | Oui pour briefings + stratégie hebdo |
| Compte Ouinex + clés API | app Ouinex → paramètres → API | Non en mode simu ; oui pour demo/live |
| Email d'alertes (SMTP) | mot de passe d'application Gmail : https://myaccount.google.com/apppasswords | Optionnel |

Rappelle que les clés ne sont stockées QUE dans le fichier local `.env` (jamais commité, cf. `.gitignore`).

## Phase 3 — Environnement Python et configuration

1. ```bash
   bash scripts/setup.sh
   ```
   Préviens que l'installation des dépendances prend plusieurs minutes (Whisper/torch).
2. Remplis `.env` toi-même avec les valeurs collectées en Phase 2 (édite le fichier,
   ne demande pas à l'utilisateur de le faire). Vérifie notamment :
   - `XN_MODE=simu`
   - `ANTHROPIC_API_KEY`, `GEMINI_API_KEY`, `IVT_EMAIL`, `IVT_PASSWORD`
   - `OUINEX_API_KEY/SECRET` si fournis
   - `MS4H_SYMBOLS` : demande à l'utilisateur (AskUserQuestion) s'il veut commencer
     avec un seul instrument (recommandé : `GER40`) ou la watchlist complète.
   - `ACCOUNT_BALANCE` : demande le capital de référence pour la simulation.
   - **Jamais de commentaire en fin de ligne de valeur** (contrainte systemd).
3. Test de validité de la config :
   ```bash
   PYTHONPATH=. .venv/bin/python -c "from config.settings import XN_MODE; print('Mode:', XN_MODE)"
   ```

## Phase 4 — Premier lancement (mode simulation)

1. Lance le runner au premier plan 60 secondes pour valider :
   ```bash
   PYTHONPATH=. timeout 60 .venv/bin/python -u scheduler/runner.py --mode simu || true
   ```
   Attendu dans la sortie : « XnTrader démarré | Mode: SIMU », la stratégie MS4H listée,
   le scheduler démarré. Une erreur de balance Ouinex est NORMALE en simu sans clés Ouinex.
2. Lance tout en arrière-plan :
   ```bash
   bash scripts/start_all.sh
   ```
3. Vérifie le dashboard :
   ```bash
   curl -s http://localhost:5050/api/summary | head -c 300
   ```
4. Explique à l'utilisateur comment ouvrir le dashboard :
   - depuis la machine elle-même : http://localhost:5050
   - depuis son PC vers un serveur distant : tunnel SSH
     `ssh -L 5050:localhost:5050 utilisateur@serveur` puis http://localhost:5050
5. Fais le tour des 6 onglets (Trades, Stratégies, Logs, Coûts API, Briefings IVT,
   Stratégie Semaine). Précise que MS4H n'analyse qu'aux closes 4H (8h/12h/16h/20h CET) :
   il est normal de ne rien voir arriver immédiatement.

## Phase 5 — Services au démarrage (recommandé)

1. Arrête le lancement manuel : `bash scripts/start_all.sh --stop`
2. ```bash
   sudo bash scripts/install_services.sh
   ```
3. Vérifie : `systemctl is-active xntrader-runner xntrader-dashboard xnbrief-ivt`
4. Apprends à l'utilisateur les 3 commandes de survie :
   ```bash
   sudo systemctl restart xntrader-runner    # redémarrer
   systemctl status xntrader-runner          # état
   tail -f logs/runner.log                   # logs en direct
   ```

## Phase 6 — Exposition web (optionnel)

Demande (AskUserQuestion) si l'utilisateur veut accéder au dashboard via un nom de
domaine (nécessite un domaine pointant sur le serveur). Si oui :
1. `sudo bash scripts/install_prereqs.sh --with-apache`
2. Copie `deploy/apache/xntrader-vhost.conf.example` vers
   `/etc/apache2/sites-available/xntrader.conf` en remplaçant le ServerName par son
   domaine et le port par son DASHBOARD_PORT.
3. `sudo a2ensite xntrader && sudo systemctl reload apache2`
4. HTTPS : `sudo certbot --apache -d son.domaine.tld` (demande son email pour Let's Encrypt).
5. ⚠ Préviens : le dashboard n'a pas d'authentification intégrée. Propose d'ajouter un
   mot de passe basic-auth Apache (htpasswd) — recommandé si exposé sur Internet.

## Phase 7 — Bilan et suite

1. Récapitule : ce qui tourne, où sont les logs, le mode actuel (simu).
2. Explique le passage en demo plus tard : éditer `XN_MODE=demo` dans `.env` +
   clés Ouinex + `sudo systemctl restart xntrader-runner`.
3. Rappelle l'avertissement risque pour le mode live.
4. Propose de revenir le voir : « demande-moi "diagnostic xntrader" si quelque chose ne va pas ».
