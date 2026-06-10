"""Journal de trades SQLite — historique complet de toutes les décisions et exécutions."""
import asyncio
import json
import os
import sqlite3
from datetime import datetime, date, timedelta
from pathlib import Path
import aiosqlite
from loguru import logger

DB_PATH = Path(__file__).parent.parent / "journal" / "xntrader.db"

CREATE_TABLES = """
CREATE TABLE IF NOT EXISTS trades (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    timestamp TEXT NOT NULL,
    strategy TEXT NOT NULL DEFAULT 'MS4H',
    symbol TEXT NOT NULL,
    broker TEXT NOT NULL,
    side TEXT NOT NULL,
    volume REAL,
    entry_price REAL,
    stop_loss REAL,
    take_profit_1 REAL,
    take_profit_2 REAL,
    take_profit_3 REAL,
    exit_price REAL,
    profit REAL,
    pnl_pts REAL,
    risk_reward REAL,
    confidence INTEGER,
    status TEXT DEFAULT 'OPEN',
    result TEXT,
    scenario TEXT,
    order_id TEXT,
    reasoning TEXT,
    closed_at TEXT
);

CREATE TABLE IF NOT EXISTS agent_decisions (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    timestamp TEXT NOT NULL,
    strategy TEXT NOT NULL DEFAULT 'MS4H',
    symbol TEXT NOT NULL,
    action TEXT NOT NULL,
    confidence INTEGER,
    reasoning TEXT,
    wait_reason TEXT,
    executed INTEGER DEFAULT 0,
    skip_reason TEXT
);

CREATE TABLE IF NOT EXISTS daily_stats (
    date TEXT NOT NULL,
    strategy TEXT NOT NULL DEFAULT 'MS4H',
    total_trades INTEGER DEFAULT 0,
    wins INTEGER DEFAULT 0,
    losses INTEGER DEFAULT 0,
    total_pnl REAL DEFAULT 0,
    best_trade REAL DEFAULT 0,
    worst_trade REAL DEFAULT 0,
    PRIMARY KEY (date, strategy)
);

CREATE TABLE IF NOT EXISTS pending_stop_orders (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    coach TEXT,
    instrument TEXT NOT NULL,
    side TEXT NOT NULL,
    trigger_price REAL NOT NULL,
    trigger_direction TEXT NOT NULL DEFAULT 'UP',
    sl REAL,
    tp REAL,
    confirm_h4 INTEGER DEFAULT 0,
    confirm_mode TEXT,        -- NULL = legacy (utilise confirm_h4) | "h4_wick" | "5m_close" | "none"
    tp1 REAL,                 -- TP1/TP2/TP3 pour gestion séquentielle via TP Manager
    tp2 REAL,
    tp3 REAL,
    be_trigger REAL,          -- Niveau prix qui déclenche SL→BE (méthode coach IVT : "BE à X")
    valid_until TEXT NOT NULL,
    state TEXT DEFAULT 'PENDING',
    leverage INTEGER DEFAULT 1,
    volume REAL,
    margin_order_id TEXT,
    margin_position_id TEXT,
    trade_id INTEGER,
    brief_id INTEGER,
    alert_id TEXT,           -- IVT alert _id (idempotence côté /alerts/v2)
    horizon TEXT DEFAULT 'intraday',  -- 'intraday' | 'swing' (pilote risk_pct au déclenchement)
    created_at TEXT NOT NULL,
    triggered_at TEXT,
    be_triggered_at TEXT,    -- timestamp UTC quand le BE a été déclenché (SL→entry)
    notes TEXT
);
"""


async def _migrate_oc_columns(db):
    """Ajoute les colonnes confirm_mode/alert_id si la table existait déjà."""
    cursor = await db.execute("PRAGMA table_info(pending_stop_orders)")
    cols = [row[1] for row in await cursor.fetchall()]
    migrations = [
        ("confirm_mode", "ALTER TABLE pending_stop_orders ADD COLUMN confirm_mode TEXT"),
        ("alert_id",     "ALTER TABLE pending_stop_orders ADD COLUMN alert_id TEXT"),
        ("horizon",      "ALTER TABLE pending_stop_orders ADD COLUMN horizon TEXT DEFAULT 'intraday'"),
        ("tp1",          "ALTER TABLE pending_stop_orders ADD COLUMN tp1 REAL"),
        ("tp2",          "ALTER TABLE pending_stop_orders ADD COLUMN tp2 REAL"),
        ("tp3",          "ALTER TABLE pending_stop_orders ADD COLUMN tp3 REAL"),
        ("be_trigger",   "ALTER TABLE pending_stop_orders ADD COLUMN be_trigger REAL"),
        ("be_triggered_at", "ALTER TABLE pending_stop_orders ADD COLUMN be_triggered_at TEXT"),
    ]
    for col, sql in migrations:
        if col not in cols:
            await db.execute(sql)
            logger.info(f"Migration: colonne '{col}' ajoutée à pending_stop_orders")


