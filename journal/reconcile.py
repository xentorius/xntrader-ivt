"""
Réconciliation MS4H — synchronise xntrader.db avec l'état réel Ouinex.

Pourquoi : les trades MS4H sont insérés OPEN à l'ouverture mais le runner n'a pas
de hook de close (contrairement à IVT). Sans ça les stats du dashboard restent à 0.

Stratégie :
1. Backfill des positions clôturées Ouinex absentes en DB → INSERT strategy='MANUAL'
2. Match des trades DB OPEN avec un closed_margin_position correspondant → UPDATE CLOSED
3. Trades DB OPEN sans match dans open_margin_positions ni closed → on les laisse OPEN
   (sécurité : on ne suppose jamais qu'un trade est mort sans preuve Ouinex).

Limitation Ouinex : closed_margin_positions n'expose pas margin_order_id ni created_at.
Le matching DB↔Ouinex se fait sur (instrument, side, amount±ε, entry_price±ε).
"""
from __future__ import annotations

import sqlite3
from datetime import datetime
from pathlib import Path

from loguru import logger

from journal.database import (
    _resolve_db_path,
    insert_backfilled_trade,
    log_trade_close,
)


def _parse_ouinex_ts(ts: str) -> datetime:
    """`updated_at` Ouinex est au format 'YYYY-MM-DD HH:MM:SS' (UTC)."""
    return datetime.strptime(ts, "%Y-%m-%d %H:%M:%S")


def _is_position_already_backfilled(margin_position_id: str) -> bool:
    """Vrai si on a déjà consommé cette closed_position (en order_id ou en colonne dédiée).

    Filtré sur status='CLOSED' : sinon, comme l'IVT executor remplit mpid dès
    l'ouverture (pour TP Manager + BE), le reconciler croit la position déjà
    traitée et ne ferme jamais le trade quand il vit toujours côté DB.
    """
    db_path = _resolve_db_path()
    with sqlite3.connect(db_path) as conn:
        row = conn.execute(
            "SELECT 1 FROM trades "
            "WHERE (margin_position_id=? OR order_id=?) "
            "  AND status='CLOSED' LIMIT 1",
            (margin_position_id, margin_position_id),
        ).fetchone()
    return row is not None


def _find_open_trade_by_mpid(margin_position_id: str) -> dict | None:
    """Trade DB OPEN dont margin_position_id matche pile — court-circuit fiable.

    L'IVT executor pré-stamp le mpid Ouinex sur le trade dès l'ouverture (pour TP
    Manager + BE). Quand reconcile voit la closed_position, on peut fermer le
    trade direct sans repasser par un match fuzzy entry/amount qui rate dès que
    l'entry réel Ouinex diffère du candidate stratégie de plus d'1.5pt
    (cf. trade #265 TDI vs #266 MANUAL backfill du 2026-06-08, slippage 3.6pt).
    """
    db_path = _resolve_db_path()
    with sqlite3.connect(db_path) as conn:
        conn.row_factory = sqlite3.Row
        row = conn.execute(
            "SELECT * FROM trades "
            "WHERE margin_position_id=? AND status='OPEN' "
            "ORDER BY timestamp DESC LIMIT 1",
            (margin_position_id,),
        ).fetchone()
    return dict(row) if row else None


def _find_db_match(
    symbol: str, side: str, amount: float, entry_price: float,
    amount_tol: float = 0.01, entry_tol: float = 1.5,
) -> dict | None:
    """Trade DB OPEN compatible avec une position Ouinex donnée. Le plus récent gagne."""
    db_path = _resolve_db_path()
    with sqlite3.connect(db_path) as conn:
        conn.row_factory = sqlite3.Row
        rows = conn.execute(
            """SELECT * FROM trades
               WHERE status='OPEN'
                 AND symbol=?
                 AND UPPER(side)=UPPER(?)
                 AND ABS(volume - ?) <= ?
                 AND ABS(entry_price - ?) <= ?
               ORDER BY timestamp DESC
               LIMIT 1""",
            (symbol, side, amount, amount_tol, entry_price, entry_tol),
        ).fetchall()
    return dict(rows[0]) if rows else None


def _result_from_pnl(pnl: float, exit_price: float, sl: float | None, tp: float | None) -> str:
    """Classifie un trade fermé : SL / TP1 / WIN / LOSS.

    Tolérance relative (0.1% du prix) — sinon les forex (prix ~0.7) collent
    toujours au SL avec une tolérance absolue, et les indices (~24000) sont
    trop stricts.
    """
    if exit_price is None:
        return "WIN" if (pnl or 0) > 0 else "LOSS"
    tol = max(0.0001, exit_price * 0.001)
    pnl_v = pnl or 0
    if pnl_v > 0 and tp and abs(exit_price - tp) <= tol:
        return "TP1"
    if pnl_v < 0 and sl and abs(exit_price - sl) <= tol:
        return "SL"
    return "WIN" if pnl_v > 0 else "LOSS"


