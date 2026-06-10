"""
XnTrader Community — Flask Web Dashboard
Démarrage standalone : python dashboard/web/app.py  (port DASHBOARD_PORT, défaut 5050)
"""
import asyncio
import os
import sys
from pathlib import Path
from datetime import datetime, date, timedelta, timezone
import sqlite3

try:
    from zoneinfo import ZoneInfo
    _LOCAL_TZ = ZoneInfo("Europe/Paris")
except ImportError:
    _LOCAL_TZ = None

# Ajoute la racine du projet au path Python
PROJECT_ROOT = Path(__file__).parent.parent.parent
sys.path.insert(0, str(PROJECT_ROOT))

from flask import Flask, jsonify, render_template, request
from loguru import logger

app = Flask(__name__, template_folder="templates", static_folder="static")

# ── Chemins ────────────────────────────────────────────────────────────────────

DB_PATH      = PROJECT_ROOT / "journal" / "xntrader.db"
LOG_GLOB     = PROJECT_ROOT / "logs"

# DB des coûts API : chemin partagé avec le cost_tracker (override env XN_COSTS_DB)
from journal.cost_tracker import COSTS_DB as COSTS_DB_PATH

BRIEFS_DB_PATH    = PROJECT_ROOT / "xnbrief_ivt" / "journal" / "briefs.db"
STRATEGY_STATES   = PROJECT_ROOT / "config" / "strategy_states.json"

_ALL_STRATEGIES = ["MS4H"]


def _eur_usd_rate() -> float:
    """Taux EUR/USD pour conversion P&L. Override via env EUR_USD_RATE (défaut 1.17)."""
    try:
        return float(os.getenv("EUR_USD_RATE", "1.17"))
    except (TypeError, ValueError):
        return 1.17


def _symbol_point_value(symbol: str) -> float:
    """Valeur d'1 point en USDT pour un symbole (1.0 par défaut)."""
    info = STRATEGY_INSTRUMENTS.get((symbol or "").upper()) if "STRATEGY_INSTRUMENTS" in globals() else None
    if info:
        try:
            return float(info.get("point_value") or 1.0)
        except (TypeError, ValueError):
            return 1.0
    return 1.0


def _trade_profit_usd(r: dict) -> float:
    """P&L USD d'un trade. Préfère `profit` si renseigné, sinon dérive de pnl_pts×volume×point_value."""
    p = r.get("profit")
    if p is not None:
        try:
            return float(p)
        except (TypeError, ValueError):
            pass
    pts = r.get("pnl_pts") or 0
    vol = r.get("volume")  or 0
    try:
        return float(pts) * float(vol) * _symbol_point_value(r.get("symbol") or "")
    except (TypeError, ValueError):
        return 0.0


# ── Helpers DB synchrone ───────────────────────────────────────────────────────

def _db_connect():
    if not DB_PATH.exists():
        return None
    conn = sqlite3.connect(str(DB_PATH))
    conn.row_factory = sqlite3.Row
    return conn


def _query(sql: str, params: tuple = ()) -> list[dict]:
    conn = _db_connect()
    if conn is None:
        return []
    try:
        rows = conn.execute(sql, params).fetchall()
        return [dict(r) for r in rows]
    except Exception as e:
        logger.warning(f"DB query error: {e}")
        return []
    finally:
        conn.close()


def _period_to_dates(period: str):
    """Retourne (date_from_iso, date_to_iso) ou (None, None) selon la période."""
    today = date.today()
    if period == "day":
        return today.isoformat(), None
    if period == "week":
        return (today - timedelta(days=7)).isoformat(), None
    if period == "month":
        return (today - timedelta(days=30)).isoformat(), None
    if period == "year":
        return (today - timedelta(days=365)).isoformat(), None
    if period == "all":
        return None, None
    if period.startswith("custom:"):
        parts = period.split(":")
        d_from = parts[1] if len(parts) > 1 else None
        d_to   = parts[2] if len(parts) > 2 else None
        return d_from, d_to
    return (today - timedelta(days=7)).isoformat(), None