async def _migrate_add_strategy_column(db, table: str):
    """Ajoute la colonne 'strategy' si elle n'existe pas encore (migration idempotente)."""
    cursor = await db.execute(f"PRAGMA table_info({table})")
    cols = [row[1] for row in await cursor.fetchall()]
    if "strategy" not in cols:
        await db.execute(
            f"ALTER TABLE {table} ADD COLUMN strategy TEXT NOT NULL DEFAULT 'MS4H'"
        )
        logger.info(f"Migration: colonne 'strategy' ajoutée à {table}")


async def _migrate_ivt_columns(db):
    """Ajoute les colonnes IVT si elles n'existent pas encore (migration idempotente)."""
    cursor = await db.execute("PRAGMA table_info(trades)")
    cols = [row[1] for row in await cursor.fetchall()]
    migrations = [
        ("scenario",      "ALTER TABLE trades ADD COLUMN scenario TEXT"),
        ("take_profit_3", "ALTER TABLE trades ADD COLUMN take_profit_3 REAL"),
        ("result",        "ALTER TABLE trades ADD COLUMN result TEXT"),
        ("pnl_pts",       "ALTER TABLE trades ADD COLUMN pnl_pts REAL"),
        ("is_demo",       "ALTER TABLE trades ADD COLUMN is_demo INTEGER DEFAULT 1"),
        # mode = "simu" (aucun ordre) | "demo" (compte demo Ouinex) | "live" (compte réel)
        # Remplace progressivement is_demo (gardé pour compat).
        ("mode",          "ALTER TABLE trades ADD COLUMN mode TEXT"),
        # margin_position_id Ouinex — utilisé par la réconciliation pour tracer
        # qu'une closed_position broker a déjà été consommée (idempotence).
        # Différent de order_id (qui contient margin_order_id à l'ouverture).
        ("margin_position_id", "ALTER TABLE trades ADD COLUMN margin_position_id TEXT"),
    ]
    new_mode_col = "mode" not in cols
    for col_name, sql in migrations:
        if col_name not in cols:
            await db.execute(sql)
            logger.info(f"Migration: colonne '{col_name}' ajoutée à trades")
    # Backfill mode depuis is_demo : 1 → 'simu', 0 → 'demo' (info historique perdue,
    # on ne peut pas distinguer demo vs live dans l'ancien schéma).
    if new_mode_col:
        await db.execute(
            "UPDATE trades SET mode = CASE WHEN is_demo = 1 THEN 'simu' ELSE 'demo' END "
            "WHERE mode IS NULL"
        )
        logger.info("Migration: backfill 'mode' depuis is_demo (simu/demo)")


async def _migrate_arena_columns(db):
    """Ajoute les colonnes Arena/numériques sur agent_decisions (migration idempotente)."""
    cursor = await db.execute("PRAGMA table_info(agent_decisions)")
    cols = [row[1] for row in await cursor.fetchall()]
    migrations = [
        ("entry_price",         "ALTER TABLE agent_decisions ADD COLUMN entry_price REAL"),
        ("stop_loss",           "ALTER TABLE agent_decisions ADD COLUMN stop_loss REAL"),
        ("take_profit_1",       "ALTER TABLE agent_decisions ADD COLUMN take_profit_1 REAL"),
        ("take_profit_2",       "ALTER TABLE agent_decisions ADD COLUMN take_profit_2 REAL"),
        ("take_profit_3",       "ALTER TABLE agent_decisions ADD COLUMN take_profit_3 REAL"),
        ("volume",              "ALTER TABLE agent_decisions ADD COLUMN volume REAL"),
        ("scenario",            "ALTER TABLE agent_decisions ADD COLUMN scenario TEXT"),
        ("is_arena",            "ALTER TABLE agent_decisions ADD COLUMN is_arena INTEGER DEFAULT 0"),
        # Position Ouinex Arena matchée par arena_tracker — NULL tant que le user n'a pas
        # exécuté manuellement le signal sur l'interface Arena.
        ("linked_position_id",  "ALTER TABLE agent_decisions ADD COLUMN linked_position_id TEXT"),
        ("arena_taken_at",      "ALTER TABLE agent_decisions ADD COLUMN arena_taken_at TEXT"),
        ("arena_closed_at",     "ALTER TABLE agent_decisions ADD COLUMN arena_closed_at TEXT"),
        ("arena_pnl",           "ALTER TABLE agent_decisions ADD COLUMN arena_pnl REAL"),
    ]
    for col_name, sql in migrations:
        if col_name not in cols:
            await db.execute(sql)
            logger.info(f"Migration: colonne '{col_name}' ajoutée à agent_decisions")


