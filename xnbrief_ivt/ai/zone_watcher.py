"""
Surveille les zones de la synthèse hebdo et déclenche un email quand le prix
courant Ouinex en franchit une (tolérance ±0.1% par défaut).

Anti-spam : 1 alerte par (ticker, niveau, date) — la même zone ne re-alerte pas
le même jour, mais réarme automatiquement le lendemain.
"""
import json
import os
import re
import sqlite3
import sys
from dataclasses import dataclass
from datetime import datetime, timezone, timedelta
from pathlib import Path
from typing import Optional

from loguru import logger

DB_PATH        = Path(__file__).parent.parent / "journal" / "briefs.db"
TOLERANCE_PCT  = float(os.getenv("ZONE_TOLERANCE_PCT", "0.1")) / 100.0
CHECK_MINUTES  = int(os.getenv("ZONE_CHECK_MINUTES", "2"))

# Mapping ticker stratégie → instrument Ouinex
INSTRUMENT_MAP = {
    # Indices
    "DAX":   "GER40",
    "NAS":   "NAS100",
    "SPX":   "SPX500",
    "DOW":   "US30",
    "FTSE":  "UK100",
    "CAC":   "FRA40",
    # Forex
    "EURUSD": "EURUSD",
    "GBPUSD": "GBPUSD",
    "USDJPY": "USDJPY",
    "USDCHF": "USDCHF",
    "AUDUSD": "AUDUSD",
    "EURCAD": "EURCAD",
    "GBPJPY": "GBPJPY",
    # Crypto
    "BTC":   "BTCUSD",
    "ETH":   "ETHUSD",
}

# Regex pour parser "support 23000", "résistance 1.0950", "support 85 000-88 000 $"
# 1re branche : nombre AVEC séparateurs de milliers (ex "85 000", "23,500.5")
# 2e  branche : nombre simple sans séparateur (ex "73000", "1.0950")
_LEVEL_RE = re.compile(
    r"(?P<type>support|r[eé]sistance|resistance)"
    r"[^\d]*"
    r"(?P<value>\d+(?:[ .,]\d{3})+(?:[.,]\d+)?|\d+(?:[.,]\d+)?)",
    re.IGNORECASE,
)


@dataclass
class ParsedLevel:
    raw:        str
    type:       str          # "support" | "resistance"
    value:      float


@dataclass
class ZoneTouch:
    ticker:        str
    ouinex_ticker: str
    level:         ParsedLevel
    price:         float
    direction:     str        # "ACHAT" | "VENTE" | "NEUTRE"
    summary:       str        # justification de la stratégie pour ce ticker


# ── Parsing ───────────────────────────────────────────────────────────────────

def _normalize_value(s: str) -> Optional[float]:
    """'85 000', '1.0950', '23,500.5' → float. None si non parsable."""
    if not s:
        return None
    cleaned = s.replace(" ", "")
    # Heuristique : si plusieurs virgules ou points, le dernier est décimal
    if cleaned.count(",") + cleaned.count(".") > 1:
        # ex "23,500.5" ou "23.500,5" ou "85.000.000"
        # On retire tout sauf le dernier séparateur
        last_sep = max(cleaned.rfind(","), cleaned.rfind("."))
        head = re.sub(r"[.,]", "", cleaned[:last_sep])
        tail = cleaned[last_sep+1:]
        cleaned = f"{head}.{tail}" if tail.isdigit() else head
    else:
        cleaned = cleaned.replace(",", ".")
    try:
        return float(cleaned)
    except ValueError:
        return None


def parse_levels(raw_levels: list[str]) -> list[ParsedLevel]:
    """Parse une liste de niveaux texte → ParsedLevel (extrait type + valeur)."""
    out: list[ParsedLevel] = []
    for s in raw_levels or []:
        m = _LEVEL_RE.search(s or "")
        if not m:
            continue
        t = m.group("type").lower()
        t = "support" if t.startswith("sup") else "resistance"
        v = _normalize_value(m.group("value"))
        if v is None or v <= 0:
            continue
        out.append(ParsedLevel(raw=s, type=t, value=v))
    return out


# ── Cache strategy + dedup ────────────────────────────────────────────────────