def _build_trades_query(period: str, scenario: str | None,
                        status: str | None, mode: str | None = None):
    date_from, date_to = _period_to_dates(period)
    conditions: list[str] = []
    params: list = []

    # Filtre date : pour les trades CLOSED on se base sur la date de clôture
    # (fallback timestamp si closed_at NULL pour les anciens), pour les OPEN
    # on garde la date d'ouverture. Sinon un trade ouvert hier et fermé ce
    # matin ne remontait pas en vue "day".
    if date_from:
        conditions.append(
            "((status = 'CLOSED' AND COALESCE(closed_at, timestamp) >= ?) "
            "OR (status != 'CLOSED' AND timestamp >= ?))"
        )
        params.extend([date_from, date_from])
    if date_to:
        upper = date_to + "T23:59:59"
        conditions.append(
            "((status = 'CLOSED' AND COALESCE(closed_at, timestamp) <= ?) "
            "OR (status != 'CLOSED' AND timestamp <= ?))"
        )
        params.extend([upper, upper])
    if scenario and scenario.upper() not in ("", "TOUS", "ALL"):
        sc_up = scenario.upper()
        if sc_up in ("NONE", "_NONE_", "NULL"):
            conditions.append("(scenario IS NULL OR scenario = '')")
        elif sc_up == "MANUAL":
            # Trades manuels : strategy='MANUAL' (scenario est NULL côté reconcile)
            conditions.append("(strategy = 'MANUAL' OR scenario = 'MANUAL')")
        else:
            conditions.append("scenario = ?")
            params.append(sc_up)
    if status and status.upper() not in ("", "TOUS", "ALL"):
        if status.upper() in ("OPEN", "OUVERT"):
            conditions.append("status = 'OPEN'")
        elif status.upper() in ("CLOSED", "FERMÉ", "FERME"):
            conditions.append("status = 'CLOSED'")
    # Filtre mode : utilise la colonne `mode` (simu/demo/live) avec fallback
    # sur l'ancienne colonne is_demo pour les trades historiques (mode IS NULL).
    if mode and mode.lower() in ("simu", "demo", "live"):
        m = mode.lower()
        if m == "simu":
            conditions.append("(mode = 'simu' OR (mode IS NULL AND is_demo = 1))")
        elif m == "demo":
            conditions.append("(mode = 'demo' OR (mode IS NULL AND is_demo = 0))")
        else:  # live
            conditions.append("mode = 'live'")

    where = ("WHERE " + " AND ".join(conditions)) if conditions else ""
    return f"SELECT * FROM trades {where} ORDER BY timestamp DESC", tuple(params)


# ── Anti-cache global ─────────────────────────────────────────────────────────
# Le HTML + les endpoints /api/* ne doivent PAS être mis en cache navigateur :
# les données sont temps-réel (positions, prix, signaux) et l'utilisateur a vu
# des incohérences quand le browser servait du cache stale (cf. discussion CAC
# "résistance 8150 vs 8070" — c'était juste un cache obsolète).

@app.after_request
def _no_cache_for_dynamic(response):
    """Force le browser à refetch / et /api/* à chaque navigation/F5."""
    path = request.path or ""
    if path == "/" or path.startswith("/api/"):
        response.headers["Cache-Control"] = "no-store, no-cache, must-revalidate, max-age=0"
        response.headers["Pragma"]        = "no-cache"
        response.headers["Expires"]       = "0"
    return response


# ── Routes principales ─────────────────────────────────────────────────────────

@app.route("/")
def index():
    return render_template("index.html")


# ── API mode actif ────────────────────────────────────────────────────────────

@app.route("/api/mode")
def api_mode():
    """Retourne le mode d'exécution actif (simu/demo/live) pour affichage dashboard."""
    try:
        from config.settings import XN_MODE
        mode = XN_MODE
    except Exception:
        # Fallback : déduire depuis l'env directement (cas dashboard isolé)
        import os
        if os.getenv("DEMO_MODE", "true").lower() == "true":
            mode = "simu"
        elif "demo" in os.getenv("OUINEX_BASE_URL", ""):
            mode = "demo"
        else:
            mode = "live"
    label = {"simu": "SIMU", "demo": "DEMO", "live": "LIVE"}.get(mode, mode.upper())
    return jsonify({"mode": mode, "label": label})


# ── API trades ────────────────────────────────────────────────────────────────