async def _migrate_position_reviews(db):
    """Crée la table position_reviews (idempotent) — log des reviews IA des trades MS4H."""
    await db.execute("""
        CREATE TABLE IF NOT EXISTS position_reviews (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            timestamp TEXT NOT NULL,
            margin_position_id TEXT,
            symbol TEXT,
            side TEXT,
            entry REAL, current_price REAL, pnl_pts REAL,
            old_sl REAL, new_sl REAL,
            old_tp REAL, new_tp REAL,
            tp1_reached INTEGER DEFAULT 0,
            action TEXT,
            applied INTEGER DEFAULT 0,
            reject_reason TEXT,
            reasoning TEXT,
            model TEXT
        )
    """)
    await db.execute("CREATE INDEX IF NOT EXISTS idx_pr_ts ON position_reviews(timestamp)")
    await db.execute("CREATE INDEX IF NOT EXISTS idx_pr_pos ON position_reviews(margin_position_id)")


async def _migrate_ivt_trade_state(db):
    """Crée la table ivt_trade_state — état des trades IVT multi-TP gérés par TP Manager.

    Pour chaque trade IVT, on persiste : qty totale d'origine, qty restante, niveaux
    TP1/TP2/TP3, index du prochain TP à viser, SL courant, position_id Ouinex, état.
    Le TP Manager poll les positions Ouinex toutes les 5s et fait progresser cet état.
    """
    await db.execute("""
        CREATE TABLE IF NOT EXISTS ivt_trade_state (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            trade_id INTEGER,                    -- FK vers trades.id (peut être null si pas encore écrit)
            margin_position_id TEXT NOT NULL,    -- id position Ouinex
            instrument TEXT NOT NULL,
            side TEXT NOT NULL,                  -- 'buy' / 'sell'
            strategy TEXT NOT NULL,              -- IVT_MAGIQUE / IVT_ZONE / IVT_INTRADAY
            original_entry REAL NOT NULL,        -- entry à l'ouverture (BE = entry après TP1)
            original_sl REAL NOT NULL,           -- SL initial
            current_sl REAL NOT NULL,            -- SL courant (peut être bumpé à BE)
            tp_levels TEXT NOT NULL,             -- JSON array [tp1, tp2, tp3]
            tp_index INTEGER DEFAULT 0,          -- 0=avant TP1, 1=après TP1, 2=après TP2
            qty_original REAL NOT NULL,          -- qty au départ
            qty_remaining REAL NOT NULL,         -- qty encore ouverte
            state TEXT DEFAULT 'OPEN',           -- OPEN, PARTIAL_TP1, PARTIAL_TP2, CLOSED
            opened_at TEXT NOT NULL,             -- ISO timestamp
            updated_at TEXT,
            closed_at TEXT,
            close_reason TEXT                    -- TP1/TP2/TP3/SL/MANUAL
        )
    """)
    await db.execute("CREATE INDEX IF NOT EXISTS idx_its_state ON ivt_trade_state(state)")
    await db.execute("CREATE INDEX IF NOT EXISTS idx_its_pos ON ivt_trade_state(margin_position_id)")
    await db.execute("CREATE INDEX IF NOT EXISTS idx_its_instr ON ivt_trade_state(instrument, state)")

    # Migration 2026-05-26 : tracker les partial closes (TP1, TP2) en local car
    # Ouinex closed_margin_positions en mode netting ne remonte que la close
    # finale → P&L des partials était perdu. Cf. mémoire ivt_tp_manager_partials.
    cursor = await db.execute("PRAGMA table_info(ivt_trade_state)")
    cols = [row[1] for row in await cursor.fetchall()]
    if "partial_closes" not in cols:
        await db.execute(
            "ALTER TABLE ivt_trade_state ADD COLUMN partial_closes TEXT DEFAULT '[]'"
        )
        logger.info("Migration: colonne 'partial_closes' ajoutée à ivt_trade_state")

    # Migration 2026-05-27 : TP1 dynamique = MM7 pour IVT_MAGIQUE. Si =1, le
    # cycle 5M de Magique recalcule tp_levels[0] sur la MM7 vivante à chaque
    # close. Cf. mémoire magique_dynamic_tp1_mm7.
    if "dynamic_tp1_mm7" not in cols:
        await db.execute(
            "ALTER TABLE ivt_trade_state ADD COLUMN dynamic_tp1_mm7 INTEGER DEFAULT 0"
        )
        logger.info("Migration: colonne 'dynamic_tp1_mm7' ajoutée à ivt_trade_state")

    # Migration 2026-05-29 : cascade TP dynamique MAGIQUE.
    # Si =1, le cycle 5M recalcule tp_levels[tp_index] selon l'état :
    #   tp_index=0 (OPEN)          → TP1 = MM20 vivante
    #   tp_index=1 (PARTIAL_TP1)   → TP2 = MM50 vivante
    #   tp_index=2 (PARTIAL_TP2)   → TP3 = BB régulière opposite vivante
    # Remplace dynamic_tp1_mm7 pour MAGIQUE (mutuellement exclusif côté code).
    if "dynamic_magique_cascade" not in cols:
        await db.execute(
            "ALTER TABLE ivt_trade_state ADD COLUMN dynamic_magique_cascade INTEGER DEFAULT 0"
        )
        logger.info(
            "Migration: colonne 'dynamic_magique_cascade' ajoutée à ivt_trade_state"
        )