def _is_tp_manager_partial_close(
    symbol: str,
    side: str,
    amount: float,
    exit_price: float,
    closed_ts: str,
    *,
    amount_tol: float = 0.05,   # 5% (volume Ouinex partial peut différer de quelques milliemes)
    # 5 pts indices : absorbe le delta entre current_price (estimé par TP Manager
    # via pnl Ouinex) et exit_price réel enregistré dans closed_margin_positions
    # (peut différer de 1-3 pts par slippage favorable au-delà du TP). Cf. cas
    # NAS100 #156 TP2 (29887.08 estimé vs 29888.12 réel = 1.04 pt delta).
    price_tol: float = 5.0,
    time_tol_sec: int = 600,     # 10 min de slack (backfill peut être différé)
) -> bool:
    """Renvoie True si ce closed_margin_position correspond à un partial close
    déjà enregistré dans ivt_trade_state.partial_closes.

    Évite de créer un faux trade MANUAL pour TP1/TP2 hits gérés par TP Manager.
    Cf. fix 2026-05-26 (trade #156 NAS100 → backfills fantômes #157/#158).
    """
    import json
    try:
        target_dt = _parse_ouinex_ts(closed_ts)
    except (ValueError, TypeError):
        target_dt = None

    side_lc = (side or "").lower()
    db_path = _resolve_db_path()
    conn = sqlite3.connect(db_path)
    try:
        conn.row_factory = sqlite3.Row
        rows = conn.execute(
            "SELECT partial_closes FROM ivt_trade_state "
            "WHERE instrument=? AND side=? AND partial_closes IS NOT NULL",
            (symbol, side_lc),
        ).fetchall()
    finally:
        conn.close()

    for row in rows:
        try:
            partials = json.loads(row["partial_closes"] or "[]")
        except (TypeError, ValueError):
            continue
        for p in partials:
            try:
                p_amount = float(p.get("amount") or 0)
                p_exit   = float(p.get("exit_price") or 0)
                p_ts     = p.get("ts") or ""
            except (TypeError, ValueError):
                continue
            if p_amount == 0 or p_exit == 0:
                continue
            if abs(p_amount - amount) / max(p_amount, amount) > amount_tol:
                continue
            if abs(p_exit - exit_price) > price_tol:
                continue
            if target_dt is not None and p_ts:
                try:
                    p_dt = datetime.fromisoformat(p_ts.replace("Z", "+00:00"))
                    if abs((p_dt - target_dt).total_seconds()) > time_tol_sec:
                        continue
                except (ValueError, TypeError):
                    pass
            return True
    return False


def _open_trades_grouped_by_symbol_side() -> dict[tuple[str, str], list[dict]]:
    """Trades DB OPEN groupés par (symbol, side). Utilisé pour matcher des agrégats."""
    db_path = _resolve_db_path()
    if not Path(db_path).exists():
        return {}
    groups: dict[tuple[str, str], list[dict]] = {}
    with sqlite3.connect(db_path) as conn:
        conn.row_factory = sqlite3.Row
        for r in conn.execute("SELECT * FROM trades WHERE status='OPEN' ORDER BY timestamp"):
            row = dict(r)
            key = (row["symbol"], (row["side"] or "").upper())
            groups.setdefault(key, []).append(row)
    return groups