@app.route("/api/trades")
def api_trades():
    period   = request.args.get("period", "week")
    scenario = request.args.get("scenario", "")
    status   = request.args.get("status", "")
    mode     = request.args.get("mode", "")      # "simu" | "demo" | "live", "" = tous

    sql, params = _build_trades_query(period, scenario, status, mode)
    rows = _query(sql, params)

    # Normalise les champs manquants (colonnes optionnelles peuvent être absentes)
    for r in rows:
        r.setdefault("scenario",      None)
        r.setdefault("take_profit_3", None)
        r.setdefault("result",        None)
        r.setdefault("pnl_pts",       None)

    # P&L en EUR pré-calculé pour la colonne dashboard (profit DB est en USDT/USD).
    eur_rate = _eur_usd_rate() or 0
    for r in rows:
        profit_usd = r.get("profit")
        r["profit_eur"] = (profit_usd / eur_rate) if (profit_usd is not None and eur_rate) else None

    return jsonify(rows)


# ── API summary ───────────────────────────────────────────────────────────────

@app.route("/api/summary")
def api_summary():
    period = request.args.get("period", "week")
    mode   = request.args.get("mode", "")
    sql, params = _build_trades_query(period, None, None, mode)
    rows = _query(sql, params)

    if not rows:
        return jsonify({
            "total_pnl_pts": 0,
            "total_pnl_usd": 0,
            "total_pnl_eur": 0,
            "eur_usd_rate":  _eur_usd_rate(),
            "win_rate":      0,
            "total_trades":  0,
            "wins":          0,
            "losses":        0,
            "best_trade":    0,
            "worst_trade":   0,
            "by_scenario":   {},
            "pnl_series":    [],
            "pnl_series_eur": [],
        })

    closed = [r for r in rows if r.get("status") == "CLOSED"]
    wins   = [r for r in closed if (r.get("pnl_pts") or 0) > 0
              or r.get("result") in ("TP1", "TP2", "TP3", "BE")]
    losses = [r for r in closed if (r.get("pnl_pts") or 0) < 0
              or r.get("result") == "SL"]

    # P&L total en pts (somme des pnl_pts non nuls, sinon estimation via profit)
    pnl_values = [(r.get("pnl_pts") or r.get("profit") or 0) for r in closed]
    total_pnl  = sum(pnl_values)
    best_trade  = max(pnl_values, default=0)
    worst_trade = min(pnl_values, default=0)

    # Win rate sur trades fermés uniquement
    win_rate = (len(wins) / len(closed) * 100) if closed else 0

    # Par scénario
    by_scenario: dict[str, dict] = {}
    for r in rows:
        sc = r.get("scenario") or "—"
        if sc not in by_scenario:
            by_scenario[sc] = {"trades": 0, "wins": 0, "losses": 0, "pnl_pts": 0}
        by_scenario[sc]["trades"] += 1
        pnl = r.get("pnl_pts") or r.get("profit") or 0
        by_scenario[sc]["pnl_pts"] += pnl
        if r.get("status") == "CLOSED":
            if pnl > 0 or r.get("result") in ("TP1", "TP2", "TP3"):
                by_scenario[sc]["wins"] += 1
            elif pnl < 0 or r.get("result") == "SL":
                by_scenario[sc]["losses"] += 1

    # Séries P&L cumulatives (pts + EUR converti depuis USD)
    rate = _eur_usd_rate()
    pnl_pts_map: dict[str, float] = {}
    pnl_usd_map: dict[str, float] = {}
    total_pnl_usd = 0.0
    for r in closed:
        day = (r.get("closed_at") or r.get("timestamp") or "")[:10]
        if not day:
            continue
        pnl_pts_map[day] = pnl_pts_map.get(day, 0) + (r.get("pnl_pts") or r.get("profit") or 0)
        usd = _trade_profit_usd(r)
        pnl_usd_map[day] = pnl_usd_map.get(day, 0) + usd
        total_pnl_usd += usd

    sorted_days = sorted(set(pnl_pts_map) | set(pnl_usd_map))
    cum_pts = 0.0
    cum_eur = 0.0
    pnl_series      = []
    pnl_series_eur  = []
    for d in sorted_days:
        cum_pts += pnl_pts_map.get(d, 0)
        cum_eur += pnl_usd_map.get(d, 0) / rate if rate else 0
        pnl_series.append({"date": d, "pnl": round(cum_pts, 2)})
        pnl_series_eur.append({"date": d, "pnl": round(cum_eur, 2)})

    return jsonify({
        "total_pnl_pts": round(total_pnl, 2),
        "total_pnl_usd": round(total_pnl_usd, 2),
        "total_pnl_eur": round(total_pnl_usd / rate if rate else 0, 2),
        "eur_usd_rate":  rate,
        "win_rate":      round(win_rate, 1),
        "total_trades":  len(rows),
        "wins":          len(wins),
        "losses":        len(losses),
        "best_trade":    round(best_trade, 2),
        "worst_trade":   round(worst_trade, 2),
        "by_scenario":   by_scenario,
        "pnl_series":    pnl_series,
        "pnl_series_eur": pnl_series_eur,
    })