async def init_db():
    async with aiosqlite.connect(DB_PATH) as db:
        await db.executescript(CREATE_TABLES)
        # Migrations pour bases préexistantes sans colonne strategy
        await _migrate_add_strategy_column(db, "trades")
        await _migrate_add_strategy_column(db, "agent_decisions")
        # Migrations colonnes IVT
        await _migrate_ivt_columns(db)
        # Migrations colonnes Arena (entry/SL/TP/vol + flags) sur agent_decisions
        await _migrate_arena_columns(db)
        await _migrate_oc_columns(db)
        # Table position_reviews (logs IA review MS4H)
        await _migrate_position_reviews(db)
        # Table ivt_trade_state (TP Manager séquentiel — 2026-05-11)
        await _migrate_ivt_trade_state(db)
        await db.commit()
    logger.info(f"Base de données initialisée: {DB_PATH}")


async def log_decision(
    decision: dict,
    executed: bool = False,
    skip_reason: str = "",
    strategy: str = "MS4H",
    is_arena: bool = False,
) -> int:
    """Insère une décision agent. Retourne l'id de la ligne insérée.

    Les colonnes numériques (entry/SL/TP/volume) sont remplies depuis le decision dict
    si présentes — utile pour les signaux Arena qui doivent afficher prix/lot/SL/TP.
    """
    async with aiosqlite.connect(DB_PATH) as db:
        cursor = await db.execute(
            """INSERT INTO agent_decisions
               (timestamp, strategy, symbol, action, confidence, reasoning, wait_reason,
                executed, skip_reason,
                entry_price, stop_loss, take_profit_1, take_profit_2, take_profit_3,
                volume, scenario, is_arena)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (
                datetime.utcnow().isoformat(),
                strategy,
                decision.get("symbol", ""),
                decision.get("action", ""),
                decision.get("confidence", 0),
                decision.get("reasoning", ""),
                decision.get("wait_reason", ""),
                1 if executed else 0,
                skip_reason,
                decision.get("entry_price"),
                decision.get("stop_loss"),
                decision.get("take_profit_1"),
                decision.get("take_profit_2"),
                decision.get("take_profit_3"),
                decision.get("volume"),
                decision.get("scenario"),
                1 if is_arena else 0,
            )
        )
        await db.commit()
        return cursor.lastrowid


async def log_trade_open(order, decision: dict, strategy: str = "MS4H",
                          mode: str | None = None) -> int:
    """Enregistre l'ouverture d'un trade. Si l'ordre a un TP propre (split en tranches),
    on stocke ce TP en `take_profit_1` et on laisse `take_profit_2` NULL — sinon les
    2 lignes d'un même trade splitté seraient identiques côté DB.

    `mode` : override "simu"|"demo"|"live". Si None → utilise XN_MODE global.
             Permet aux stratégies en force_simu (XN_STRATEGY_FORCE_SIMU) de
             stocker leur trade en mode=simu sans envoi d'ordre Ouinex.
    """
    from config.settings import XN_MODE
    effective_mode = mode or XN_MODE
    is_demo = 1 if effective_mode == "simu" else 0

    # Détection du cas split : order.take_profit est posé et != decision.take_profit_1
    # → on est sur une tranche T2 avec son propre TP. Sinon on stocke les TPs decision-level.
    decision_tp1 = decision.get("take_profit_1")
    decision_tp2 = decision.get("take_profit_2")
    order_tp     = getattr(order, "take_profit", None) or 0
    is_split     = bool(order_tp and decision_tp1 is not None and decision_tp2 is not None)

    if is_split:
        tp1_to_store = order_tp
        tp2_to_store = None
    else:
        tp1_to_store = decision_tp1
        tp2_to_store = decision_tp2

    async with aiosqlite.connect(DB_PATH) as db:
        cursor = await db.execute(
            """INSERT INTO trades
               (timestamp, strategy, symbol, broker, side, volume, entry_price, stop_loss,
                take_profit_1, take_profit_2, risk_reward, confidence, status, order_id, reasoning,
                scenario, mode, is_demo)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'OPEN', ?, ?, ?, ?, ?)""",
            (
                datetime.utcnow().isoformat(),
                strategy,
                order.symbol,
                order.broker,
                order.side.value,
                order.volume,
                order.entry_price,
                order.stop_loss,
                tp1_to_store,
                tp2_to_store,
                decision.get("risk_reward"),
                decision.get("confidence"),
                order.order_id,
                decision.get("reasoning", ""),
                decision.get("scenario"),
                effective_mode,
                is_demo,
            )
        )
        await db.commit()
        return cursor.lastrowid


async def log_trade_close(
    trade_id: int,
    exit_price: float,
    profit: float,
    pnl_pts: float | None = None,
    result: str | None = None,
    closed_at: str | None = None,
):
    """Marque un trade CLOSED. `pnl_pts` et `result` sont optionnels (défaut: déduits)."""
    closed_iso = closed_at or datetime.utcnow().isoformat()
    async with aiosqlite.connect(DB_PATH) as db:
        # Récupère entry_price/side/sl/tp pour déduire pnl_pts et result si absents
        cursor = await db.execute(
            "SELECT strategy, side, entry_price, stop_loss, take_profit_1 FROM trades WHERE id=?",
            (trade_id,),
        )
        row = await cursor.fetchone()
        strategy = row[0] if row else "MS4H"
        side     = (row[1] if row else "BUY").upper()
        entry    = row[2] if row else None
        sl       = row[3] if row else None
        tp1      = row[4] if row else None

        if pnl_pts is None and entry is not None and exit_price is not None:
            pnl_pts = (exit_price - entry) if side == "BUY" else (entry - exit_price)

        if result is None and exit_price is not None:
            # Heuristique : exit ≈ SL → SL ; exit ≈ TP1 → TP1 ; sinon WIN/LOSS basé sur pnl
            tol = max(abs(entry) * 0.0005, 1.0) if entry else 1.0
            if sl and abs(exit_price - sl) <= tol:
                result = "SL"
            elif tp1 and abs(exit_price - tp1) <= tol:
                result = "TP1"
            else:
                result = "WIN" if (profit or 0) > 0 else "LOSS"

        await db.execute(
            """UPDATE trades
               SET status='CLOSED', exit_price=?, profit=?, pnl_pts=?, result=?, closed_at=?
               WHERE id=?""",
            (exit_price, profit, pnl_pts, result, closed_iso, trade_id),
        )
        await db.commit()

        today = closed_iso[:10]
        await db.execute(
            """INSERT INTO daily_stats (date, strategy, total_trades, wins, losses, total_pnl, best_trade, worst_trade)
               VALUES (?, ?, 1, ?, ?, ?, ?, ?)
               ON CONFLICT(date, strategy) DO UPDATE SET
                 total_trades = total_trades + 1,
                 wins = wins + ?,
                 losses = losses + ?,
                 total_pnl = total_pnl + ?,
                 best_trade = MAX(best_trade, ?),
                 worst_trade = MIN(worst_trade, ?)""",
            (today, strategy,
             1 if profit > 0 else 0,
             1 if profit < 0 else 0,
             profit, profit, profit,
             1 if profit > 0 else 0,
             1 if profit < 0 else 0,
             profit, profit, profit)
        )
        await db.commit()


async def insert_backfilled_trade(
    *,
    timestamp: str,
    strategy: str,
    symbol: str,
    side: str,
    volume: float,
    entry_price: float,
    exit_price: float,
    stop_loss: float | None,
    take_profit: float | None,
    profit: float,
    pnl_pts: float,
    result: str,
    mode: str,
    closed_at: str,
    order_id: str | None = None,
    margin_position_id: str | None = None,
    reasoning: str = "",
) -> int:
    """Insère un trade déjà clôturé (backfill depuis Ouinex closed_margin_positions)."""
    is_demo = 1 if mode == "simu" else 0
    async with aiosqlite.connect(DB_PATH) as db:
        cursor = await db.execute(
            """INSERT INTO trades
               (timestamp, strategy, symbol, broker, side, volume, entry_price, stop_loss,
                take_profit_1, exit_price, profit, pnl_pts, result, status, order_id,
                margin_position_id, reasoning, mode, is_demo, closed_at)
               VALUES (?, ?, ?, 'ouinex', ?, ?, ?, ?, ?, ?, ?, ?, ?, 'CLOSED', ?, ?, ?, ?, ?, ?)""",
            (
                timestamp, strategy, symbol, side.upper(), volume, entry_price, stop_loss,
                take_profit, exit_price, profit, pnl_pts, result,
                order_id, margin_position_id, reasoning, mode, is_demo, closed_at,
            ),
        )
        await db.commit()
        return cursor.lastrowid


def find_open_trade_match(
    symbol: str,
    side: str,
    amount: float,
    entry_price: float,
    *,
    amount_tol: float = 0.01,
    entry_tol: float = 1.5,
) -> dict | None:
    """Trouve un trade DB OPEN compatible avec une position Ouinex (closed ou open).

    Match heuristique sur (symbol, side, |volume - amount| < ε, |entry - entry_price| < ε).
    Retourne le trade le plus récent qui matche, ou None.
    """
    db_path = _resolve_db_path()
    if not Path(db_path).exists():
        return None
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


def get_open_trades_sync(strategy: str | None = None) -> list[dict]:
    """Variante synchrone de get_open_trades, utilisable hors event-loop."""
    db_path = _resolve_db_path()
    if not Path(db_path).exists():
        return []
    with sqlite3.connect(db_path) as conn:
        conn.row_factory = sqlite3.Row
        if strategy:
            rows = conn.execute(
                "SELECT * FROM trades WHERE status='OPEN' AND strategy=? ORDER BY timestamp DESC",
                (strategy,),
            ).fetchall()
        else:
            rows = conn.execute(
                "SELECT * FROM trades WHERE status='OPEN' ORDER BY timestamp DESC"
            ).fetchall()
    return [dict(r) for r in rows]


async def get_open_trades(strategy: str = None) -> list[dict]:
    async with aiosqlite.connect(DB_PATH) as db:
        db.row_factory = aiosqlite.Row
        if strategy:
            cursor = await db.execute(
                "SELECT * FROM trades WHERE status='OPEN' AND strategy=? ORDER BY timestamp DESC",
                (strategy,)
            )
        else:
            cursor = await db.execute("SELECT * FROM trades WHERE status='OPEN' ORDER BY timestamp DESC")
        rows = await cursor.fetchall()
        return [dict(r) for r in rows]


async def get_recent_decisions(limit: int = 20, strategy: str = None) -> list[dict]:
    async with aiosqlite.connect(DB_PATH) as db:
        db.row_factory = aiosqlite.Row
        if strategy:
            cursor = await db.execute(
                "SELECT * FROM agent_decisions WHERE strategy=? ORDER BY timestamp DESC LIMIT ?",
                (strategy, limit)
            )
        else:
            cursor = await db.execute(
                "SELECT * FROM agent_decisions ORDER BY timestamp DESC LIMIT ?", (limit,)
            )
        rows = await cursor.fetchall()
        return [dict(r) for r in rows]


async def get_daily_stats(days: int = 30, strategy: str = None) -> list[dict]:
    async with aiosqlite.connect(DB_PATH) as db:
        db.row_factory = aiosqlite.Row
        if strategy:
            cursor = await db.execute(
                "SELECT * FROM daily_stats WHERE strategy=? ORDER BY date DESC LIMIT ?",
                (strategy, days)
            )
        else:
            cursor = await db.execute(
                "SELECT * FROM daily_stats ORDER BY date DESC, strategy LIMIT ?", (days,)
            )
        rows = await cursor.fetchall()
        return [dict(r) for r in rows]


# ── IVT — fonctions synchrones (utilisées par Flask) ──────────────────────────

def _resolve_db_path() -> str:
    """Résout le chemin absolu de la DB quelle que soit la racine d'exécution."""
    here = Path(__file__).parent
    return str(here / "xntrader.db")


