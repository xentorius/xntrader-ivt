"""
Boucle principale XnTrader Community — stratégie MS4H.
Un job APScheduler par stratégie + jobs de maintenance (reconcile, virtual exits).
"""
import asyncio
import json
import os
import sys
import argparse
from datetime import datetime
from pathlib import Path
import pytz
from apscheduler.schedulers.asyncio import AsyncIOScheduler
from loguru import logger

from config.settings import (
    DEFAULT_BROKER, XN_MODE, DEMO_MODE,
    ACCOUNT_BALANCE, RISK_PER_TRADE_PCT,
)
from brokers.ouinex.market_data import (
    get_full_market_context,
    start_live_streams,
    stop_live_streams,
)
from agent.strategies.ms4h import MS4HStrategy
from agent.strategies.base import BaseStrategy
from agent.session import is_session_open, session_window_str
from brokers.ouinex.client import OuinexClient
from brokers.base import Order, OrderSide, OrderStatus
from risk.manager import RiskManager
from journal.database import (
    init_db, log_decision, log_trade_open, get_open_trades_sync,
    set_trade_margin_position_id,
)
from journal.reconcile import reconcile_full
from alerts.emailer import (
    send_signal_email,
    send_balance_unavailable_alert,
)

logger.add("logs/xntrader_{time:YYYY-MM-DD}.log", rotation="1 day", retention="30 days", level="INFO")

CET = pytz.timezone("Europe/Paris")
BROKERS = {"ouinex": OuinexClient}

STRATEGIES: list[BaseStrategy] = [
    MS4HStrategy(),
]

_STATES_FILE = Path(__file__).parent.parent / "config" / "strategy_states.json"

def _is_strategy_enabled(name: str) -> bool:
    """Lit l'état actif/inactif depuis config/strategy_states.json (sans cache)."""
    try:
        with open(_STATES_FILE) as f:
            return json.load(f).get(name, True)
    except Exception:
        return True   # par défaut actif si fichier absent


_FOREX_LEVERAGE_SYMBOLS = {
    "EURUSD", "GBPUSD", "AUDUSD", "NZDUSD",
    "USDJPY", "USDCHF", "USDCAD", "USDHKD", "USDTRY", "USDZAR",
    "EURJPY", "GBPJPY", "EURGBP", "EURCHF", "AUDJPY", "CHFJPY",
    "EURCAD",
}


def _strategy_leverage(strategy_name: str, symbol: str | None = None) -> int:
    """
    Levier à appliquer pour une stratégie donnée.

    Lecture par ordre :
      1. <STRATEGY_NAME>_LEVERAGE_FOREX si symbol est une paire forex (ex : MS4H_LEVERAGE_FOREX=100)
      2. <STRATEGY_NAME>_LEVERAGE (ex : MS4H_LEVERAGE)
      3. OUINEX_LEVERAGE (fallback global)
      4. 1 (sécurité)

    Note : Ouinex impose le **même levier pour toutes les positions ouvertes
    sur un instrument donné**.
    """
    name = strategy_name.upper()
    sym = (symbol or "").upper().replace("/", "").replace("-", "")
    raw: str | None = None
    if sym and sym in _FOREX_LEVERAGE_SYMBOLS:
        raw = os.getenv(f"{name}_LEVERAGE_FOREX")
    if not raw:
        raw = os.getenv(f"{name}_LEVERAGE") or os.getenv("OUINEX_LEVERAGE", "1")
    try:
        return max(int(raw), 1)
    except ValueError:
        return 1


async def _ms4h_monitor_be(
    broker: OuinexClient,
    instrument_id: str,
    entry_price: float,
    tp2: float,
    t1_order_id: str,
    t2_order_id: str,
    leverage: int,
    poll_interval: int = 10,
    max_duration_s: int = 24 * 3600,
) -> None:
    """
    Surveille un trade MS4H splitté en 2 tranches.
    Quand la tranche 1 (TP1) ferme, déplace le SL de la tranche 2 à `entry_price` (BE).
    Sort dès que la tranche 2 a fermé ou après max_duration_s.
    """
    t1_pos_id: str | None = None
    t2_pos_id: str | None = None
    t1_was_open = False
    elapsed = 0
    while elapsed < max_duration_s:
        await asyncio.sleep(poll_interval)
        elapsed += poll_interval
        try:
            positions = await broker.get_open_positions(instrument_id)
            for p in positions:
                mo  = p.get("margin_order_id")
                pid = p["margin_position_id"]
                if mo == t1_order_id and t1_pos_id is None:
                    t1_pos_id = pid
                if mo == t2_order_id and t2_pos_id is None:
                    t2_pos_id = pid
            open_pids = {p["margin_position_id"] for p in positions}

            if t1_pos_id and t1_pos_id in open_pids:
                t1_was_open = True
                continue
            if t1_was_open and t1_pos_id and t1_pos_id not in open_pids:
                if t2_pos_id and t2_pos_id in open_pids:
                    try:
                        await broker.update_position(
                            margin_position_id = t2_pos_id,
                            stop_loss  = entry_price,
                            take_profit= tp2,
                            leverage   = leverage,
                        )
                        logger.info(
                            f"[MS4H] {instrument_id} tranche 1 fermée → SL→BE sur tranche 2 "
                            f"(BE={entry_price})"
                        )
                    except Exception as e:
                        logger.warning(f"[MS4H] {instrument_id} BE update échoué : {e}")
                return
        except Exception as e:
            logger.debug(f"[MS4H] Monitor BE {instrument_id} erreur : {e}")

    logger.info(f"[MS4H] Monitor BE {instrument_id} arrêté (timeout)")