# ── API logs ──────────────────────────────────────────────────────────────────

@app.route("/api/logs")
def api_logs():
    lines_count = int(request.args.get("lines", 200))

    # Cherche le fichier de log le plus récent dans logs/
    log_files = sorted(LOG_GLOB.glob("xntrader*.log"), reverse=True) if LOG_GLOB.exists() else []
    if not log_files:
        return jsonify({"lines": [], "file": None})

    log_file = log_files[0]
    try:
        with open(log_file, "r", encoding="utf-8", errors="replace") as f:
            all_lines = f.readlines()
        # Ne garde que les lignes loguru (format: YYYY-MM-DD HH:MM:SS.mmm | LEVEL ...)
        import re as _re
        _loguru = _re.compile(r"^\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}\.\d+ \|")
        cleaned = [l.rstrip("\r\n") for l in all_lines if _loguru.match(l)]
        last_lines = cleaned[-lines_count:]
        return jsonify({
            "lines": last_lines,
            "file":  log_file.name,
        })
    except Exception as e:
        return jsonify({"lines": [f"Erreur lecture log: {e}"], "file": str(log_file.name)})


# ── API positions Ouinex ──────────────────────────────────────────────────────

@app.route("/api/positions")
def api_positions():
    try:
        from brokers.ouinex.client import OuinexClient

        async def _fetch():
            client = OuinexClient()
            return await client.get_open_positions()

        positions = asyncio.run(_fetch())

        # Enrichit chaque position avec strategy/scenario depuis le journal trades.
        # Match 1 : margin_position_id (cas nominal).
        # Match 2 (fallback) : symbol + side parmi trades OPEN, plus récent (mpid manquant).
        pids = [p.get("margin_position_id") for p in positions if p.get("margin_position_id")]
        meta_by_pid: dict[str, dict] = {}
        _meta_cols = (
            "id", "strategy", "scenario", "timestamp",
            "take_profit_1", "take_profit_2", "take_profit_3",
            "stop_loss", "entry_price", "volume",
            "confidence", "reasoning",
        )
        if pids:
            placeholders = ",".join("?" * len(pids))
            for r in _query(
                f"""SELECT margin_position_id, {", ".join(_meta_cols)}
                      FROM trades
                     WHERE margin_position_id IN ({placeholders})
                  ORDER BY timestamp ASC""",
                tuple(pids),
            ):
                meta_by_pid[r["margin_position_id"]] = {c: r.get(c) for c in _meta_cols}

        # Index OPEN trades sans mpid pour le fallback
        open_no_pid = _query(
            f"""SELECT symbol, side, {", ".join(_meta_cols)}
                 FROM trades
                WHERE status='OPEN' AND (margin_position_id IS NULL OR margin_position_id='')
             ORDER BY timestamp DESC"""
        )
        used_keys: set[tuple] = set()  # évite d'attribuer le même trade à 2 positions

        def _attach_meta(pos: dict, m: dict) -> None:
            pos["trade_id"]    = m.get("id")
            pos["strategy"]    = m.get("strategy")
            pos["scenario"]    = m.get("scenario")
            pos["opened_at"]   = m.get("timestamp")
            pos["tp1"]         = m.get("take_profit_1")
            pos["tp2"]         = m.get("take_profit_2")
            pos["tp3"]         = m.get("take_profit_3")
            pos["trade_stop_loss"]   = m.get("stop_loss")
            pos["trade_entry_price"] = m.get("entry_price")
            pos["trade_volume"]      = m.get("volume")
            pos["confidence"]        = m.get("confidence")
            pos["reasoning"]         = m.get("reasoning")

        for p in positions:
            m = meta_by_pid.get(p.get("margin_position_id"))
            if m:
                _attach_meta(p, m)
                continue
            sym  = (p.get("instrument_id") or "").upper()
            side = (p.get("side") or "").upper()
            for i, t in enumerate(open_no_pid):
                key = (i,)
                if key in used_keys:
                    continue
                if (t.get("symbol") or "").upper() == sym and (t.get("side") or "").upper() == side:
                    _attach_meta(p, t)
                    used_keys.add(key)
                    break
            # Position sans trade DB → position ouverte hors bot.
            if not p.get("strategy"):
                p["strategy"] = "MANUAL"

        # ── Enrichit chaque position broker avec pnl_pts (derive de pnl USD) ─
        # Position Ouinex retourne pnl en USDT (compte demo) mais pas de pnl_pts.
        # On le calcule : pts = pnl / (volume * point_value).
        from config.settings import XN_MODE as _xn_mode_setting
        for p in positions:
            pnl_usd = p.get("pnl")
            vol     = p.get("amount") or p.get("trade_volume") or 0
            pv      = _symbol_point_value(p.get("instrument_id") or "")
            if pnl_usd is not None and vol and pv:
                try:
                    p["pnl_pts"] = round(float(pnl_usd) / (float(vol) * float(pv)), 2)
                except Exception:
                    p["pnl_pts"] = None
            else:
                p["pnl_pts"] = None
            # Mode pour les positions broker = mode global (demo/live)
            if "mode" not in p:
                p["mode"] = _xn_mode_setting

        # ── Ajout des trades simu OPEN ────────────────────────────────────
        # Les stratégies en force_simu (XN_STRATEGY_FORCE_SIMU) ne placent pas
        # d'ordre Ouinex donc n'apparaissent pas via broker.get_open_positions.
        # On les ajoute depuis la DB pour qu'elles soient visibles dans le
        # panneau "Positions ouvertes" du dashboard.
        # P&L live calculé depuis le dernier prix 5M Ouinex bar_store.
        import sqlite3
        last_prices: dict[str, float] = {}
        try:
            bcon = sqlite3.connect(str(PROJECT_ROOT / "journal" / "ouinex_bars.db"))
            for r in bcon.execute(
                "SELECT symbol, close FROM bars WHERE periodicity='minute5' "
                "AND (symbol, time) IN ("
                "  SELECT symbol, MAX(time) FROM bars WHERE periodicity='minute5' GROUP BY symbol"
                ")"
            ):
                last_prices[r[0]] = float(r[1])
            bcon.close()
        except Exception as e:
            logger.warning(f"[API/positions] simu last_prices indispo: {e}")

        simu_open = _query(
            f"""SELECT symbol, side, {", ".join(_meta_cols)}, order_id, mode
                 FROM trades
                WHERE status='OPEN' AND mode='simu'
             ORDER BY timestamp ASC"""
        )
        for t in simu_open:
            sym = t.get("symbol")
            entry = float(t.get("entry_price") or 0)
            vol   = float(t.get("volume") or 0)
            side  = (t.get("side") or "").upper()
            last_px = last_prices.get(sym)
            pnl_usd = None
            pnl_pts = None
            if last_px and entry and vol:
                pts = (last_px - entry) if side == "BUY" else (entry - last_px)
                pnl_pts = round(pts, 2)
                pnl_usd = round(pts * vol * _symbol_point_value(sym), 2)
            pseudo_pos = {
                "instrument_id":       sym,
                "instrument_name":     sym,
                "side":                t.get("side"),
                "entry_price":         entry,
                "current_price":       last_px,
                "stop_loss":           t.get("stop_loss"),
                "take_profit":         t.get("take_profit_1"),
                "amount":              vol,
                "margin_position_id":  t.get("order_id"),
                "pnl":                 pnl_usd,
                "pnl_pts":             pnl_pts,
                "leverage":            None,
                "mode":                "simu",
            }
            _attach_meta(pseudo_pos, t)
            positions.append(pseudo_pos)

        return jsonify({"positions": positions, "error": None})
    except Exception as e:
        logger.warning(f"[API/positions] {e}")
        return jsonify({"positions": [], "error": str(e)})


