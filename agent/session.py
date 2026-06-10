"""
Plages horaires de trading pour les stratégies IVT.

  - is_session_open(symbol, when)   : per-symbole, heures officielles Ouinex
  - is_cfd_session_active           : legacy global (00h30-23h30 par défaut)
  - is_cash_session_active          : 09:30-17:00 CET (session cash DAX)

Les stratégies IVT_ZONE et IVT_MAGIQUE peuvent tenir des positions overnight :
leur clôture est dictée par SL/TP touchés ou setup invalidé, pas par l'heure
de fin de session cash.

Les heures Ouinex officielles diffèrent par symbole (cf. doc Ouinex 2026-05-10) :
GER40 = 03:05-23:15 + 23:31-23:55, FRA40 = 09:01-22:59, indices US = 01:05-23:55,
Forex = 00:05-23:59, crypto = 24/7.
"""
from datetime import datetime, time
from typing import Optional

import pytz

from config.settings import (
    IVT_CFD_OPEN_HOUR_CET, IVT_CFD_OPEN_MIN_CET,
    IVT_CFD_CLOSE_HOUR_CET, IVT_CFD_CLOSE_MIN_CET,
    IVT_CFD_EDGE_BUFFER_MIN,
)

CET = pytz.timezone("Europe/Paris")

# Heures officielles Ouinex par instrument (CET, lun-ven sauf 24/7).
# Format : liste de fenêtres (start_minute, end_minute_inclusive_strict_lt) depuis minuit,
# ou la chaîne "24/7".
INSTRUMENT_HOURS: dict[str, list[tuple[int, int]] | str] = {
    # Indices CFD
    "GER40":  [(3*60+5,  23*60+15), (23*60+31, 23*60+55)],
    "FRA40":  [(9*60+1,  22*60+59)],
    "UK100":  [(3*60+5,  23*60+15), (23*60+31, 23*60+55)],
    "SPX500": [(1*60+5,  23*60+55)],
    "NAS100": [(1*60+5,  23*60+55)],
    "US30":   [(1*60+5,  23*60+55)],
    "JP225":  [(1*60+5,  23*60+55)],
    "EU50":   [(9*60+1,  22*60+59)],
    "ES35":   [(10*60+1, 20*60+59)],
    "AU200":  [(1*60+5,   7*60+30), (8*60+11, 22*60+59)],
    "HK50":   [(3*60+16,  6*60),    (7*60+1,  10*60+30), (11*60+16, 20*60+59)],
    "CN50":   [(3*60+1,  10*60+30), (11*60+1, 22*60+30)],
    # Matières premières
    "XAUUSD": [(1*60+1,  23*60+59)],   # Or
    "XAGUSD": [(1*60+1,  23*60+59)],   # Argent
    "USOIL":  [(1*60+1,  23*60+59)],
    "UKOIL":  [(3*60+1,  23*60+59)],
    # Forex (00:05-23:59)
    "EURUSD": [(0*60+5,  23*60+59)],
    "GBPUSD": [(0*60+5,  23*60+59)],
    "USDJPY": [(0*60+5,  23*60+59)],
    "USDCHF": [(0*60+5,  23*60+59)],
    "AUDUSD": [(0*60+5,  23*60+59)],
    "EURCAD": [(0*60+5,  23*60+59)],
    "GBPJPY": [(0*60+5,  23*60+59)],
    "EURJPY": [(0*60+5,  23*60+59)],
    # Crypto 24/7
    "BTCUSD": "24/7",
    "ETHUSD": "24/7",
    "SOLUSD": "24/7",
}


def _now_cet(now: Optional[datetime] = None) -> datetime:
    if now is None:
        return datetime.now(CET)
    return now if now.tzinfo else CET.localize(now)


def is_weekend(now: Optional[datetime] = None) -> bool:
    return _now_cet(now).weekday() >= 5  # samedi=5, dimanche=6


def is_session_open(symbol: str, when: Optional[datetime] = None,
                     edge_buffer_min: int = 0) -> bool:
    """True si l'instrument est en session de trading Ouinex à `when` (CET).
    `edge_buffer_min` rétrécit chaque fenêtre des deux côtés (default 0 = exact).

    Crypto = 24/7 (week-end inclus). Autres = lun-ven uniquement.
    Default permissif si symbole non listé (laisse passer)."""
    n = _now_cet(when)
    hours = INSTRUMENT_HOURS.get((symbol or "").upper())
    if hours == "24/7":
        return True
    if hours is None:
        return True  # symbole inconnu : permissif
    if n.weekday() >= 5:
        return False
    cur_min = n.hour * 60 + n.minute
    for start, end in hours:
        if (start + edge_buffer_min) <= cur_min < (end - edge_buffer_min):
            return True
    return False


def is_session_open_at(symbol: str, timestamp: int,
                        edge_buffer_min: int = 0) -> bool:
    """Variante pour timestamps (ex: filtrage de bars en backtest)."""
    dt = datetime.fromtimestamp(timestamp, tz=CET)
    return is_session_open(symbol, dt, edge_buffer_min=edge_buffer_min)


def session_window_str(symbol: str) -> str:
    """Retourne la plage Ouinex pour `symbol` sous forme lisible."""
    hours = INSTRUMENT_HOURS.get((symbol or "").upper())
    if hours == "24/7": return "24/7"
    if hours is None: return "n/a"
    parts = [f"{s // 60:02d}:{s % 60:02d}-{e // 60:02d}:{e % 60:02d}" for (s, e) in hours]
    return " + ".join(parts) + " CET"


# ============================================================
# LEGACY : config globale CFD (00:30-23:30 CET par défaut)
# Conservée pour rétro-compatibilité avec les callers historiques.
# Pour le check précis Ouinex, préférer is_session_open(symbol, when).
# ============================================================

def is_cfd_session_active(now: Optional[datetime] = None) -> bool:
    """
    True si on est dans la plage CFD globale (legacy, ignore le symbole).
    Évalue lun-ven uniquement.
    """
    n = _now_cet(now)
    if n.weekday() >= 5:
        return False
    open_min  = IVT_CFD_OPEN_HOUR_CET * 60 + IVT_CFD_OPEN_MIN_CET + IVT_CFD_EDGE_BUFFER_MIN
    close_min = IVT_CFD_CLOSE_HOUR_CET * 60 + IVT_CFD_CLOSE_MIN_CET - IVT_CFD_EDGE_BUFFER_MIN
    cur_min   = n.hour * 60 + n.minute
    return open_min <= cur_min < close_min


def cfd_session_window_str() -> str:
    """Plage CFD globale (legacy) pour le logging."""
    open_min  = IVT_CFD_OPEN_HOUR_CET * 60 + IVT_CFD_OPEN_MIN_CET + IVT_CFD_EDGE_BUFFER_MIN
    close_min = IVT_CFD_CLOSE_HOUR_CET * 60 + IVT_CFD_CLOSE_MIN_CET - IVT_CFD_EDGE_BUFFER_MIN
    return f"{open_min // 60:02d}:{open_min % 60:02d}-{close_min // 60:02d}:{close_min % 60:02d} CET"


def is_cfd_session_at(timestamp: int) -> bool:
    """Variante CFD globale pour timestamps (ex: filtrage de bars dans zone_detector)."""
    dt = datetime.fromtimestamp(timestamp, tz=CET)
    return is_cfd_session_active(dt)