def load_latest_strategy() -> Optional[dict]:
    if not DB_PATH.exists():
        return None
    try:
        with sqlite3.connect(str(DB_PATH)) as c:
            row = c.execute(
                "SELECT payload FROM weekly_strategy ORDER BY id DESC LIMIT 1"
            ).fetchone()
        return json.loads(row[0]) if row else None
    except Exception:
        return None


_DEDUP_SCHEMA = """
CREATE TABLE IF NOT EXISTS zone_alerts_seen (
    ticker      TEXT NOT NULL,
    level_value REAL NOT NULL,
    alert_date  TEXT NOT NULL,
    sent_at     TEXT NOT NULL,
    PRIMARY KEY (ticker, level_value, alert_date)
);
"""

# Dedup par "zone" (proximité) plutot que par niveau exact :
# 2 niveaux a moins de ZONE_DEDUP_PROX_PTS d'ecart sont consideres comme la
# meme zone visuelle (ex: SPX 7390 et 7400 = meme zone si prox=20).
# Cooldown : on n'alerte plus pour cette zone pendant ZONE_COOLDOWN_HOURS.
ZONE_DEDUP_PROX_PTS = {
    "GER40":  20.0,
    "FRA40":  10.0,
    "SPX500": 12.0,
    "NAS100": 30.0,
    "US30":   25.0,
    "UK100":  10.0,
    "BTCUSD": 200.0,
    "ETHUSD": 20.0,
    "XAUUSD": 5.0,
}
ZONE_DEDUP_PROX_DEFAULT = float(os.getenv("ZONE_DEDUP_PROX_PTS", "10.0"))
ZONE_COOLDOWN_HOURS     = float(os.getenv("ZONE_COOLDOWN_HOURS", "8.0"))


def _zone_dedup_prox(ticker: str) -> float:
    """Tolerance pts pour grouper les niveaux en zones (par symbole)."""
    return ZONE_DEDUP_PROX_PTS.get((ticker or "").upper(), ZONE_DEDUP_PROX_DEFAULT)


def _ensure_dedup_schema():
    with sqlite3.connect(str(DB_PATH)) as c:
        c.executescript(_DEDUP_SCHEMA)


def _already_alerted(ticker: str, level: float) -> bool:
    """True si une alerte recente (≤ ZONE_COOLDOWN_HOURS) a deja ete envoyee pour
    une zone proche (≤ ZONE_DEDUP_PROX_PTS du ticker) du niveau."""
    _ensure_dedup_schema()
    cutoff = (datetime.now(timezone.utc) - timedelta(hours=ZONE_COOLDOWN_HOURS)).isoformat()
    prox = _zone_dedup_prox(ticker)
    with sqlite3.connect(str(DB_PATH)) as c:
        rows = c.execute(
            "SELECT level_value FROM zone_alerts_seen WHERE ticker=? AND sent_at >= ?",
            (ticker, cutoff),
        ).fetchall()
    return any(abs(level - r[0]) <= prox for r in rows)


def _mark_alerted(ticker: str, level: float):
    """UPSERT : met a jour sent_at a chaque appel pour que le cooldown 2h
    s'applique correctement entre re-alertes (au lieu de figer sent_at au
    1er mark de la journee comme le faisait INSERT OR IGNORE)."""
    _ensure_dedup_schema()
    today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    now_iso = datetime.now(timezone.utc).isoformat()
    with sqlite3.connect(str(DB_PATH)) as c:
        c.execute(
            "INSERT INTO zone_alerts_seen(ticker, level_value, alert_date, sent_at) "
            "VALUES (?, ?, ?, ?) "
            "ON CONFLICT(ticker, level_value, alert_date) "
            "DO UPDATE SET sent_at = excluded.sent_at",
            (ticker, level, today, now_iso),
        )
        c.commit()


# ── Coach attribution ─────────────────────────────────────────────────────────