async def _try_close_aggregated_group(closed_position: dict) -> int:
    """
    Tente de matcher une closed_position broker avec un groupe de trades DB OPEN
    sur le même (symbol, side), via agrégat (somme volume, entry pondéré).

    Si match, ferme le groupe (PnL réparti au prorata du volume) et retourne le
    nombre de trades fermés. Sinon retourne 0.

    Tolérances :
        - |amount broker - vol total DB|     ≤ max(0.05, total_vol × 15%)
          La qty DB est calculée par le RiskManager avant l'arrondi step_size
          du broker (forex step=1000, indices step=0.01). Pour 2 tranches forex
          de 5357 → broker round à 5000+5000 = 10000, diff 7%. Tolérance relative
          15% absorbe ce rounding sans matcher des positions vraiment différentes.
        - |entry broker - entry pondéré DB|  ≤ max(5.0, entry × 0.1%)
          (ex: 24 pts à 24000, 5 pts à 5000 → robuste face aux entries qui varient
          sur plusieurs tranches étalées dans le temps)
    """
    pid    = closed_position["margin_position_id"]
    symbol = closed_position["instrument_id"]
    side   = (closed_position.get("side") or "").upper()
    amount = float(closed_position.get("amount") or 0)
    entry  = float(closed_position.get("entry_price") or 0)

    if amount == 0 or entry == 0:
        return 0
    if _is_position_already_backfilled(pid):
        return 0

    groups = _open_trades_grouped_by_symbol_side()
    trades = groups.get((symbol, side), [])
    if not trades:
        return 0

    total_vol = sum(t["volume"] or 0 for t in trades)
    if total_vol == 0:
        return 0
    weighted_entry = sum((t["volume"] or 0) * (t["entry_price"] or 0) for t in trades) / total_vol

    vol_tol = max(0.05, total_vol * 0.15)
    if abs(amount - total_vol) > vol_tol:
        return 0
    entry_tol = max(5.0, weighted_entry * 0.001)  # 0.1% du prix → safe sur indices à 5 chiffres
    if abs(entry - weighted_entry) > entry_tol:
        return 0

    exit_price = float(closed_position.get("exit_price") or 0)
    total_pnl  = float(closed_position.get("pnl") or 0)
    try:
        closed_iso = _parse_ouinex_ts(closed_position.get("updated_at") or "").isoformat()
    except (ValueError, TypeError):
        closed_iso = datetime.utcnow().isoformat()
    result = _result_from_pnl(
        total_pnl, exit_price,
        closed_position.get("stop_loss"), closed_position.get("take_profit")
    )

    for t in trades:
        share     = (t["volume"] or 0) / total_vol
        t_pnl_pts = (exit_price - (t["entry_price"] or 0)) if side == "BUY" \
                    else ((t["entry_price"] or 0) - exit_price)
        await log_trade_close(
            trade_id=t["id"],
            exit_price=exit_price,
            profit=total_pnl * share,
            pnl_pts=t_pnl_pts,
            result=result,
            closed_at=closed_iso,
        )

    # Idempotence : marque la closed_position comme consommée sur les tranches.
    with sqlite3.connect(_resolve_db_path()) as conn:
        conn.executemany(
            "UPDATE trades SET margin_position_id=? WHERE id=?",
            [(pid, t["id"]) for t in trades],
        )
        conn.commit()

    logger.success(
        f"[Reconcile] Groupe {symbol} {side} fermé : {len(trades)} trades, "
        f"vol={total_vol:.4f}, exit={exit_price}, PnL={total_pnl:+.2f} USDT ({result})"
    )
    return len(trades)


async def reconcile_aggregated_positions(broker, lookback: int = 100) -> dict:
    """
    Ferme les groupes de trades DB OPEN dont l'agrégat matche une closed_position
    Ouinex. Délègue le match+close à `_try_close_aggregated_group`.

    Cas typique : MS4H envoie 2 tranches T1+T2 → Ouinex les agrège en 1 position
    (et plusieurs entrées s'agrègent encore). À la fermeture, Ouinex retourne 1 seule
    closed_margin_position avec amount = somme des tranches.
    """
    counters = {"closed_groups": 0, "closed_trades": 0}

    groups = _open_trades_grouped_by_symbol_side()
    if not groups:
        return counters

    open_positions = await broker.get_open_positions()
    open_keys      = {(p["instrument_id"], (p.get("side") or "").upper()) for p in open_positions}

    for key, trades in groups.items():
        symbol, side = key
        if key in open_keys:
            continue  # Une position est encore ouverte côté broker pour cette paire — on attend.

        # `lookback` aligné sur reconcile_ms4h : éviter qu'aggregated rate une closed
        # position située au-delà de la 20e si beaucoup de manuels ont été intercalés.
        closed = await broker.get_closed_positions(instrument_id=symbol, limit=lookback)
        for cp in closed:
            if (cp.get("side") or "").upper() != side:
                continue
            n = await _try_close_aggregated_group(cp)
            if n > 0:
                counters["closed_groups"] += 1
                counters["closed_trades"] += n
                break  # un seul match par groupe à la fois

    return counters


async def reconcile_full(broker, *, mode: str, lookback: int = 100) -> dict:
    """Pipeline complet : (1) ferme groupes agrégés (2) backfill closed orphelines."""
    agg     = await reconcile_aggregated_positions(broker, lookback=lookback)
    backfil = await reconcile_ms4h(broker, mode=mode, lookback=lookback)
    return {**agg, **backfil}