async def log_ivt_trade_open(trade) -> int:
    """Enregistre l'ouverture d'un trade IVT. Retourne l'id inséré.

    Écrit `strategy` = nom réel de la stratégie (IVT_INTRADAY/IVT_ZONE/...)
    et `scenario` = trade.scenario (A/B/C/D/ZONE/M/...). Fallback de dérivation
    historique conservé pour les anciens noms 'COMBO_X'/'ZONE' pour compat.
    """
    strategy_name = trade.strategy or "IVT"
    scenario = getattr(trade, "scenario", None)
    if not scenario:
        raw = strategy_name.upper()
        if raw.startswith("COMBO_"):
            scenario = raw.replace("COMBO_", "")
        elif raw == "ZONE":
            scenario = "ZONE"
        elif raw == "IVT_ZONE":
            scenario = "ZONE"
        elif raw == "IVT_MAGIQUE":
            scenario = "M"

    db_path = _resolve_db_path()
    from config.settings import XN_MODE
    is_demo = 1 if XN_MODE == "simu" else 0

    async with aiosqlite.connect(db_path) as db:
        cursor = await db.execute(
            """INSERT INTO trades
               (timestamp, strategy, symbol, broker, side, volume,
                entry_price, stop_loss, take_profit_1, take_profit_2, take_profit_3,
                status, scenario, mode, is_demo)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'OPEN', ?, ?, ?)""",
            (
                datetime.utcnow().isoformat(),
                strategy_name,
                trade.instrument,
                "ouinex",
                trade.action,
                trade.quantity,
                trade.entry_price,
                trade.stop_loss,
                trade.tp1,
                trade.tp2,
                trade.tp3,
                scenario,
                XN_MODE,
                is_demo,
            )
        )
        await db.commit()
        row_id = cursor.lastrowid
    logger.info(f"[IVT] Trade journalisé id={row_id} strategy={strategy_name} scénario={scenario}")
    return row_id