risk = RiskManager()
broker_instance = None
balance_client = None   # client dédié lecture balance, actif même en simu
xn_mode = XN_MODE       # "simu" | "demo" | "live" — modifiable au runtime via --mode
demo_mode = DEMO_MODE   # alias rétrocompat : True ⇔ xn_mode == "simu"

# Override per-stratégie : force "simu" pour les stratégies listées dans
# XN_STRATEGY_FORCE_SIMU (CSV). Compteurs db, anti-pyramidage, cooldown SL et
# place_order tous bypassés/isolés sur ces stratégies.
_STRATEGY_FORCE_SIMU = set(s.strip().upper() for s in os.getenv("XN_STRATEGY_FORCE_SIMU", "").split(",") if s.strip())

def _effective_mode(strategy_name: str) -> str:
    """Retourne le mode effectif pour cette stratégie ('simu' si forcé, sinon XN_MODE)."""
    if strategy_name and strategy_name.upper() in _STRATEGY_FORCE_SIMU:
        return "simu"
    return xn_mode


_ACCOUNT_BALANCE_FALLBACK = float(os.getenv("ACCOUNT_BALANCE_FALLBACK_USDT", "1500"))


async def _get_live_balance(strict: bool = False) -> float:
    """Retourne l'equity Ouinex en USDT (total + open PnL).

    strict=True  : raise si balance live indispo — pour les usages critiques
                   (sizing d'un trade qu'on placera réellement).
    strict=False : fallback prudent ACCOUNT_BALANCE_FALLBACK_USDT (default 1500)
                   pour les usages informatifs (email signal, affichage).
    """
    if balance_client:
        try:
            return await balance_client.get_balance_usdt()
        except Exception as e:
            if strict:
                logger.error(f"Balance live indisponible ({e}) — refus strict")
                raise
            logger.warning(
                f"Balance live indisponible ({e}) — fallback prudent "
                f"{_ACCOUNT_BALANCE_FALLBACK} USDT (usage non critique)"
            )
    return _ACCOUNT_BALANCE_FALLBACK


async def _get_free_balance() -> float:
    """Free balance Ouinex en USDT (cash dispo, hors collateral bloqué). Pour checks margin."""
    if balance_client:
        try:
            return await balance_client.get_free_balance_usdt()
        except Exception as e:
            logger.warning(f"Free balance indisponible ({e}) — fallback equity")
            try:
                return await balance_client.get_balance_usdt()
            except Exception:
                pass
    return ACCOUNT_BALANCE


def _count_xn_open_trade_groups(mode: str | None = None) -> int:
    """
    Compte les trades XnTrader OPEN en DB, regroupés par (strategy, symbol, side, minute).
    Évite que les tranches multiples (T1/T2 d'une même décision) soient comptées
    comme N positions distinctes. Source de vérité pour MAX_OPEN_POSITIONS quand
    Ouinex agrège les positions en une seule entrée.
    """
    try:
        rows = get_open_trades_sync()
    except Exception as e:
        logger.warning(f"[Runner] count_xn_open_trade_groups : {e}")
        return 0
    if mode:
        rows = [r for r in rows if (r.get("mode") or "").lower() == mode.lower()]
    groups: set[tuple] = set()
    for r in rows:
        ts = (r.get("timestamp") or "")[:16]   # YYYY-MM-DDTHH:MM
        groups.add((r.get("strategy"), r.get("symbol"), (r.get("side") or "").upper(), ts))
    return len(groups)


def _has_xn_open_same_side(symbol: str, side: str, mode: str | None = None) -> bool:
    """True si un trade XnTrader OPEN existe déjà sur (symbol, side) — anti-pyramidage."""
    try:
        rows = get_open_trades_sync()
    except Exception:
        return False
    side_up   = (side or "").upper()
    symbol_up = (symbol or "").upper()
    for r in rows:
        if mode and (r.get("mode") or "").lower() != mode.lower():
            continue
        if (r.get("symbol") or "").upper() != symbol_up:
            continue
        if (r.get("side") or "").upper() != side_up:
            continue
        return True
    return False


