"""
Stockage des notifications poussées vers l'app Android (en plus des emails).

Table simple : id auto, ticker, direction, kind (zone|arena|...), is_arena flag
pour les instruments tradés sur Arena (canal dédié haute priorité côté app).
"""
import os
import sqlite3
import time
from datetime import datetime
from pathlib import Path
from typing import Optional

import pytz

DB_PATH = Path(__file__).parent / "briefs.db"
_CET = pytz.timezone("Europe/Paris")

# Tickers tradés manuellement sur Arena → flag is_arena=1 sur les notifs zone
ARENA_TICKERS = {
    t.strip().upper()
    for t in os.getenv("ARENA_TICKERS", "DAX,NAS,BTC,ETH").split(",")
    if t.strip()
}

_SCHEMA = """
CREATE TABLE IF NOT EXISTS notifications (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    created_at  INTEGER NOT NULL,
    kind        TEXT    NOT NULL,
    title       TEXT    NOT NULL,
    body        TEXT    NOT NULL,
    ticker      TEXT,
    direction   TEXT,
    is_arena    INTEGER DEFAULT 0,
    payload     TEXT
);
CREATE INDEX IF NOT EXISTS idx_notif_created ON notifications(created_at DESC);
"""


def _ensure_schema():
    with sqlite3.connect(str(DB_PATH)) as c:
        c.executescript(_SCHEMA)


def insert(
    kind: str,
    title: str,
    body: str,
    ticker: Optional[str] = None,
    direction: Optional[str] = None,
    payload: Optional[str] = None,
    is_arena: Optional[bool] = None,
) -> int:
    """Insère une notification. is_arena=None → auto-détection via ARENA_TICKERS,
    sinon force la valeur (utile pour les signaux générés par les stratégies Arena
    sur des symboles qui ne sont pas dans ARENA_TICKERS, ex: GER40, SPX500).

    Préfixe le body avec un timestamp CET (`🕐 HH:MM CET\\n`) pour que l'app Android
    affiche l'heure sans dépendre du formatage local du téléphone."""
    _ensure_schema()
    if is_arena is None:
        is_arena_flag = 1 if (ticker and ticker.upper() in ARENA_TICKERS) else 0
    else:
        is_arena_flag = 1 if is_arena else 0
    ts_cet = datetime.now(_CET).strftime("%H:%M CET")
    if not body.startswith("🕐"):
        body = f"🕐 {ts_cet}\n{body}"
    with sqlite3.connect(str(DB_PATH)) as c:
        cur = c.execute(
            "INSERT INTO notifications(created_at, kind, title, body, ticker, direction, is_arena, payload) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (int(time.time()), kind, title, body, ticker, direction, is_arena_flag, payload),
        )
        c.commit()
        # Garde les 500 dernières (anti-bloat)
        c.execute(
            "DELETE FROM notifications WHERE id NOT IN "
            "(SELECT id FROM notifications ORDER BY id DESC LIMIT 500)"
        )
        c.commit()
        return cur.lastrowid or 0


def list_since(since_ts: int, limit: int = 100) -> list[dict]:
    _ensure_schema()
    with sqlite3.connect(str(DB_PATH)) as c:
        c.row_factory = sqlite3.Row
        rows = c.execute(
            "SELECT * FROM notifications WHERE created_at > ? "
            "ORDER BY created_at DESC LIMIT ?",
            (since_ts, limit),
        ).fetchall()
    return [dict(r) for r in rows]