async def log_ivt_trade_close(trade_id: int, result: str, exit_price: float, pnl_pts: float) -> None:
    """Met à jour un trade IVT à la fermeture."""
    db_path = _resolve_db_path()
    async with aiosqlite.connect(db_path) as db:
        await db.execute(
            """UPDATE trades
               SET status='CLOSED', result=?, exit_price=?, pnl_pts=?, closed_at=?
               WHERE id=?""",
            (result, exit_price, pnl_pts, datetime.utcnow().isoformat(), trade_id)
        )
        await db.commit()
    logger.info(f"[IVT] Trade {trade_id} fermé result={result} pnl_pts={pnl_pts:+.1f}")


async def update_trade_sl(trade_id: int, new_sl: float) -> None:
    """Met à jour le SL d'un trade ouvert (ex: TP1 hit → SL à BE)."""
    db_path = _resolve_db_path()
    async with aiosqlite.connect(db_path) as db:
        await db.execute(
            "UPDATE trades SET stop_loss=? WHERE id=? AND status='OPEN'",
            (new_sl, trade_id),
        )
        await db.commit()
    logger.info(f"[IVT] Trade {trade_id} SL → {new_sl}")


async def set_trade_margin_position_id(trade_id: int, mpid: str) -> None:
    """Associe un margin_position_id à un trade (rapprochement Ouinex)."""
    db_path = _resolve_db_path()
    async with aiosqlite.connect(db_path) as db:
        await db.execute(
            "UPDATE trades SET margin_position_id=? WHERE id=?",
            (mpid, trade_id),
        )
        await db.commit()