@app.route("/api/positions/<margin_position_id>/close", methods=["POST"])
def api_position_close(margin_position_id: str):
    """Ferme une position margin Ouinex via mutation dédiée."""
    try:
        from brokers.ouinex.client import OuinexClient

        async def _close():
            client = OuinexClient()
            return await client.close_margin_position(margin_position_id)

        ok = asyncio.run(_close())
        if ok:
            logger.info(f"[Dashboard] Position fermée manuellement : {margin_position_id}")
            return jsonify({"ok": True, "margin_position_id": margin_position_id})
        return jsonify({"ok": False, "error": "close_margin_position returned False"}), 500
    except Exception as e:
        logger.warning(f"[API/close] {margin_position_id} : {e}")
        return jsonify({"ok": False, "error": str(e)}), 500


@app.route("/api/positions/<margin_position_id>/sl-to-be", methods=["POST"])
def api_position_sl_to_be(margin_position_id: str):
    """Passe le SL d'une position margin à son entry price (break-even)."""
    try:
        from brokers.ouinex.client import OuinexClient

        async def _sl_be():
            client = OuinexClient()
            # Récupère la position pour avoir entry_price + leverage actuels
            positions = await client.get_open_positions()
            target = next(
                (p for p in positions if p.get("margin_position_id") == margin_position_id),
                None,
            )
            if not target:
                return None, "position introuvable côté Ouinex"
            entry = float(target.get("entry_price") or 0)
            tp    = target.get("take_profit")
            lev_raw = target.get("leverage")
            lev   = int(lev_raw or 0)
            if not entry:
                return None, "entry_price absent de la position"
            if lev < 2:
                # Refus : si Ouinex retourne leverage=0/1 ici, on ne renvoie
                # surtout pas 1 à update_position — Ouinex confirmerait alors
                # le downgrade au lieu de le révéler (incident 2026-06-03).
                return None, (
                    f"leverage actuel suspect ({lev_raw}) — BE refusé pour éviter "
                    f"un downgrade silencieux. Vérifier la position manuellement."
                )
            res = await client.update_position(
                margin_position_id=margin_position_id,
                stop_loss=entry,
                take_profit=tp,
                leverage=lev,
            )
            return res, None

        result, err = asyncio.run(_sl_be())
        if err:
            return jsonify({"ok": False, "error": err}), 400
        logger.info(f"[Dashboard] SL→BE : {margin_position_id}")
        return jsonify({"ok": True, "result": result})
    except Exception as e:
        logger.warning(f"[API/sl-to-be] {margin_position_id} : {e}")
        return jsonify({"ok": False, "error": str(e)}), 500


