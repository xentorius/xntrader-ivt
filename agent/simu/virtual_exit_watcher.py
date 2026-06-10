"""Virtual exit watcher pour trades mode='simu'.

Convention prudente :
- SL prevaut sur TP si les deux sont touches dans la meme bougie 1M
  (worst-case, aligne backtest + Pine ludo_zone)
- Une fois le trade ferme, log_trade_close avec result='SL' ou 'TP1'
- Pas de partial close pour les simu (trade entier ferme sur premier hit)

Pour les trades multi-tranches (1 trade DB = 1 tranche), chaque tranche a
son propre take_profit_1 different : la tranche T1 ferme sur TP1 court, T2
sur TP2 plus loin, etc.
"""
from __future__ import annotations

import asyncio
import datetime as dt
import sqlite3
from pathlib import Path

from loguru import logger

from journal.database import log_trade_close


_ROOT = Path(__file__).resolve().parents[2]
_DB_TRADES = str(_ROOT / "journal" / "xntrader.db")
_DB_BARS   = str(_ROOT / "journal" / "ouinex_bars.db")


def _list_open_simu_trades() -> list[dict]:
    """Liste les trades status='OPEN' AND mode='simu'."""
    con = sqlite3.connect(_DB_TRADES)
    con.row_factory = sqlite3.Row
    rows = con.execute(
        """SELECT id, strategy, symbol, side, entry_price, stop_loss,
                  take_profit_1, volume, timestamp
             FROM trades
            WHERE status='OPEN' AND mode='simu'
         ORDER BY timestamp ASC"""
    ).fetchall()
    con.close()
    return [dict(r) for r in rows]


def _bars_since(symbol: str, since_unix: int) -> list[dict]:
    """Bars 1M Ouinex depuis since_unix (sec). Limite a max 720 bars (12h)
    pour eviter de scanner trop loin."""
    con = sqlite3.connect(_DB_BARS)
    rows = con.execute(
        """SELECT time, open, high, low, close FROM bars
            WHERE symbol=? AND periodicity='minute5'
              AND time > ?
         ORDER BY time ASC LIMIT 720""",
        (symbol, int(since_unix)),
    ).fetchall()
    con.close()
    return [
        {"time": r[0], "open": r[1], "high": r[2], "low": r[3], "close": r[4]}
        for r in rows
    ]


def _ts_to_unix(ts_iso: str) -> int:
    """Convertit timestamp ISO UTC en unix seconds."""
    try:
        return int(dt.datetime.fromisoformat(ts_iso.replace("Z", "+00:00")).timestamp())
    except Exception:
        return 0


def _detect_hit(trade: dict, bars: list[dict]) -> tuple[str, float, int] | None:
    """Parcourt les bars depuis l'ouverture. Retourne (result, exit_price, hit_time)
    si SL ou TP1 touche, sinon None.

    Convention : SL prevaut sur TP1 si les deux sont touches dans la meme bougie.
    """
    side = (trade["side"] or "").upper()
    sl   = trade["stop_loss"]
    tp   = trade["take_profit_1"]
    if sl is None or tp is None:
        return None
    sl = float(sl); tp = float(tp)
    for b in bars:
        hit_sl = (side == "BUY" and b["low"]  <= sl) or (side == "SELL" and b["high"] >= sl)
        hit_tp = (side == "BUY" and b["high"] >= tp) or (side == "SELL" and b["low"]  <= tp)
        if hit_sl:
            return ("SL", sl, b["time"])
        if hit_tp:
            return ("TP1", tp, b["time"])
    return None


def _point_value(symbol: str) -> float:
    """Retourne le point_value d'un symbole. Default 1.0 si inconnu."""
    # Reuse de la table centralisee dans dashboard. Fallback 1.0.
    try:
        from dashboard.web.app import _symbol_point_value
        return _symbol_point_value(symbol)
    except Exception:
        return 1.0


async def check_simu_exits() -> dict:
    """Scan les trades simu OPEN, ferme ceux qui ont touche SL ou TP.

    Returns
    -------
    Stats : {checked, closed_sl, closed_tp}
    """
    open_trades = _list_open_simu_trades()
    if not open_trades:
        return {"checked": 0, "closed_sl": 0, "closed_tp": 0}

    closed_sl = 0
    closed_tp = 0
    for t in open_trades:
        since = _ts_to_unix(t["timestamp"])
        if since <= 0:
            continue
        bars = _bars_since(t["symbol"], since)
        if not bars:
            continue
        hit = _detect_hit(t, bars)
        if hit is None:
            continue
        result, exit_px, hit_time = hit
        # Calcul P&L pts et USD
        entry = float(t["entry_price"] or 0)
        vol   = float(t["volume"] or 0)
        side  = (t["side"] or "").upper()
        pts   = (exit_px - entry) if side == "BUY" else (entry - exit_px)
        profit = pts * vol * _point_value(t["symbol"])
        closed_iso = dt.datetime.utcfromtimestamp(hit_time).isoformat()
        try:
            await log_trade_close(
                trade_id=t["id"],
                exit_price=exit_px,
                profit=profit,
                pnl_pts=pts,
                result=result,
                closed_at=closed_iso,
            )
            if result == "SL":
                closed_sl += 1
            else:
                closed_tp += 1
            logger.info(
                f"[VIRTUAL_EXIT][SIMU] #{t['id']} {t['strategy']} {t['symbol']} {side} "
                f"{result} @ {exit_px} → {pts:+.1f}pts ({profit:+.2f}$)"
            )
        except Exception as e:
            logger.warning(f"[VIRTUAL_EXIT] echec fermeture #{t['id']} : {e}")

    return {"checked": len(open_trades), "closed_sl": closed_sl, "closed_tp": closed_tp}


if __name__ == "__main__":
    # Smoke test : python -m agent.simu.virtual_exit_watcher
    res = asyncio.run(check_simu_exits())
    print(res)
