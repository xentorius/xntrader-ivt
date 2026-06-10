"""
Stockage SQLite des briefings IVT analysés.

Table principale : briefs
  - source_id UNIQUE  → évite les doublons (replay:<id> ou article:<id>)
  - Niveaux JSON, biais, scénarios stockés comme TEXT JSON
"""

import json
import sqlite3
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional

DB_PATH = Path(__file__).parent / "briefs.db"

_SCHEMA = """
CREATE TABLE IF NOT EXISTS briefs (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    source_id       TEXT    UNIQUE NOT NULL,
    source_type     TEXT    NOT NULL,
    title           TEXT    NOT NULL,
    coach           TEXT    NOT NULL,
    category        TEXT    DEFAULT '',
    date            TEXT    NOT NULL,
    video_url       TEXT,
    raw_content     TEXT    DEFAULT '',
    transcript      TEXT    DEFAULT '',
    summary         TEXT    DEFAULT '',
    bias            TEXT    DEFAULT '{}',
    key_levels      TEXT    DEFAULT '{}',
    scenario_main   TEXT    DEFAULT '',
    scenario_alt    TEXT    DEFAULT '',
    watchpoints     TEXT    DEFAULT '[]',
    indices_covered TEXT    DEFAULT '[]',
    key_news        TEXT,
    actionable_trade TEXT,
    processed_at    TEXT    NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_briefs_date    ON briefs(date DESC);
CREATE INDEX IF NOT EXISTS idx_briefs_coach   ON briefs(coach);
CREATE INDEX IF NOT EXISTS idx_briefs_cat     ON briefs(category);
"""


def _conn() -> sqlite3.Connection:
    c = sqlite3.connect(str(DB_PATH))
    c.row_factory = sqlite3.Row
    return c


def init_db():
    with _conn() as c:
        c.executescript(_SCHEMA)
        _migrate(c)


def _migrate(c: sqlite3.Connection) -> None:
    """Migrations idempotentes pour les bases pré-existantes."""
    cols = {row[1] for row in c.execute("PRAGMA table_info(briefs)")}
    if "actionable_trade" not in cols:
        c.execute("ALTER TABLE briefs ADD COLUMN actionable_trade TEXT")


def already_processed(source_id: str) -> bool:
    with _conn() as c:
        row = c.execute(
            "SELECT 1 FROM briefs WHERE source_id=?", (source_id,)
        ).fetchone()
    return row is not None


def save_brief(
    source_id:      str,
    source_type:    str,
    title:          str,
    coach:          str,
    category:       str,
    date:           str,
    video_url:      Optional[str],
    raw_content:    str,
    transcript:     str,
    summary:        str,
    bias:           dict,
    key_levels:     dict,
    scenario_main:  str,
    scenario_alt:   str,
    watchpoints:    list,
    indices_covered: list,
    key_news:       Optional[str],
    actionable_trade: Optional[dict] = None,
) -> int:
    now = datetime.now(timezone.utc).isoformat()
    with _conn() as c:
        cur = c.execute(
            """INSERT OR REPLACE INTO briefs
               (source_id, source_type, title, coach, category, date, video_url,
                raw_content, transcript, summary, bias, key_levels, scenario_main,
                scenario_alt, watchpoints, indices_covered, key_news,
                actionable_trade, processed_at)
               VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (
                source_id, source_type, title, coach, category, date, video_url,
                raw_content, transcript, summary,
                json.dumps(bias, ensure_ascii=False),
                json.dumps(key_levels, ensure_ascii=False),
                scenario_main, scenario_alt,
                json.dumps(watchpoints, ensure_ascii=False),
                json.dumps(indices_covered, ensure_ascii=False),
                key_news,
                json.dumps(actionable_trade, ensure_ascii=False) if actionable_trade else None,
                now,
            ),
        )
    return cur.lastrowid


def get_briefs(
    days: int = 7,
    coach: Optional[str] = None,
    category: Optional[str] = None,
    index_filter: Optional[str] = None,
) -> list[dict]:
    """Retourne les briefings récents avec filtres optionnels."""
    conditions = [f"date >= date('now', '-{days} days')"]
    params: list = []

    if coach:
        conditions.append("LOWER(coach) LIKE ?")
        params.append(f"%{coach.lower()}%")
    if category:
        conditions.append("LOWER(category) LIKE ?")
        params.append(f"%{category.lower()}%")
    if index_filter:
        conditions.append("LOWER(indices_covered) LIKE ?")
        params.append(f"%{index_filter.lower()}%")

    where = " AND ".join(conditions)
    with _conn() as c:
        rows = c.execute(
            f"SELECT * FROM briefs WHERE {where} ORDER BY date DESC, processed_at DESC",
            params,
        ).fetchall()

    result = []
    for r in rows:
        d = dict(r)
        for key in ("bias", "key_levels", "watchpoints", "indices_covered"):
            try:
                d[key] = json.loads(d[key] or "{}")
            except Exception:
                d[key] = {}
        if d.get("actionable_trade"):
            try:
                d["actionable_trade"] = json.loads(d["actionable_trade"])
            except Exception:
                d["actionable_trade"] = None
        result.append(d)
    return result


def get_latest_by_coach(days: int = 1) -> list[dict]:
    """Retourne le briefing le plus récent par coach pour aujourd'hui."""
    with _conn() as c:
        rows = c.execute(
            """SELECT * FROM briefs WHERE date >= date('now', ? || ' days')
               GROUP BY coach ORDER BY date DESC, processed_at DESC""",
            (f"-{days}",),
        ).fetchall()
    result = []
    for r in rows:
        d = dict(r)
        for key in ("bias", "key_levels", "watchpoints", "indices_covered"):
            try:
                d[key] = json.loads(d[key] or "{}")
            except Exception:
                d[key] = {}
        result.append(d)
    return result


# Initialise la DB à l'import
init_db()
