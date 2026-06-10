"""
Synthèse hebdomadaire des briefings coachs IVT par instrument.

Charge les briefs des N derniers jours, demande à Claude une recommandation par
instrument (indices / forex / crypto BTC+ETH) — direction + niveaux clés sans SL/TP
précis pour rester prudent.

Cache SQLite TTL 1h dans la table `weekly_strategy` de briefs.db.
"""
import json
import os
import sqlite3
import time
from datetime import datetime, timezone, timedelta
from pathlib import Path
from typing import Optional

import anthropic
from loguru import logger

DB_PATH    = Path(__file__).parent.parent / "journal" / "briefs.db"
_CACHE_TTL = 3600  # 1 heure

INDICES = ["DAX", "NAS", "SPX", "DOW", "FTSE", "CAC"]
FOREX   = ["EURUSD", "GBPUSD", "USDJPY", "USDCHF", "AUDUSD", "EURCAD", "GBPJPY"]
CRYPTO  = ["BTC", "ETH"]   # autres ignorés explicitement

_MODEL  = "claude-sonnet-4-6"
_client_cache: Optional[anthropic.Anthropic] = None


def _get_client() -> anthropic.Anthropic:
    """Lazy init pour que ANTHROPIC_API_KEY soit lu après load_dotenv."""
    global _client_cache
    if _client_cache is None:
        key = os.getenv("ANTHROPIC_API_KEY", "")
        if not key:
            raise RuntimeError("ANTHROPIC_API_KEY manquant — voir .env racine")
        _client_cache = anthropic.Anthropic(api_key=key)
    return _client_cache

_SYSTEM = """\
Tu es un analyste trading senior. Tu reçois un agrégat de briefings publiés par
plusieurs coachs IVT au cours des derniers jours. Tu produis une synthèse
"vue de la semaine" par instrument, prudente et factuelle.

Règles :
- Ne propose PAS de SL/TP précis (trop risqué sans contexte intraday).
- Donne une direction (ACHAT / VENTE / NEUTRE) consensus.
- Indique le consensus sous forme "<n>/<total>" coachs alignés.
- Niveaux clés : 2-4 zones support/résistance majeures (chiffres uniquement, sans plus).
- Justification : 1-2 phrases factuelles citant les coachs si possible.
- Si un instrument n'est pas évoqué : direction NEUTRE, consensus 0/N, key_levels [].

Tu réponds UNIQUEMENT en JSON valide, sans markdown ni commentaire.\
"""

_PROMPT_TEMPLATE = """\
Voici les briefings IVT des {n_days} derniers jours ({n_briefs} briefings de {n_coaches} coachs).

INSTRUMENTS À COUVRIR (ne pas en ajouter d'autres) :
- Indices  : {indices}
- Forex    : {forex}
- Crypto   : {crypto}

BRIEFINGS :
{briefs_block}

Réponds avec ce JSON strict :
{{
  "generated_at": "<ISO 8601 UTC>",
  "lookback_days": {n_days},
  "indices": [
    {{"ticker": "DAX", "direction": "ACHAT" | "VENTE" | "NEUTRE",
      "consensus": "<n>/{n_coaches}",
      "key_levels": ["support 23000", "résistance 23500", ...],
      "summary": "<1-2 phrases>"}}
  ],
  "forex":  [...],
  "crypto": [...]
}}

Tous les instruments listés doivent apparaître dans la sortie, dans l'ordre donné.
"""


def _load_recent_briefs(days: int) -> list[dict]:
    cutoff = (datetime.now(timezone.utc) - timedelta(days=days)).strftime("%Y-%m-%d")
    with sqlite3.connect(str(DB_PATH)) as c:
        c.row_factory = sqlite3.Row
        rows = c.execute(
            """SELECT coach, date, title, summary, scenario_main, scenario_alt,
                      bias, key_levels, indices_covered
               FROM briefs WHERE date >= ?
               ORDER BY date DESC, processed_at DESC""",
            (cutoff,),
        ).fetchall()
    return [dict(r) for r in rows]


def _format_brief_for_prompt(b: dict) -> str:
    """Compresse un brief pour minimiser les tokens dans le prompt agrégé."""
    parts = [f"### {b['coach']} — {b['date']} : {b['title'][:100]}"]
    if b.get("summary"):
        parts.append(f"Résumé : {b['summary']}")
    if b.get("scenario_main"):
        parts.append(f"Scénario principal : {b['scenario_main']}")
    if b.get("scenario_alt"):
        parts.append(f"Alternative : {b['scenario_alt']}")
    try:
        bias = json.loads(b.get("bias") or "{}")
        biased = {k: v for k, v in bias.items() if v}
        if biased:
            parts.append(f"Biais : {json.dumps(biased, ensure_ascii=False)}")
    except Exception:
        pass
    try:
        levels = json.loads(b.get("key_levels") or "{}")
        compact = {}
        for tk, lv in levels.items():
            if isinstance(lv, dict):
                s = lv.get("support") or []
                r = lv.get("resistance") or []
                z = lv.get("zones") or []
                if s or r or z:
                    compact[tk] = {"S": s, "R": r, "Z": z}
        if compact:
            parts.append(f"Niveaux : {json.dumps(compact, ensure_ascii=False)}")
    except Exception:
        pass
    return "\n".join(parts)