async def reconcile_ms4h(broker, *, mode: str, lookback: int = 100) -> dict:
    """
    Réconcilie les trades MS4H locaux avec Ouinex. Retourne un compteur des actions.

    `lookback` : nombre de positions clôturées Ouinex à examiner (récentes en premier).
    `mode`     : XN_MODE courant ('simu'/'demo'/'live') pour les inserts backfill.
    """
    counters = {"backfilled": 0, "closed_matched": 0, "skipped_already": 0, "no_match": 0}

    closed_positions = await broker.get_closed_positions(limit=lookback)
    if not closed_positions:
        logger.debug("[Reconcile] Aucune position clôturée renvoyée par Ouinex")
        return counters

    for pos in closed_positions:
        pid = pos["margin_position_id"]
        if _is_position_already_backfilled(pid):
            counters["skipped_already"] += 1
            continue

        symbol     = pos["instrument_id"]
        side       = (pos.get("side") or "").upper()
        amount     = float(pos.get("amount") or 0)
        entry      = float(pos.get("entry_price") or 0)
        exit_price = float(pos.get("exit_price") or 0)
        pnl        = float(pos.get("pnl") or 0)
        sl         = pos.get("stop_loss")
        tp         = pos.get("take_profit")
        updated_at = pos.get("updated_at") or ""

        if amount == 0 or entry == 0:
            continue

        # pnl_pts = mouvement de prix (indépendant du levier et des fees)
        # → différent de pnl USDT qui inclut levier × amount + frais
        pnl_pts = (exit_price - entry) if side == "BUY" else (entry - exit_price)
        result  = _result_from_pnl(pnl, exit_price, sl, tp)
        # ts ISO pour cohérence avec les inserts existants (qui utilisent isoformat)
        try:
            closed_iso = _parse_ouinex_ts(updated_at).isoformat()
        except (ValueError, TypeError):
            closed_iso = datetime.utcnow().isoformat()

        # Court-circuit mpid : si l'executor a déjà stampé le margin_position_id
        # sur le trade OPEN, on le ferme direct sans match fuzzy entry/amount
        # (qui rate dès que l'entry réel Ouinex diffère du candidat >1.5pt).
        direct = _find_open_trade_by_mpid(pid)
        if direct:
            await log_trade_close(
                trade_id=direct["id"],
                exit_price=exit_price,
                profit=pnl,
                pnl_pts=pnl_pts,
                result=result,
                closed_at=closed_iso,
            )
            counters["closed_matched"] += 1
            logger.info(
                f"[Reconcile] Trade #{direct['id']} → CLOSED via mpid "
                f"({result}, PnL {pnl:+.2f} USDT, exit {exit_price})"
            )
            continue

        match = _find_db_match(symbol, side, amount, entry)
        if match:
            await log_trade_close(
                trade_id=match["id"],
                exit_price=exit_price,
                profit=pnl,
                pnl_pts=pnl_pts,
                result=result,
                closed_at=closed_iso,
            )
            counters["closed_matched"] += 1
            logger.info(
                f"[Reconcile] Trade #{match['id']} → CLOSED ({result}, "
                f"PnL {pnl:+.2f} USDT, exit {exit_price})"
            )
            continue

        # Pas de match DB individuel → tenter un match agrégé avant de backfill.
        # Filet de sécurité : si aggregated a raté (limit, timing, condition open_keys),
        # on rattrape ici pour ne PAS créer un doublon MANUAL face à des tranches DB OPEN.
        n_aggregated = await _try_close_aggregated_group(pos)
        if n_aggregated > 0:
            counters["closed_matched"] += n_aggregated
            continue

        # 2026-05-26 : skip si ce closed_position correspond à un partial close
        # TP Manager déjà enregistré dans ivt_trade_state.partial_closes.
        # Sinon on créait un doublon MANUAL pour chaque TP1/TP2 hit (cf. trade #156
        # NAS100 → backfills #157/#158 fantômes).
        if _is_tp_manager_partial_close(symbol, side, amount, exit_price, updated_at):
            counters.setdefault("skipped_tp_partial", 0)
            counters["skipped_tp_partial"] += 1
            logger.info(
                f"[Reconcile] Skip backfill partial TP Manager : {symbol} {side} "
                f"amount={amount} @ {exit_price}"
            )
            continue

        # Pas de match DB → backfill comme trade autonome
        await insert_backfilled_trade(
            timestamp=closed_iso,        # à défaut d'open_at, on utilise close_at
            strategy="MANUAL",
            symbol=symbol,
            side=side,
            volume=amount,
            entry_price=entry,
            exit_price=exit_price,
            stop_loss=sl,
            take_profit=tp,
            profit=pnl,
            pnl_pts=pnl_pts,
            result=result,
            mode=mode,
            closed_at=closed_iso,
            margin_position_id=pid,       # idempotence : prochain run skip via _is_position_already_backfilled
            reasoning="Backfill auto depuis Ouinex closed_margin_positions",
        )
        counters["backfilled"] += 1
        logger.info(
            f"[Reconcile] Backfill {symbol} {side} {amount} @ {entry} → {exit_price} "
            f"PnL {pnl:+.2f} ({result})"
        )

    return counters