# ── API Coûts API Claude ──────────────────────────────────────────────────────

def _costs_query(sql: str, params: tuple = ()) -> list[dict]:
    if not COSTS_DB_PATH.exists():
        return []
    try:
        conn = sqlite3.connect(str(COSTS_DB_PATH))
        conn.row_factory = sqlite3.Row
        rows = conn.execute(sql, params).fetchall()
        conn.close()
        return [dict(r) for r in rows]
    except Exception as e:
        logger.warning(f"Costs DB error: {e}")
        return []


# `days=N` = "depuis le début du Nième jour calendaire passé en heure locale".
#   days=1  → depuis 00h00 (local) aujourd'hui
#   days=7  → depuis 00h00 (local) il y a 6 jours (= 7 jours calendaires inclus)
# Le filtre sliding window précédent (`datetime('now', '-N days')`) doublait le
# bucket "Aujourd'hui" en incluant 24h glissantes (donc moitié hier + moitié aujourd'hui).
def _since_clause(days: int) -> str:
    if days >= 9999:
        return "WHERE 1=1"
    offset = max(0, days - 1)
    # `datetime(timestamp)` parse le format 'YYYY-MM-DDTHH:MM:SS' (avec 'T') tel
    # qu'écrit par cost_tracker. Sans ce parse, la comparaison string échoue parce
    # que 'T' (0x54) > ' ' (0x20) et tous les rows du jour précédent matchent.
    return f"WHERE datetime(timestamp) >= datetime('now', 'localtime', '-{offset} days', 'start of day', 'utc')"


@app.route("/api/costs")
def api_costs():
    days = int(request.args.get("days", 30))
    rows = _costs_query(
        f"SELECT * FROM api_calls {_since_clause(days)} ORDER BY timestamp DESC"
    )
    return jsonify(rows)