def _check_sl_cooldown(symbol: str, side: str, mode: str) -> int:
    """Retourne minutes restantes de cooldown post-SL (0 si pas de cooldown).

    Évite de re-rentrer sur (symbol, side) juste après qu'un SL ait été pris
    sur la même paire — symptôme de consolidation/range.

    Cooldown progressif : si N SL en moins de XN_COOLDOWN_LOOKBACK_MIN minutes
    sur (symbol, side), on étend à XN_COOLDOWN_AFTER_NSL_MIN.

    Tunables env :
      XN_COOLDOWN_AFTER_SL_MIN     : cooldown standard (default 30 min, 0 = off)
      XN_COOLDOWN_AFTER_NSL_MIN    : cooldown étendu si N SL récents (default 240 min)
      XN_COOLDOWN_NSL_THRESHOLD    : seuil N (default 2)
      XN_COOLDOWN_LOOKBACK_MIN     : fenêtre pour compter les SL (default 120 min)
      XN_COOLDOWN_AFTER_SL_SAMEDIR : "true" (default) = même side, "false" = symbol
    """
    import sqlite3 as _sql
    from journal.database import DB_PATH
    cooldown_min = int(os.getenv("XN_COOLDOWN_AFTER_SL_MIN", "30"))
    if cooldown_min <= 0:
        return 0
    cooldown_ext_min = int(os.getenv("XN_COOLDOWN_AFTER_NSL_MIN", "240"))
    nsl_threshold = int(os.getenv("XN_COOLDOWN_NSL_THRESHOLD", "2"))
    lookback_min = int(os.getenv("XN_COOLDOWN_LOOKBACK_MIN", "120"))
    same_dir_only = (os.getenv("XN_COOLDOWN_AFTER_SL_SAMEDIR", "true") or "true").lower() in ("1","true","yes")
    side_up = (side or "").upper()
    try:
        with _sql.connect(DB_PATH) as conn:
            limit = max(nsl_threshold, 1)
            if same_dir_only:
                q = f"""SELECT closed_at FROM trades
                       WHERE symbol=? AND UPPER(side)=? AND result IN ('SL','LOSS')
                         AND mode=? AND closed_at IS NOT NULL
                         AND strategy NOT IN ('MANUAL') AND strategy NOT LIKE 'TEST_%'
                       ORDER BY closed_at DESC LIMIT {limit}"""
                params = (symbol, side_up, mode)
            else:
                q = f"""SELECT closed_at FROM trades
                       WHERE symbol=? AND result IN ('SL','LOSS')
                         AND mode=? AND closed_at IS NOT NULL
                         AND strategy NOT IN ('MANUAL') AND strategy NOT LIKE 'TEST_%'
                       ORDER BY closed_at DESC LIMIT {limit}"""
                params = (symbol, mode)
            rows = conn.execute(q, params).fetchall()
            if not rows:
                return 0
            from datetime import timezone as _tz
            parsed = []
            for row in rows:
                if not row[0]:
                    continue
                closed = datetime.fromisoformat(row[0])
                if closed.tzinfo is None:
                    closed = closed.replace(tzinfo=_tz.utc)
                parsed.append(closed)
            if not parsed:
                return 0
            now_utc = datetime.now(parsed[0].tzinfo)

            applied_cd = cooldown_min
            recent_sl_in_lookback = sum(
                1 for c in parsed
                if (now_utc - c).total_seconds() / 60 <= lookback_min
            )
            if recent_sl_in_lookback >= nsl_threshold:
                applied_cd = cooldown_ext_min
                logger.info(
                    f"[Cooldown] {symbol} {side_up} : {recent_sl_in_lookback} SL "
                    f"dans les {lookback_min} dernières min → cooldown étendu "
                    f"{cooldown_min}→{applied_cd} min"
                )

            last_closed = parsed[0]
            elapsed_min = (now_utc - last_closed).total_seconds() / 60
            remaining = applied_cd - elapsed_min
            return max(0, int(remaining))
    except Exception as e:
        logger.debug(f"[Cooldown] check échec ({e}) — pas de cooldown appliqué")
        return 0


async def _refuse_post_signal(
    decision: dict, strategy: str, symbol: str, reason: str,
) -> None:
    """Log + journalise un rejet pendant l'exec."""
    await log_decision(decision, executed=False, skip_reason=reason, strategy=strategy)


# Cache USDJPY pour convertir les SL/notional des cross JPY en USD.
# TTL 10 min : le rate bouge lentement vs durée d'analyse (quelques sec).
# Fallback env USDJPY_REF si fetch live indispo.
_USDJPY_CACHE: dict = {"value": None, "ts": 0.0}
_USDJPY_TTL_SEC = 600.0


async def _get_usdjpy_rate() -> float | None:
    """USDJPY live (cache 10 min). None si indispo → risk/manager fallback USDJPY_REF."""
    import time as _time
    now = _time.time()
    if _USDJPY_CACHE["value"] and (now - _USDJPY_CACHE["ts"]) < _USDJPY_TTL_SEC:
        return _USDJPY_CACHE["value"]
    try:
        from brokers.ouinex.market_data import get_quote
        q = await get_quote("USDJPY")
        px = q.get("close") if q else None
        if px and px > 0:
            _USDJPY_CACHE["value"] = float(px)
            _USDJPY_CACHE["ts"] = now
            return float(px)
    except Exception as e:
        logger.debug(f"[USDJPY] fetch échec ({e}) — fallback USDJPY_REF côté risk")
    return None


def is_ny_session_opening() -> bool:
    now = datetime.now(CET)
    return now.hour == 21 and 15 <= now.minute < 30


def is_weekend() -> bool:
    now = datetime.now(CET)
    if now.weekday() == 5:
        return True
    if now.weekday() == 6 and now.hour < 23:
        return True
    return False