def find_level_coach(ticker_short: str, level_value: float, max_age_hours: int = 48) -> str:
    """
    Cherche dans briefs.db (≤ N h) quel coach a mentionné ce niveau exact pour ce ticker.

    Sources :
      1. briefs.key_levels : champ structuré extrait par Claude (support/resistance/zones)
      2. raw_content : regex sur 🟢/🔴 + ticker + valeur (polarités Xavier-style)

    Retourne le nom du coach le plus récent ayant mentionné ce niveau, ou ""
    si aucun match (le caller met "coach IVT" en fallback).
    """
    if not DB_PATH.exists():
        return ""
    target_int = int(level_value) if level_value == int(level_value) else level_value
    rx_emoji = re.compile(rf"(🟢|🔴)\s*[A-Za-z][A-Za-z0-9]*\s+{re.escape(str(target_int))}\b")

    with sqlite3.connect(str(DB_PATH)) as c:
        c.row_factory = sqlite3.Row
        rows = c.execute(
            "SELECT coach, key_levels, raw_content FROM briefs "
            "WHERE processed_at >= datetime('now', ?) "
            "ORDER BY processed_at DESC",
            (f"-{max_age_hours} hours",),
        ).fetchall()

    for r in rows:
        # 1) key_levels structuré
        try:
            kl = json.loads(r["key_levels"] or "{}").get(ticker_short, {})
            for vals in kl.values():
                for v in vals or []:
                    try:
                        if abs(float(v) - level_value) < 0.01:
                            return r["coach"] or ""
                    except (TypeError, ValueError):
                        continue
        except Exception:
            pass
        # 2) raw_content emoji polarité (Xavier)
        if rx_emoji.search(r["raw_content"] or ""):
            return r["coach"] or ""
    return ""


# ── Conseil d'exposition ──────────────────────────────────────────────────────

def advice(level_type: str, direction: str) -> tuple[str, str]:
    """(emoji, conseil) selon alignement type de zone × direction stratégique."""
    if direction == "ACHAT":
        if level_type == "support":
            return "✅", "Aligné avec le biais — point d'entrée long potentiel sur le support."
        return "⚠️", "Anti-tendance — résistance touchée alors que biais haussier ; attendre cassure pour confirmer le breakout."
    if direction == "VENTE":
        if level_type == "resistance":
            return "✅", "Aligné avec le biais — point d'entrée short potentiel sur la résistance."
        return "⚠️", "Anti-tendance — support touché alors que biais baissier ; possible piège, prudence avant tout rebond."
    return "ℹ️", "Niveau touché, biais coach indéfini — observer la réaction du prix."


# ── Boucle de check ───────────────────────────────────────────────────────────

async def check_once() -> list[ZoneTouch]:
    """
    Un cycle de check : charge la stratégie, fetch les prix Ouinex, retourne
    les touchs non-encore-alertés du jour. Marque automatiquement comme alertés.
    """
    strategy = load_latest_strategy()
    if not strategy:
        logger.debug("zone_watcher : aucune stratégie en cache")
        return []

    # Import tardif pour éviter le coût au load
    sys.path.insert(0, str(__import__("pathlib").Path(__file__).resolve().parents[2]))
    from brokers.ouinex.market_data import get_quote
    from agent.session import is_session_open

    touches: list[ZoneTouch] = []
    for cat in ("indices", "forex", "crypto"):
        for item in strategy.get(cat, []):
            ticker = item.get("ticker", "")
            ouinex = INSTRUMENT_MAP.get(ticker)
            if not ouinex:
                continue
            # Skip si l'instrument est hors session Ouinex (week-end, hors heures)
            if not is_session_open(ouinex):
                continue
            levels = parse_levels(item.get("key_levels", []))
            if not levels:
                continue
            try:
                q = await get_quote(ouinex)
            except Exception as e:
                logger.debug(f"zone_watcher : quote {ouinex} KO ({e})")
                continue
            price = q.get("close") or q.get("open") or 0.0
            if not price:
                continue
            direction = item.get("direction", "NEUTRE")
            summary   = item.get("summary", "")
            for lv in levels:
                if abs(price - lv.value) / price <= TOLERANCE_PCT:
                    if _already_alerted(ouinex, lv.value):
                        continue
                    touches.append(ZoneTouch(
                        ticker=ticker, ouinex_ticker=ouinex,
                        level=lv, price=price,
                        direction=direction, summary=summary,
                    ))
                    _mark_alerted(ouinex, lv.value)
    return touches


if __name__ == "__main__":
    import asyncio
    from dotenv import load_dotenv
    load_dotenv()
    load_dotenv(str(__import__("pathlib").Path(__file__).resolve().parents[2] / ".env"), override=False)
    res = asyncio.run(check_once())
    print(f"{len(res)} touch(s) détecté(s)")
    for t in res:
        print(f"  {t.ticker}({t.ouinex_ticker}) prix={t.price} touche {t.level.type} {t.level.value} — direction {t.direction}")