def get_trades(period: str = "week", scenario: str | None = None, status: str | None = None) -> list[dict]:
    """
    Requête synchrone sur la table trades avec filtres période / scénario / statut.

    period: 'day' | 'week' | 'month' | 'year' | 'all' | 'custom:YYYY-MM-DD:YYYY-MM-DD'
    """
    db_path = _resolve_db_path()
    if not Path(db_path).exists():
        return []

    # Calcul de la fenêtre temporelle
    today = date.today()
    if period == "day":
        date_from = today.isoformat()
        date_to   = None
    elif period == "week":
        date_from = (today - timedelta(days=7)).isoformat()
        date_to   = None
    elif period == "month":
        date_from = (today - timedelta(days=30)).isoformat()
        date_to   = None
    elif period == "year":
        date_from = (today - timedelta(days=365)).isoformat()
        date_to   = None
    elif period == "all":
        date_from = None
        date_to   = None
    elif period.startswith("custom:"):
        parts = period.split(":")
        date_from = parts[1] if len(parts) > 1 else None
        date_to   = parts[2] if len(parts) > 2 else None
    else:
        date_from = (today - timedelta(days=7)).isoformat()
        date_to   = None

    conditions: list[str] = []
    params:     list      = []

    if date_from:
        conditions.append("timestamp >= ?")
        params.append(date_from)
    if date_to:
        conditions.append("timestamp <= ?")
        params.append(date_to + "T23:59:59")
    if scenario:
        conditions.append("scenario = ?")
        params.append(scenario.upper())
    if status:
        if status.upper() == "OPEN":
            conditions.append("status = 'OPEN'")
        elif status.upper() in ("CLOSED", "FERMÉ", "FERME"):
            conditions.append("status = 'CLOSED'")

    where = ("WHERE " + " AND ".join(conditions)) if conditions else ""
    sql = f"SELECT * FROM trades {where} ORDER BY timestamp DESC"

    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row
    try:
        rows = conn.execute(sql, params).fetchall()
        return [dict(r) for r in rows]
    finally:
        conn.close()


# ── OC (pending_stop_orders) — helpers async + sync ───────────────────────────