def is_trading_hours() -> bool:
    return not is_weekend() and not is_ny_session_opening()


async def run_strategy_cycle(strategy: BaseStrategy):
    """Lance un cycle d'analyse pour tous les instruments d'une stratégie."""
    if not _is_strategy_enabled(strategy.name):
        logger.debug(f"[{strategy.name}] Désactivée via dashboard — cycle ignoré")
        return
    if not is_trading_hours():
        logger.debug(f"[{strategy.name}] Hors heures de trading, cycle ignoré")
        return

    logger.info(f"=== [{strategy.name}] Cycle — {datetime.now(CET).strftime('%H:%M CET')} ===")

    for symbol in strategy.symbols:
        await analyze_and_trade(strategy, symbol)
        await asyncio.sleep(2)


async def analyze_and_trade(strategy: BaseStrategy, symbol: str):
    """Cycle complet pour un symbole et une stratégie donnée."""
    try:
        # Mode effectif (peut être 'simu' si stratégie dans XN_STRATEGY_FORCE_SIMU)
        eff_mode = _effective_mode(strategy.name)

        context = await get_full_market_context(symbol)
        open_positions = await broker_instance.get_open_positions() if broker_instance else []
        # Compteur DB-side : protège contre l'agrégation Ouinex (toutes positions d'un
        # même symbole+side fusionnées en une seule entrée broker) et contre le mode
        # simu où broker.get_open_positions ne reflète pas les trades simulés.
        db_open_groups = _count_xn_open_trade_groups(eff_mode)
        effective_open = db_open_groups if eff_mode == "simu" else max(len(open_positions), db_open_groups)

        decision = await strategy.analyze(
            symbol=symbol,
            open_positions=effective_open,
            daily_losses=risk.consecutive_losses,
            market_context=context
        )

        await log_decision(decision, executed=False, strategy=strategy.name)

        ok, reason = risk.validate_decision(decision, effective_open, strategy_name=strategy.name)
        if not ok:
            detail = decision.get("reasoning") or decision.get("wait_reason") or reason
            logger.info(f"[{strategy.name}] {symbol} ignoré: {reason} — {detail}")
            await log_decision(decision, executed=False, skip_reason=reason, strategy=strategy.name)
            return

        action = decision.get("action", "")
        if action not in ("BUY", "SELL"):
            return

        # Anti-pyramidage : refuse une 2e entrée XnTrader sur le même (symbol, side).
        if _has_xn_open_same_side(symbol, action, eff_mode):
            msg = f"trade {action} {symbol} déjà OPEN — anti-pyramidage"
            logger.info(f"[{strategy.name}] {symbol} ignoré : {msg}")
            await log_decision(decision, executed=False, skip_reason=msg, strategy=strategy.name)
            return

        # Cooldown post-SL : si on a pris un SL récemment sur (symbol, side),
        # attendre que le cooldown s'écoule pour éviter le double-SL en
        # consolidation/range.
        remaining_min = _check_sl_cooldown(symbol, action, eff_mode)
        if remaining_min > 0:
            msg = (
                f"cooldown post-SL actif sur {action} {symbol} — "
                f"{remaining_min} min restantes"
            )
            logger.info(f"[{strategy.name}] {symbol} ignoré : {msg}")
            await log_decision(decision, executed=False, skip_reason=msg, strategy=strategy.name)
            return

        # ── Alerte email — envoyée APRÈS validation de l'exec (pas de notif fantôme) ──
        sl_dist = abs(decision.get("entry_price", 0) - decision.get("stop_loss", 0))

        async def _emit_signal_email_now(volume_real: float | None = None) -> None:
            usdjpy_email = await _get_usdjpy_rate() if symbol.upper().endswith("JPY") else None
            if volume_real is not None:
                vol_email = volume_real
            else:
                live_bal_for_email = await _get_live_balance()
                vol_email = risk.calculate_volume(
                    symbol=symbol,
                    entry=decision.get("entry_price", 0),
                    stop_loss=decision.get("stop_loss", 0),
                    account_balance=live_bal_for_email,
                    usdjpy_rate=usdjpy_email,
                )
            await asyncio.get_event_loop().run_in_executor(None, lambda: send_signal_email(
                strategy   = strategy.name,
                symbol     = symbol,
                action     = decision.get("action", ""),
                scenario   = decision.get("scenario", strategy.name),
                entry      = decision.get("entry_price", 0),
                sl         = decision.get("stop_loss", 0),
                tp1        = decision.get("take_profit_1") or decision.get("take_profit", 0),
                tp2        = decision.get("take_profit_2"),
                tp3        = decision.get("take_profit_3"),
                volume     = vol_email,
                risk_usd   = vol_email * sl_dist,
                leverage   = _strategy_leverage(strategy.name, symbol),
                open_pos   = len(open_positions),
                max_pos    = int(os.getenv("MAX_OPEN_POSITIONS", "2")),
                confidence = decision.get("confidence", 7),
                reasoning  = decision.get("reasoning", ""),
                source     = "XnTrader",
            ))

        side = OrderSide.BUY if action == "BUY" else OrderSide.SELL

        # Sizing : balance live obligatoire en demo/live ; en simu, fallback toléré.
        if eff_mode == "simu":
            live_balance = await _get_live_balance(strict=False)
        else:
            try:
                live_balance = await _get_live_balance(strict=True)
            except Exception as e:
                msg = f"balance Ouinex indispo ({e}) — trade refusé (sizing impossible)"
                logger.error(f"[{strategy.name}] {symbol} {action} REFUSÉ : {msg}")
                try:
                    send_balance_unavailable_alert(
                        strategy=strategy.name, symbol=symbol,
                        action=action,
                        entry=decision.get("entry_price", 0),
                        sl=decision.get("stop_loss", 0),
                        error=str(e),
                    )
                except Exception as mail_err:
                    logger.warning(f"[{strategy.name}] Email balance-unavailable échec : {mail_err}")
                await log_decision(decision, executed=False, skip_reason=msg, strategy=strategy.name)
                return

        # Cross JPY : fetch USDJPY live pour conversion correcte SL→USD.
        usdjpy_for_trade = (
            await _get_usdjpy_rate() if symbol.upper().endswith("JPY") else None
        )
        volume = risk.calculate_volume(
            symbol=symbol,
            entry=decision["entry_price"],
            stop_loss=decision["stop_loss"],
            account_balance=live_balance,
            point_value_usdt=1.0,
            usdjpy_rate=usdjpy_for_trade,
        )

        # Cap volume max par instrument (override via MAX_VOLUME_<SYMBOL> dans .env)
        max_vol_raw = os.getenv(f"MAX_VOLUME_{symbol.upper()}")
        if max_vol_raw:
            try:
                max_vol = float(max_vol_raw)
                if volume > max_vol:
                    logger.warning(
                        f"[{strategy.name}] {symbol} volume {volume} capé à {max_vol} "
                        f"(MAX_VOLUME_{symbol.upper()})"
                    )
                    volume = max_vol
            except ValueError:
                logger.warning(
                    f"[{strategy.name}] MAX_VOLUME_{symbol.upper()}={max_vol_raw!r} invalide, ignoré"
                )

        risk_amount = live_balance * (RISK_PER_TRADE_PCT / 100)
        sl_dist = abs(decision["entry_price"] - decision["stop_loss"])

        # Split en 2 tranches si TP2 fourni : chaque tranche = ½ qty avec son propre TP.
        # La tranche 1 cible TP1, la tranche 2 cible TP2 et passera en BE quand TP1 ferme.
        tp1 = decision.get("take_profit_1")
        tp2 = decision.get("take_profit_2")
        split_enabled = (
            tp1 is not None
            and tp2 is not None
            and abs(tp2 - tp1) > 1e-6
        )
        if split_enabled:
            qty_per_tranche = round(volume / 2, 4)
            if qty_per_tranche < 0.01:
                # Trop petit pour splitter proprement — fallback single-lot
                split_enabled = False
        if split_enabled:
            tranches = [
                {"qty": qty_per_tranche, "tp": tp1, "label": "T1"},
                {"qty": round(volume - qty_per_tranche, 4), "tp": tp2, "label": "T2"},
            ]
        else:
            tranches = [{"qty": volume, "tp": tp1, "label": "T1"}]

        logger.info(
            f"[{strategy.name}] Wallet: {live_balance:.2f} USDT | "
            f"Risque: {risk_amount:.2f} USDT ({RISK_PER_TRADE_PCT:.1f}%) | "
            f"SL: {sl_dist:.1f}pts | Volume: {volume} lots ({len(tranches)} tranche(s)) | "
            f"Perte max si SL: {sl_dist * volume:.2f} USDT"
        )

        # Filtre session Ouinex per-symbole (heures officielles).
        # Évite les ordres rejetés hors session (ex: GER40 hors 03:05-23:15).
        if not is_session_open(symbol):
            msg = f"hors session Ouinex {symbol} ({session_window_str(symbol)})"
            logger.info(f"[{strategy.name}] {symbol} ordre annulé : {msg}")
            await _refuse_post_signal(decision, strategy.name, symbol, msg)
            return

        # ── Mode simu : pas d'ordre broker, journalisation DB seulement ──
        # Le virtual exit watcher fermera le trade quand SL/TP sera touché.
        if eff_mode == "simu":
            trade_ids = []
            for tranche in tranches:
                oid = f"simu-{strategy.name}-{symbol}-{int(asyncio.get_event_loop().time()*1000)}"
                tranche_order = Order(
                    broker=DEFAULT_BROKER,
                    symbol=symbol,
                    side=side,
                    volume=tranche["qty"],
                    entry_price=decision["entry_price"],
                    stop_loss=decision["stop_loss"],
                    take_profit=tranche["tp"] or 0,
                )
                tranche_order.order_id = oid
                tranche_order.status   = OrderStatus.OPEN
                tid = await log_trade_open(tranche_order, decision, strategy=strategy.name, mode="simu")
                trade_ids.append(tid)
                logger.info(
                    f"[{strategy.name}][SIMU] {symbol} {side.value} qty={tranche['qty']} "
                    f"SL={decision['stop_loss']} TP={tranche['tp']} (pas d'ordre Ouinex)"
                )
            logger.success(
                f"[{strategy.name}][SIMU] Trade(s) #{trade_ids} journalisé(s): "
                f"{side.value} {volume} {symbol} @ {decision['entry_price']}"
            )
            await log_decision(decision, executed=True, strategy=strategy.name)
            try:
                await _emit_signal_email_now(volume_real=volume)
            except Exception as mail_err:
                logger.warning(f"[{strategy.name}] Email signal échec : {mail_err}")
            return

        # ── Mode demo/live : ordres réels Ouinex ──
        # Résolution de l'instrument_id Ouinex (ex: GER40→GER40, US500→SPX500)
        instrument_id = await broker_instance.find_instrument_id(symbol)
        if not instrument_id:
            logger.error(f"[{strategy.name}] Instrument introuvable pour {symbol} — ordre annulé")
            await _refuse_post_signal(
                decision, strategy.name, symbol, f"Instrument {symbol} introuvable"
            )
            return

        leverage = _strategy_leverage(strategy.name, symbol)

        # Garde-fou margin + équilibrage SL/volume.
        # Si MARGIN_AUTOCAP=true (défaut) : RiskManager.adapt_volume_and_sl
        # équilibre volume et SL (cap au max margin guard, step min broker,
        # skip propre si l'élargissement dépasse RISK_SL_MAX_WIDEN_FACTOR).
        # Si MARGIN_AUTOCAP=false : comportement legacy (rejet sec).
        margin_safety = float(os.getenv("MARGIN_SAFETY_PCT", "0.15"))
        free_balance  = await _get_free_balance()
        autocap = (os.getenv("MARGIN_AUTOCAP", "true") or "true").lower() in ("1","true","yes")

        if autocap:
            adapted_vol, adapted_sl, adapt_reason = risk.adapt_volume_and_sl(
                symbol=symbol,
                entry=decision["entry_price"],
                stop_loss=decision["stop_loss"],
                target_volume=volume,
                free_balance=free_balance,
                leverage=leverage,
                margin_safety_pct=margin_safety,
                usdjpy_rate=usdjpy_for_trade,
            )
            if adapted_vol is None:
                logger.warning(
                    f"[{strategy.name}] {symbol} ordre annulé (adapt) : {adapt_reason}"
                )
                await _refuse_post_signal(decision, strategy.name, symbol, adapt_reason)
                return
            if abs(adapted_vol - volume) > 1e-9 or abs(adapted_sl - decision["stop_loss"]) > 1e-9:
                logger.warning(
                    f"[{strategy.name}] {symbol} adapté : {adapt_reason} "
                    f"(vol {volume:.4f}→{adapted_vol:.4f} | SL {decision['stop_loss']}→{adapted_sl})"
                )
                # Re-size tranches proportionnellement, applique nouveau SL
                if tranches and sum(t["qty"] for t in tranches) > 0:
                    ratio = adapted_vol / sum(t["qty"] for t in tranches)
                    for t in tranches:
                        t["qty"] = round(t["qty"] * ratio, 4)
                volume = adapted_vol
                decision["stop_loss"] = adapted_sl
        else:
            # Legacy : rejet sec si margin requise dépasse la limite
            required_margin = volume * decision["entry_price"] / max(leverage, 1)
            if required_margin > free_balance * margin_safety:
                msg = (
                    f"margin requise {required_margin:.2f}$ > limite {free_balance * margin_safety:.2f}$ "
                    f"(={margin_safety:.0%} de free {free_balance:.2f}$) — vol={volume} "
                    f"lev={leverage}x. Augmente le levier ou réduis le sizing."
                )
                logger.warning(f"[{strategy.name}] {symbol} ordre annulé : {msg}")
                await _refuse_post_signal(decision, strategy.name, symbol, msg)
                return

        # Collapse multi-tranches si la plus petite tombe sous le step broker.
        # Cas typique forex (step=1000) : cap margin descend le volume sous
        # 2× step, donc le split en 2 tranches produit 2 qty arrondies à 0.
        # On préfère 1 tranche unique (TP1) plutôt qu'un rejet runtime.
        if len(tranches) > 1:
            step_min = risk.step_min_for(symbol)
            min_qty = min(t["qty"] for t in tranches)
            if min_qty < step_min:
                total_qty = sum(t["qty"] for t in tranches)
                kept_tp = tranches[0]["tp"]
                logger.warning(
                    f"[{strategy.name}] {symbol} collapse {len(tranches)} tranches → 1 "
                    f"(min qty {min_qty:.4f} < step {step_min}, vol total {total_qty:.4f}, "
                    f"TP={kept_tp})"
                )
                tranches = [{"qty": total_qty, "tp": kept_tp, "label": "T1"}]

        placed_orders: list[tuple[str, dict]] = []
        for tranche in tranches:
            try:
                oid = await broker_instance.place_order(
                    instrument_id = instrument_id,
                    side          = side.value.lower(),
                    quantity      = tranche["qty"],
                    stop_loss     = decision["stop_loss"],
                    take_profit   = tranche["tp"],
                    leverage      = leverage,
                )
            except RuntimeError as e:
                err_str = str(e)
                if "LEVERAGE_CANNOT_BE_CHANGED" in err_str or "Leverage cannot be changed" in err_str:
                    msg = (
                        f"Ouinex refuse lev={leverage}x pour {instrument_id} — "
                        f"une position est déjà ouverte avec un autre levier. "
                        f"Ferme la position legacy ou aligne le levier des stratégies."
                    )
                    logger.warning(f"[{strategy.name}] {symbol} {tranche['label']} annulé : {msg}")
                    if not placed_orders:
                        await _refuse_post_signal(decision, strategy.name, symbol, msg)
                        return
                    # Tranche 1 déjà ouverte, on continue avec ce qu'on a
                    break
                raise
            except Exception as e:
                logger.error(
                    f"[{strategy.name}] {symbol} échec tranche {tranche['label']}: {e}"
                )
                if not placed_orders:
                    raise
                # Tranche 1 ouverte, on log et on continue avec ce qu'on a
                break
            placed_orders.append((oid, tranche))
            await asyncio.sleep(0.3)

        if not placed_orders:
            return

        # Journaliser : un trade par tranche envoyée
        trade_ids = []
        for oid, tranche in placed_orders:
            tranche_order = Order(
                broker=DEFAULT_BROKER,
                symbol=symbol,
                side=side,
                volume=tranche["qty"],
                entry_price=decision["entry_price"],
                stop_loss=decision["stop_loss"],
                take_profit=tranche["tp"] or 0,
            )
            tranche_order.order_id = oid
            tranche_order.status   = OrderStatus.OPEN
            tid = await log_trade_open(tranche_order, decision, strategy=strategy.name, mode=eff_mode)
            trade_ids.append(tid)

        # Récupère le margin_position_id Ouinex et le rattache aux trades DB.
        # Indispensable pour le reconcile dashboard. En mode netting, toutes les
        # tranches d'un même (symbol,side) partagent le même margin_position_id.
        if broker_instance and trade_ids:
            try:
                positions = await broker_instance.get_open_positions(
                    instrument_id=instrument_id
                )
                side_str = side.value.lower()
                match = next(
                    (p for p in positions
                     if p.get("side", "").lower() == side_str
                     and p.get("instrument_id") == instrument_id),
                    None,
                )
                if match and match.get("margin_position_id"):
                    mpid = match["margin_position_id"]
                    for tid in trade_ids:
                        await set_trade_margin_position_id(tid, mpid)
                    logger.info(
                        f"[{strategy.name}] {symbol} trade(s) #{trade_ids} "
                        f"liés à mpid={mpid}"
                    )
                else:
                    logger.warning(
                        f"[{strategy.name}] {symbol} margin_position_id "
                        f"non trouvé pour trade(s) #{trade_ids}"
                    )
            except Exception as e:
                logger.warning(
                    f"[{strategy.name}] {symbol} récup margin_position_id "
                    f"échec : {e}"
                )

        logger.success(
            f"[{strategy.name}] Trade(s) #{trade_ids} ouvert(s): "
            f"{side.value} {volume} {symbol} @ {decision['entry_price']} "
            f"({len(placed_orders)} tranche(s))"
        )
        await log_decision(decision, executed=True, strategy=strategy.name)
        # Volume = total réel des tranches effectivement placées (peut être <
        # volume initial si une tranche a échoué après la première).
        placed_volume = sum(t["qty"] for _, t in placed_orders)
        try:
            await _emit_signal_email_now(volume_real=placed_volume)
        except Exception as mail_err:
            logger.warning(f"[{strategy.name}] Email signal échec : {mail_err}")

        # Si on a bien 2 tranches, lancer le monitor BE-on-TP1 en tâche de fond
        if len(placed_orders) == 2:
            t1_oid, _ = placed_orders[0]
            t2_oid, _ = placed_orders[1]
            asyncio.create_task(_ms4h_monitor_be(
                broker        = broker_instance,
                instrument_id = instrument_id,
                entry_price   = decision["entry_price"],
                tp2           = tp2,
                t1_order_id   = t1_oid,
                t2_order_id   = t2_oid,
                leverage      = leverage,
            ))

    except Exception as e:
        logger.exception(f"[{strategy.name}] Erreur analyse {symbol}: {e}")


