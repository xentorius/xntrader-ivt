# XnBrief IVT — Agrégateur de Briefings Coaches

Récupère, transcrit et analyse les briefings quotidiens des coaches IVT
publiés sur https://app.interactivtrading.com/notification.

## Sources

| Source | API | Filtre |
|--------|-----|--------|
| Vidéos briefing | `ivtadmin.interactivtrading.com/api/platform-replays` | titre contient "brief" |
| Articles texte | `ivtadmin.interactivtrading.com/api/landing-articles` | titre contient "brief" |

## Architecture

```
ivt/
  notifications.py  — fetch platform-replays + landing-articles, filtre briefings
  video.py          — extraction transcript SproutVideo (yt-dlp + Whisper)
ai/
  brief_analyzer.py — LLM (Gemini Flash par défaut, IVT_BRIEF_MODEL) : résumé + biais + niveaux + scénarios
journal/
  brief_db.py       — SQLite briefs.db
  briefs.db         — base de données (créée automatiquement)
main.py             — scheduler async (polling toutes les 15 min)
scripts/
  start_xnbrief.sh  — script de lancement bash
```

## Extraction vidéo (SproutVideo)

1. **yt-dlp** — tente d'extraire les sous-titres automatiques (VTT/SRT)
2. **Whisper** — si pas de sous-titres : télécharge l'audio + transcrit localement
3. **Fallback** — chaîne vide si toutes les tentatives échouent

**Prérequis** : `ffmpeg` dans le PATH système (pour l'extraction audio).

## Données extraites par Claude (BriefAnalysis)

```json
{
  "summary": "Résumé 3-5 lignes",
  "bias": { "DAX": "HAUSSIER", "NAS": "BAISSIER", ... },
  "key_levels": { "DAX": { "support": [], "resistance": [], "zones": [] } },
  "scenario_main": "Description du scénario principal",
  "scenario_alt": "Scénario en cas d'invalidation",
  "watchpoints": ["news importantes", "horaires clés"],
  "indices_covered": ["DAX", "NAS"],
  "key_news": "événements macro mentionnés"
}
```

## Dashboard Flask (onglet Briefings IVT)

Intégré dans le dashboard principal XnTrader (http://localhost:5050).

**Filtres** : période (1/3/7/30 jours), coach, indice, catégorie.

**API endpoints** :
```
GET /api/briefs?days=7&coach=benj&index=DAX&category=Indices
GET /api/briefs/today
```

## Commandes

```bash
# Lancer (depuis la racine XnTrader)
PYTHONPATH=xnbrief_ivt python xnbrief_ivt/main.py

# Via PowerShell
.\xnbrief_ivt\scripts\start_xnbrief.ps1

# Test ponctuel
PYTHONPATH=xnbrief_ivt python -c "
import asyncio
from ivt.notifications import fetch_all_briefs
briefs = asyncio.run(fetch_all_briefs())
for b in briefs[:3]: print(b.title, b.date, b.coach)
"
```

## Variables d'environnement (.env)

```env
ANTHROPIC_API_KEY=sk-ant-...
IVT_AUTH_TOKEN=eyJhbGci...   # même token que copytrader_ivt
BRIEF_POLL_MINUTES=15
WHISPER_MODEL=small          # tiny / base / small / medium / large
WHISPER_LANG=fr
```

## Notes techniques

- `platform-replays` : API Strapi (ivtadmin) — nécessite le JWT IVT
- `source_id` unique = `replay:<id>` ou `article:<id>` — évite les doublons
- Positions chat sans clôture: TTL 24h dans copytrader_ivt (non applicable ici)
- SproutVideo ne fournit pas toujours des sous-titres auto → Whisper requis
