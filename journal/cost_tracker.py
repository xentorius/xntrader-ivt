"""
Suivi des coûts API Claude — commun à XnCopyIVT et XnTrader.
Écrit dans ~/.xntrader/api_costs.db (base partagée entre les deux projets).
"""

import os
import sqlite3
from datetime import datetime, timezone
from pathlib import Path

# Base partagée entre runner / xnbrief / dashboard. Override via XN_COSTS_DB
# pour isoler plusieurs instances sur la même machine.
COSTS_DB = Path(os.getenv("XN_COSTS_DB") or (Path.home() / ".xntrader" / "api_costs.db"))

# Tarifs au 29/04/2026 — USD par 1 million de tokens
_PRICES: dict[str, dict[str, float]] = {
    # Anthropic
    "claude-sonnet-4-6":           {"input": 3.0,   "output": 15.0},
    "claude-haiku-4-5-20251001":   {"input": 0.80,  "output": 4.0},
    "claude-haiku-4-5":            {"input": 0.80,  "output": 4.0},
    "claude-opus-4-7":             {"input": 15.0,  "output": 75.0},
    "claude-opus-4-5":             {"input": 15.0,  "output": 75.0},
    # Gemini (AI Studio pricing)
    "gemini-2.5-pro":              {"input": 1.25,  "output": 10.0},
    "gemini-2.5-flash":            {"input": 0.075, "output": 0.30},
    "gemini-2.5-flash-lite":       {"input": 0.05,  "output": 0.10},
    "gemini-1.5-pro":              {"input": 1.25,  "output": 5.0},
    "gemini-1.5-flash":            {"input": 0.075, "output": 0.30},
}
_DEFAULT = {"input": 3.0, "output": 15.0}

_INIT = """
CREATE TABLE IF NOT EXISTS api_calls (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    timestamp     TEXT    NOT NULL,
    project       TEXT    NOT NULL,
    model         TEXT    NOT NULL,
    context       TEXT,
    input_tokens  INTEGER DEFAULT 0,
    output_tokens INTEGER DEFAULT 0,
    cost_usd      REAL    DEFAULT 0,
    created_at    TEXT    DEFAULT (datetime('now'))
);
CREATE INDEX IF NOT EXISTS idx_ac_ts      ON api_calls(timestamp);
CREATE INDEX IF NOT EXISTS idx_ac_project ON api_calls(project);
CREATE INDEX IF NOT EXISTS idx_ac_model   ON api_calls(model);
"""


def _conn() -> sqlite3.Connection:
    COSTS_DB.parent.mkdir(parents=True, exist_ok=True)
    c = sqlite3.connect(str(COSTS_DB))
    c.row_factory = sqlite3.Row
    return c


def init_db():
    with _conn() as c:
        c.executescript(_INIT)


def log_call(
    project: str,
    model: str,
    context: str,
    input_tokens: int,
    output_tokens: int,
) -> float:
    """Enregistre un appel API et retourne le coût en USD."""
    price = _PRICES.get(model, _DEFAULT)
    cost = (input_tokens * price["input"] + output_tokens * price["output"]) / 1_000_000
    ts = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S")
    with _conn() as c:
        c.execute(
            """INSERT INTO api_calls
               (timestamp, project, model, context, input_tokens, output_tokens, cost_usd)
               VALUES (?,?,?,?,?,?,?)""",
            (ts, project, model, context, input_tokens, output_tokens, round(cost, 8)),
        )
    return cost


init_db()