@app.route("/api/costs-summary")
def api_costs_summary():
    days = int(request.args.get("days", 30))
    rows = _costs_query(
        f"SELECT * FROM api_calls {_since_clause(days)} ORDER BY timestamp"
    )
    if not rows:
        return jsonify({
            "total_usd": 0, "total_calls": 0,
            "total_input": 0, "total_output": 0,
            "by_project": {}, "by_model": {}, "by_context": {},
            "daily_series": [],
        })

    total_usd    = sum(r["cost_usd"] or 0 for r in rows)
    total_input  = sum(r["input_tokens"]  or 0 for r in rows)
    total_output = sum(r["output_tokens"] or 0 for r in rows)

    by_project: dict[str, dict] = {}
    by_model:   dict[str, dict] = {}
    by_context: dict[str, dict] = {}
    daily_map:  dict[str, float] = {}

    for r in rows:
        for key, bucket in [
            (r["project"], by_project),
            (r["model"],   by_model),
            (r["context"] or "—", by_context),
        ]:
            if key not in bucket:
                bucket[key] = {"calls": 0, "cost_usd": 0.0, "input_tokens": 0, "output_tokens": 0}
            bucket[key]["calls"]         += 1
            bucket[key]["cost_usd"]      += r["cost_usd"] or 0
            bucket[key]["input_tokens"]  += r["input_tokens"]  or 0
            bucket[key]["output_tokens"] += r["output_tokens"] or 0

        # Bucket par date LOCALE (Europe/Paris) — sinon les calls 22h-24h UTC
        # tombent sur le mauvais jour calendaire pour un user CET/CEST.
        ts = r["timestamp"]
        if _LOCAL_TZ:
            try:
                day = datetime.strptime(ts[:19], "%Y-%m-%dT%H:%M:%S") \
                              .replace(tzinfo=timezone.utc) \
                              .astimezone(_LOCAL_TZ).strftime("%Y-%m-%d")
            except ValueError:
                day = ts[:10]
        else:
            day = ts[:10]
        daily_map[day] = daily_map.get(day, 0.0) + (r["cost_usd"] or 0)

    # Arrondir les coûts
    for bucket in (by_project, by_model, by_context):
        for v in bucket.values():
            v["cost_usd"] = round(v["cost_usd"], 6)

    daily_series = [{"date": d, "cost": round(daily_map[d], 6)} for d in sorted(daily_map)]

    return jsonify({
        "total_usd":    round(total_usd, 6),
        "total_calls":  len(rows),
        "total_input":  total_input,
        "total_output": total_output,
        "by_project":   by_project,
        "by_model":     by_model,
        "by_context":   by_context,
        "daily_series": daily_series,
    })


# ── Stratégies — activation à chaud ──────────────────────────────────────────

def _read_states() -> dict:
    import json as _json
    try:
        with open(STRATEGY_STATES) as f:
            states = _json.load(f)
    except Exception:
        states = {}
    return {s: states.get(s, True) for s in _ALL_STRATEGIES}


def _write_states(states: dict) -> None:
    import json as _json
    STRATEGY_STATES.parent.mkdir(parents=True, exist_ok=True)
    with open(STRATEGY_STATES, "w") as f:
        _json.dump(states, f, indent=2)


@app.route("/api/strategies/status")
def api_strategies_status():
    return jsonify(_read_states())


@app.route("/api/strategies/toggle", methods=["POST"])
def api_strategies_toggle():
    data = request.get_json(force=True)
    name = data.get("name", "").upper()
    if name not in _ALL_STRATEGIES:
        return jsonify({"error": f"Stratégie inconnue : {name}"}), 400
    states = _read_states()
    states[name] = not states[name]
    _write_states(states)
    logger.info(f"Stratégie {name} → {'ACTIVE' if states[name] else 'INACTIVE'}")
    return jsonify({"name": name, "enabled": states[name]})


# ── Briefings IVT ─────────────────────────────────────────────────────────────

def _briefs_conn():
    if not BRIEFS_DB_PATH.exists():
        return None
    c = sqlite3.connect(str(BRIEFS_DB_PATH))
    c.row_factory = sqlite3.Row
    return c


def _briefs_query(sql: str, params: tuple = ()) -> list[dict]:
    c = _briefs_conn()
    if c is None:
        return []
    try:
        rows = c.execute(sql, params).fetchall()
        return [dict(r) for r in rows]
    except Exception:
        return []
    finally:
        c.close()


@app.route("/api/briefs")
def api_briefs():
    import json as _json
    days     = int(request.args.get("days", 7))
    coach    = request.args.get("coach", "")
    category = request.args.get("category", "")
    index    = request.args.get("index", "")

    conds  = [f"date >= date('now', '-{days} days')"]
    params: list = []
    if coach:
        conds.append("LOWER(coach) LIKE ?")
        params.append(f"%{coach.lower()}%")
    if category:
        conds.append("LOWER(category) LIKE ?")
        params.append(f"%{category.lower()}%")
    if index:
        conds.append("LOWER(indices_covered) LIKE ?")
        params.append(f"%{index.lower()}%")

    where = " AND ".join(conds)
    rows  = _briefs_query(
        f"SELECT * FROM briefs WHERE {where} ORDER BY date DESC, processed_at DESC",
        tuple(params),
    )
    for r in rows:
        for key in ("bias", "key_levels", "watchpoints", "indices_covered"):
            try:
                r[key] = _json.loads(r.get(key) or "{}")
            except Exception:
                r[key] = {}
    return jsonify(rows)


