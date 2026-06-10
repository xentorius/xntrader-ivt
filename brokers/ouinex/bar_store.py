"""
Cache SQLite des bars OHLCV — survit aux redémarrages, fusionné avec les
queries Ouinex live pour offrir un historique long aux indicateurs et zones IVT.

Schéma volontairement plat et simple. Les seuls cas d'usage :
  • le buffer WS y persiste les bars reçues
  • les seeds (yfinance, etc.) y déposent l'historique
  • compute_pine_levels y lit pour combler le trou laissé par Ouinex (~5j en 1H)

API synchrone (sqlite3 stdlib). Les opérations restent sub-milliseconde tant
qu'on garde un index sur (symbol, periodicity, time).
"""
import os
import sqlite3
import threading
from contextlib import contextmanager
from pathlib import Path

DEFAULT_PATH = Path(os.getenv("OUINEX_BAR_STORE",
                              str(Path(__file__).parent.parent.parent / "journal" / "ouinex_bars.db")))

_SCHEMA = """
CREATE TABLE IF NOT EXISTS bars (
    symbol      TEXT    NOT NULL,
    periodicity TEXT    NOT NULL,
    time        INTEGER NOT NULL,
    open        REAL    NOT NULL,
    high        REAL    NOT NULL,
    low         REAL    NOT NULL,
    close       REAL    NOT NULL,
    volume      REAL    DEFAULT 0,
    PRIMARY KEY (symbol, periodicity, time)
);
CREATE INDEX IF NOT EXISTS idx_bars_lookup ON bars(symbol, periodicity, time);
"""

_init_lock = threading.Lock()
_initialized: set[str] = set()


def _ensure_schema(path: Path) -> None:
    """Crée le fichier + le schéma si absent. Idempotent et thread-safe."""
    spath = str(path)
    with _init_lock:
        if spath in _initialized:
            return
        path.parent.mkdir(parents=True, exist_ok=True)
        with sqlite3.connect(spath) as conn:
            conn.executescript(_SCHEMA)
            conn.commit()
        _initialized.add(spath)


@contextmanager
def _conn(path: Path | None = None):
    p = path or DEFAULT_PATH
    _ensure_schema(p)
    conn = sqlite3.connect(str(p))
    conn.row_factory = sqlite3.Row
    try:
        yield conn
    finally:
        conn.close()


def append(symbol: str, periodicity: str, bars: list[dict],
           path: Path | None = None) -> int:
    """Upsert d'une liste de bars. Retourne le nombre de lignes insérées/modifiées."""
    if not bars:
        return 0
    rows = [
        (symbol, periodicity,
         int(b["time"]),
         float(b["open"]), float(b["high"]), float(b["low"]), float(b["close"]),
         float(b.get("volume") or 0))
        for b in bars
    ]
    with _conn(path) as c:
        c.executemany(
            "INSERT INTO bars(symbol,periodicity,time,open,high,low,close,volume) "
            "VALUES (?,?,?,?,?,?,?,?) "
            "ON CONFLICT(symbol,periodicity,time) DO UPDATE SET "
            "open=excluded.open, high=excluded.high, low=excluded.low, "
            "close=excluded.close, volume=excluded.volume",
            rows,
        )
        c.commit()
        return c.total_changes


def load(symbol: str, periodicity: str, since: int | None = None,
         until: int | None = None, limit: int | None = None,
         path: Path | None = None) -> list[dict]:
    """Charge les bars triées par time croissant."""
    sql = "SELECT time,open,high,low,close,volume FROM bars WHERE symbol=? AND periodicity=?"
    args: list = [symbol, periodicity]
    if since is not None:
        sql += " AND time >= ?"; args.append(int(since))
    if until is not None:
        sql += " AND time <= ?"; args.append(int(until))
    sql += " ORDER BY time ASC"
    if limit is not None:
        sql += " LIMIT ?"; args.append(int(limit))
    with _conn(path) as c:
        rows = c.execute(sql, args).fetchall()
    return [dict(r) for r in rows]


def count(symbol: str, periodicity: str, path: Path | None = None) -> int:
    with _conn(path) as c:
        return c.execute(
            "SELECT COUNT(*) FROM bars WHERE symbol=? AND periodicity=?",
            (symbol, periodicity),
        ).fetchone()[0]


def latest_time(symbol: str, periodicity: str, path: Path | None = None) -> int | None:
    with _conn(path) as c:
        row = c.execute(
            "SELECT MAX(time) FROM bars WHERE symbol=? AND periodicity=?",
            (symbol, periodicity),
        ).fetchone()
    return int(row[0]) if row and row[0] is not None else None


def stats(path: Path | None = None) -> list[dict]:
    """Vue par (symbol, periodicity) : count, première/dernière barre."""
    with _conn(path) as c:
        rows = c.execute(
            "SELECT symbol, periodicity, COUNT(*) AS n, MIN(time) AS first, MAX(time) AS last "
            "FROM bars GROUP BY symbol, periodicity ORDER BY symbol, periodicity"
        ).fetchall()
    return [dict(r) for r in rows]


if __name__ == "__main__":
    import json
    import sys
    if len(sys.argv) > 1 and sys.argv[1] == "stats":
        print(json.dumps(stats(), indent=2))
    else:
        print(f"DB path : {DEFAULT_PATH}")
        print(f"Existe : {DEFAULT_PATH.exists()}")
        print(json.dumps(stats(), indent=2))