# ── Cache SQLite ──────────────────────────────────────────────────────────────

_CACHE_SCHEMA = """
CREATE TABLE IF NOT EXISTS weekly_strategy (
    id           INTEGER PRIMARY KEY,
    generated_at TEXT    NOT NULL,
    expires_at   INTEGER NOT NULL,
    payload      TEXT    NOT NULL
);
"""


def _ensure_cache_schema():
    with sqlite3.connect(str(DB_PATH)) as c:
        c.executescript(_CACHE_SCHEMA)


def get_cached(force_fresh: bool = False) -> Optional[dict]:
    """Retourne la synthèse cachée si encore fraîche, sinon None."""
    _ensure_cache_schema()
    with sqlite3.connect(str(DB_PATH)) as c:
        row = c.execute(
            "SELECT payload, expires_at FROM weekly_strategy ORDER BY id DESC LIMIT 1"
        ).fetchone()
    if not row:
        return None
    payload, expires_at = row
    if not force_fresh and expires_at > time.time():
        try:
            return json.loads(payload)
        except Exception:
            return None
    # Expiré : retourne quand même l'ancien (le caller décide de re-synthétiser)
    try:
        cached = json.loads(payload)
        cached["_stale"] = True
        return cached
    except Exception:
        return None


def _save_cache(payload: dict, ttl: int = _CACHE_TTL):
    _ensure_cache_schema()
    with sqlite3.connect(str(DB_PATH)) as c:
        c.execute(
            "INSERT INTO weekly_strategy(generated_at, expires_at, payload) VALUES (?, ?, ?)",
            (datetime.now(timezone.utc).isoformat(), int(time.time() + ttl), json.dumps(payload)),
        )
        # Garde uniquement les 10 derniers
        c.execute("DELETE FROM weekly_strategy WHERE id NOT IN "
                  "(SELECT id FROM weekly_strategy ORDER BY id DESC LIMIT 10)")
        c.commit()


# ── Synthèse ──────────────────────────────────────────────────────────────────

async def synthesize(lookback_days: int = 3) -> dict:
    """Génère la synthèse via Claude depuis les briefs récents et la met en cache."""
    briefs = _load_recent_briefs(lookback_days)
    if not briefs:
        empty = {
            "generated_at": datetime.now(timezone.utc).isoformat(),
            "lookback_days": lookback_days,
            "indices": [], "forex": [], "crypto": [],
            "n_briefs": 0, "n_coaches": 0,
            "warning": "Aucun briefing récent en base — synthèse vide.",
        }
        _save_cache(empty)
        return empty

    coaches = sorted({b["coach"] for b in briefs if b["coach"]})
    briefs_block = "\n\n".join(_format_brief_for_prompt(b) for b in briefs)

    prompt = _PROMPT_TEMPLATE.format(
        n_days=lookback_days,
        n_briefs=len(briefs),
        n_coaches=len(coaches),
        indices=", ".join(INDICES),
        forex=", ".join(FOREX),
        crypto=", ".join(CRYPTO),
        briefs_block=briefs_block,
    )

    logger.info(f"Synthesize : {len(briefs)} briefs / {len(coaches)} coachs sur {lookback_days}j")

    # Migré sur shim provider-agnostic (2026-05-07) — modèle via env IVT_SYNTHESIS_MODEL
    import sys as _sys
    _sys.path.insert(0, str(__import__("pathlib").Path(__file__).resolve().parents[2]))
    from utils.llm_client import generate as _llm_generate
    _model_env = os.getenv("IVT_SYNTHESIS_MODEL", _MODEL)
    result = _llm_generate(
        model=_model_env,
        system=_SYSTEM,
        user_prompt=prompt,
        max_tokens=4000,
        project="XnBriefIVT",
        context="StrategySynthesis",
    )
    raw = (result.text or "").strip()
    if raw.startswith("```"):
        raw = raw.split("```", 2)[1]
        if raw.startswith("json"):
            raw = raw[4:]
        raw = raw.rstrip("`").strip()

    try:
        result = json.loads(raw)
    except json.JSONDecodeError as e:
        logger.error(f"Synthesize : JSON parse failed — {e}\nRaw: {raw[:300]}")
        raise

    result["n_briefs"]  = len(briefs)
    result["n_coaches"] = len(coaches)
    result["coaches"]   = coaches
    _save_cache(result)
    logger.success(
        f"Synthesize OK : "
        f"{len(result.get('indices', []))} indices, "
        f"{len(result.get('forex', []))} forex, "
        f"{len(result.get('crypto', []))} crypto"
    )
    return result


if __name__ == "__main__":
    import asyncio
    from dotenv import load_dotenv
    load_dotenv()
    load_dotenv(str(__import__("pathlib").Path(__file__).resolve().parents[2] / ".env"), override=False)
    print(json.dumps(asyncio.run(synthesize(lookback_days=3)), indent=2, ensure_ascii=False))