async def _reconcile_job():
    """Job APScheduler : réconcilie DB ↔ Ouinex (groupes agrégés + backfill orphelins)."""
    if not broker_instance:
        return
    try:
        out = await reconcile_full(broker_instance, mode=xn_mode, lookback=100)
        if out["closed_groups"] or out["backfilled"] or out["closed_matched"]:
            logger.info(
                f"[Reconcile] groupes={out['closed_groups']}({out['closed_trades']} trades) "
                f"backfill={out['backfilled']} match1to1={out['closed_matched']}"
            )
        else:
            # Heartbeat 1× toutes les 5 minutes pour confirmer que le job tourne sans spammer
            now_min = datetime.now(CET).minute
            if now_min % 5 == 0:
                logger.info(
                    f"[Reconcile] tick ok (rien à faire) skip={out['skipped_already']}"
                )
    except Exception as e:
        logger.warning(f"[Reconcile] échec : {e}")


async def main(mode: str = None):
    """
    `mode` : "simu" | "demo" | "live" — si None, utilise XN_MODE chargé depuis .env.
    """
    global broker_instance, balance_client, demo_mode, xn_mode
    if mode:
        xn_mode = mode
        demo_mode = (mode == "simu")
    send_orders = (xn_mode in ("demo", "live"))

    logger.info(f"XnTrader démarré | Mode: {xn_mode.upper()} | Broker: {DEFAULT_BROKER}")
    for s in STRATEGIES:
        logger.info(f"  Stratégie [{s.name}] — {len(s.symbols)} instruments, toutes les {s.interval_minutes} min")

    await init_db()

    # Client balance — toujours actif pour lire le wallet (même en simu)
    try:
        balance_client = OuinexClient()
        bal = await balance_client.get_balance_usdt()
        logger.info(f"Wallet Ouinex ({xn_mode}): {bal:.2f} USDT")
    except Exception as e:
        logger.warning(f"Balance Ouinex indisponible: {e} — fallback config {ACCOUNT_BALANCE} USDT")
        balance_client = None

    if send_orders:
        BrokerClass = BROKERS.get(DEFAULT_BROKER, OuinexClient)
        broker_instance = BrokerClass()
        connected = await broker_instance.connect()
        if not connected:
            logger.error("Impossible de connecter au broker. Arrêt.")
            return

    scheduler = AsyncIOScheduler(timezone=CET)

    for strategy in STRATEGIES:
        scheduler.add_job(
            run_strategy_cycle,
            "interval",
            minutes=strategy.interval_minutes,
            args=[strategy],
            id=f"cycle_{strategy.name}"
        )

    # Réconciliation — synchronise xntrader.db avec Ouinex toutes les minutes.
    # Ferme les groupes de tranches dont l'agrégat correspond à une closed_position
    # broker, et backfill les trades clôturés inconnus de la DB. Skipée en simu.
    if send_orders:
        scheduler.add_job(
            _reconcile_job,
            "interval",
            minutes=1,
            id="reconcile",
        )

    # Virtual exit watcher — ferme les trades simu OPEN quand SL/TP touche.
    # Indispensable en mode simu (pas d'ordre Ouinex donc pas de close broker) :
    # sans lui, ni le P&L ni l'historique des trades simulés ne se remplissent.
    if xn_mode == "simu" or _STRATEGY_FORCE_SIMU:
        from agent.simu.virtual_exit_watcher import check_simu_exits as _check_simu_exits

        async def _virtual_exit_job():
            try:
                res = await _check_simu_exits()
                if res.get("closed_sl", 0) + res.get("closed_tp", 0) > 0:
                    logger.info(f"[VIRTUAL_EXIT] {res}")
            except Exception as e:
                logger.warning(f"[VIRTUAL_EXIT] job KO : {e}")

        scheduler.add_job(
            _virtual_exit_job,
            "interval",
            seconds=int(os.getenv("VIRTUAL_EXIT_INTERVAL_SEC", "60")),
            id="virtual_exit_watcher",
        )
        logger.info("[VIRTUAL_EXIT] Watcher armé (every 60s) pour les trades simu")

    # WS live streams Ouinex — alimente buffer + bar_store en continu
    all_symbols = sorted({sym for s in STRATEGIES for sym in s.symbols})
    await start_live_streams(all_symbols, ("minute5", "minute15"))

    scheduler.start()
    logger.success(f"Scheduler démarré avec {len(STRATEGIES)} stratégie(s).")

    # systemd watchdog (cf WatchdogSec= du unit) : ready + ping périodique.
    # Détecte les gels event-loop (incl. blocage sync involontaire dans une stratégie).
    from utils.sd_notify import ready as _sd_ready, watchdog_loop as _sd_watchdog_loop
    _sd_ready()
    asyncio.create_task(_sd_watchdog_loop())

    # Premier cycle immédiat pour chaque stratégie
    for strategy in STRATEGIES:
        await run_strategy_cycle(strategy)

    try:
        while True:
            await asyncio.sleep(60)
    except (KeyboardInterrupt, SystemExit):
        logger.info("Arrêt XnTrader...")
        scheduler.shutdown()
        await stop_live_streams()
        if broker_instance:
            await broker_instance.disconnect()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="XnTrader Community — Agent de trading automatique (MS4H)")
    parser.add_argument(
        "--mode",
        choices=["simu", "demo", "live"],
        default=None,
        help="Force le mode d'exécution. Sinon lit XN_MODE depuis .env. "
             "simu = aucun ordre envoyé. demo = ordres sur compte démo Ouinex. "
             "live = ordres sur compte réel Ouinex."
    )
    parser.add_argument("--yes", action="store_true",
                        help="Skip la confirmation interactive en mode live")
    args = parser.parse_args()

    target_mode = args.mode or XN_MODE
    if target_mode == "live" and not args.yes:
        confirm = input("⚠️  MODE LIVE — Ordres réels sur compte Ouinex live. Confirmer ? (oui/non): ")
        if confirm.lower() != "oui":
            print("Annulé.")
            sys.exit(0)

    asyncio.run(main(mode=target_mode))