def insert_pending_stop_order_sync(
    *,
    coach: str | None,
    instrument: str,
    side: str,
    trigger_price: float,
    trigger_direction: str,
    valid_until: str,
    sl: float | None = None,
    tp: float | None = None,
    tp1: float | None = None,
    tp2: float | None = None,
    tp3: float | None = None,
    be_trigger: float | None = None,  # niveau prix qui déclenche SL→entry (coach IVT)
    confirm_h4: bool = False,
    confirm_mode: str | None = None,
    leverage: int | None = None,   # None → fallback OUINEX_LEVERAGE (20 par défaut)
    volume: float | None = None,
    brief_id: int | None = None,
    alert_id: str | None = None,
    horizon: str = "intraday",
    notes: str = "",
) -> int:
    """Insère un OC en base (sync, utile pour CLI / scripts d'initialisation).

    `trigger_direction` : 'UP' (déclenche quand prix ≥ trigger) ou 'DOWN' (≤).
    `confirm_mode` : "h4_wick" | "5m_close" | "none" | None (=legacy : utilise confirm_h4).
    `horizon` : 'intraday' (default, RISK_PER_TRADE_PCT) | 'swing' (OC_SWING_RISK_PCT).
    `tp` : legacy single TP (rétro-compat). Si tp1/tp2/tp3 fournis, la gestion
    séquentielle TP Manager s'active au déclenchement (place_order avec TP=tp3
    + partial closes à TP1/TP2).
    """
    direction = trigger_direction.upper()
    if direction not in ("UP", "DOWN"):
        raise ValueError(f"trigger_direction doit être UP ou DOWN, reçu : {trigger_direction}")
    if confirm_mode and confirm_mode not in ("h4_wick", "5m_close", "none"):
        raise ValueError(f"confirm_mode invalide : {confirm_mode}")
    horizon_norm = (horizon or "intraday").lower()
    if horizon_norm not in ("intraday", "swing"):
        raise ValueError(f"horizon invalide : {horizon}")
    db_path = _resolve_db_path()
    with sqlite3.connect(db_path) as conn:
        cur = conn.execute(
            """INSERT INTO pending_stop_orders
               (coach, instrument, side, trigger_price, trigger_direction,
                sl, tp, tp1, tp2, tp3, be_trigger, confirm_h4, confirm_mode, valid_until, state, leverage, volume,
                brief_id, alert_id, horizon, created_at, notes)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'PENDING', ?, ?, ?, ?, ?, ?, ?)""",
            (
                coach, instrument.upper(), side.upper(), trigger_price, direction,
                sl, tp, tp1, tp2, tp3, be_trigger,
                1 if confirm_h4 else 0, confirm_mode,
                valid_until,
                # Fallback OUINEX_LEVERAGE (20) si non fourni — évite bug leverage=1
                # qui ferait que margin requise = 20× la valeur attendue.
                int(leverage) if leverage and int(leverage) > 1 else int(os.getenv("OUINEX_LEVERAGE", "20")),
                volume, brief_id, alert_id, horizon_norm,
                datetime.utcnow().isoformat(), notes,
            ),
        )
        conn.commit()
        return cur.lastrowid


def get_pending_stop_orders_sync(states: list[str] | None = None) -> list[dict]:
    """Liste les OC. Par défaut, état PENDING uniquement."""
    if states is None:
        states = ["PENDING"]
    db_path = _resolve_db_path()
    if not Path(db_path).exists():
        return []
    placeholders = ",".join("?" * len(states))
    with sqlite3.connect(db_path) as conn:
        conn.row_factory = sqlite3.Row
        rows = conn.execute(
            f"SELECT * FROM pending_stop_orders WHERE state IN ({placeholders}) "
            f"ORDER BY created_at ASC",
            states,
        ).fetchall()
    return [dict(r) for r in rows]


async def update_pending_stop_order(oc_id: int, **fields) -> None:
    """Update partiel d'un OC (state, triggered_at, margin_*, trade_id, sl, tp, notes…)."""
    if not fields:
        return
    db_path = _resolve_db_path()
    cols = ", ".join(f"{k}=?" for k in fields)
    params = list(fields.values()) + [oc_id]
    async with aiosqlite.connect(db_path) as db:
        await db.execute(f"UPDATE pending_stop_orders SET {cols} WHERE id=?", params)
        await db.commit()


def update_pending_stop_order_sync(oc_id: int, **fields) -> None:
    """Variante sync — utilisée par le parser OC (CLI / cron) pour enrichir un
    OC PENDING dont le brief associé a été complété (TPs ajoutés a posteriori)."""
    if not fields:
        return
    db_path = _resolve_db_path()
    cols = ", ".join(f"{k}=?" for k in fields)
    params = list(fields.values()) + [oc_id]
    with sqlite3.connect(db_path) as conn:
        conn.execute(f"UPDATE pending_stop_orders SET {cols} WHERE id=?", params)
        conn.commit()