@app.route("/api/briefs/coaches")
def api_briefs_coaches():
    """Liste des coaches ayant posté un brief dans les N derniers jours (default 30).
    Triée par fréquence desc. Sert à peupler dynamiquement le dropdown filtre
    de l'onglet Briefings IVT — évite le hardcoding (qui omettait Xavier, 3VG,
    etc. et incluait Romain/Nico inactifs)."""
    try:
        days = max(1, min(int(request.args.get("days", 30)), 365))
    except (ValueError, TypeError):
        days = 30
    c = _briefs_conn()
    if c is None:
        return jsonify([])
    try:
        # GROUP BY COLLATE NOCASE pour fusionner "Benj"/"benj" si jamais.
        # COUNT ramène le coach le plus fréquent pour le casing canonique.
        rows = c.execute(
            "SELECT coach, COUNT(*) AS n FROM briefs "
            f"WHERE date >= date('now', '-{days} days') "
            "GROUP BY coach COLLATE NOCASE "
            "ORDER BY n DESC, coach ASC"
        ).fetchall()
        return jsonify([{"coach": r["coach"], "n": r["n"]} for r in rows])
    except Exception:
        return jsonify([])
    finally:
        c.close()


@app.route("/api/notifications")
def api_notifications():
    """Liste les notifications poussées vers l'app Android depuis ?since=<unix_ts>."""
    try:
        since = int(request.args.get("since", "0"))
    except (ValueError, TypeError):
        since = 0
    c = _briefs_conn()
    if c is None:
        return jsonify([])
    try:
        rows = c.execute(
            "SELECT id, created_at, kind, title, body, ticker, direction, is_arena, payload "
            "FROM notifications WHERE created_at > ? "
            "ORDER BY created_at DESC LIMIT 200",
            (since,),
        ).fetchall()
        return jsonify([dict(r) for r in rows])
    except Exception:
        return jsonify([])
    finally:
        c.close()


@app.route("/api/strategy/weekly")
def api_strategy_weekly():
    """Synthèse hebdo (dernière en cache, écrite par xnbrief-ivt.service)."""
    import json as _json
    c = _briefs_conn()
    if c is None:
        return jsonify({"error": "briefs.db introuvable"}), 503
    try:
        row = c.execute(
            "SELECT payload, generated_at, expires_at "
            "FROM weekly_strategy ORDER BY id DESC LIMIT 1"
        ).fetchone()
    except Exception:
        return jsonify({"error": "Pas de table weekly_strategy — synthèse pas encore générée"}), 404
    finally:
        c.close()
    if not row:
        return jsonify({"error": "Pas encore de synthèse"}), 404
    try:
        data = _json.loads(row["payload"])
    except Exception:
        return jsonify({"error": "Payload illisible"}), 500
    import time as _t
    data["cache_expires_at"] = row["expires_at"]
    data["cache_stale"] = row["expires_at"] < _t.time()
    return jsonify(data)


@app.route("/api/briefs/today")
def api_briefs_today():
    import json as _json
    rows = _briefs_query(
        "SELECT * FROM briefs WHERE date = date('now') ORDER BY processed_at DESC"
    )
    for r in rows:
        for key in ("bias", "key_levels", "watchpoints", "indices_covered"):
            try:
                r[key] = _json.loads(r.get(key) or "{}")
            except Exception:
                r[key] = {}
    return jsonify(rows)



# ── Health / Crash report ─────────────────────────────────────────────────────

CRASH_REPORT = PROJECT_ROOT / "logs" / "crash_report.json"

@app.route("/api/health")
def api_health():
    import json as _json
    try:
        with open(CRASH_REPORT) as f:
            return jsonify(_json.load(f))
    except Exception:
        return jsonify({"checked_at": None, "processes": {}})



# ── Démarrage standalone ───────────────────────────────────────────────────────

if __name__ == "__main__":
    try:
        _port = int(os.getenv("DASHBOARD_PORT", "5050"))
    except (TypeError, ValueError):
        _port = 5050
    app.run(host="0.0.0.0", port=_port, debug=True)
