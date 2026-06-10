"""
Source de données OHLCV via Ouinex GraphQL — drop-in pour data/tradingview.py.

Deux flux complémentaires :
  • Query  HTTPS  margin_instrument_price_bars  → snapshot historique (1H/4H/D OK,
                                                   intra-30m vide pour CFD/forex)
  • WS     margin_instrument_price_bar         → push d'une nouvelle barre à la
                                                   clôture (toutes périodicités)

Les bars reçues par WS sont accumulées dans un buffer mémoire (BarBuffer) et
fusionnées avec le snapshot historique quand on appelle get_ohlcv_multi_tf().

API publique compatible avec data/tradingview.py :
  - get_quote(symbol)                  → dict
  - get_ohlcv(symbol, count, tf)       → list (signature étendue par rapport à TV)
  - get_ohlcv_multi_tf(symbol, count_5m) → {"5M","15M","30M","1H"}
  - get_full_market_context(symbol)    → {symbol, quote, indicators, levels, last_50_bars}
  - get_indicator_values()             → {}    (stub : indicateurs calculés côté stratégie)
  - get_pine_levels()                  → {"lines":[], "labels":[]}  (stub : à porter)
  - change_symbol(symbol, tf)          → True  (no-op : Ouinex est par-instrument)
  - start_live_streams(symbols, tfs)   → démarre les subscriptions WS en background
  - stop_live_streams()
"""
import asyncio
import json
import os
import time
from collections import defaultdict, deque
from datetime import datetime, timezone
from typing import Iterable

import httpx
import websockets
from dotenv import load_dotenv
from loguru import logger

from brokers.ouinex import bar_store
from config.settings import OUINEX_BASE_URL, OUINEX_MARGIN_URL

load_dotenv()

# ── Endpoints ────────────────────────────────────────────────────────────────
# URLs dérivées de XN_MODE via config.settings (live-api seulement si XN_MODE=live)
_SPOT_BASE   = OUINEX_BASE_URL.rstrip("/")
_MARGIN_BASE = OUINEX_MARGIN_URL.rstrip("/")
_SPOT_GQL    = f"{_SPOT_BASE}/graphql"
_MARGIN_GQL  = f"{_MARGIN_BASE}/graphql"
_MARGIN_WS   = f"{_MARGIN_BASE}/graphql".replace("https://", "wss://").replace("http://", "ws://")

_API_KEY    = os.getenv("OUINEX_API_KEY", "")
_API_SECRET = os.getenv("OUINEX_API_SECRET", "")

# ── Mapping TF interne ↔ Ouinex periodicity ──────────────────────────────────
TF_TO_PERIODICITY = {
    "1M":  "minute",
    "5M":  "minute5",
    "10M": "minute10",
    "15M": "minute15",
    "30M": "minute30",
    "1H":  "hour",
    "4H":  "hour4",
    "8H":  "hour8",
    "1D":  "day",
    "1W":  "week",
}
PERIODICITY_TO_MINUTES = {
    "minute": 1, "minute5": 5, "minute10": 10, "minute15": 15, "minute30": 30,
    "hour": 60, "hour4": 240, "hour8": 480, "day": 1440, "week": 10080,
}

# ── Auth (JWT cache thread-safe) ─────────────────────────────────────────────
_jwt: str = ""
_jwt_expires: float = 0.0
_jwt_lock = asyncio.Lock()


async def _ensure_jwt() -> str:
    global _jwt, _jwt_expires
    async with _jwt_lock:
        if _jwt and time.time() < _jwt_expires - 60:
            return _jwt
        if not _API_KEY or not _API_SECRET:
            raise RuntimeError("OUINEX_API_KEY / OUINEX_API_SECRET manquants dans .env")
        mutation = """mutation ($k: String!, $s: String!) {
          service_signin(service_api_key: $k, service_api_secret: $s) { jwt expires_at }
        }"""
        async with httpx.AsyncClient(timeout=15) as c:
            r = await c.post(_SPOT_GQL, json={"query": mutation,
                                              "variables": {"k": _API_KEY, "s": _API_SECRET}})
            data = r.json()
        if "errors" in data:
            raise RuntimeError(f"Auth Ouinex échec : {data['errors']}")
        _jwt         = data["data"]["service_signin"]["jwt"]
        _jwt_expires = data["data"]["service_signin"]["expires_at"] / 1000
        logger.info("Ouinex JWT renouvelé (market_data)")
        return _jwt


# ── Helpers ──────────────────────────────────────────────────────────────────
def _iso_to_ts(iso: str) -> int:
    """ISO 8601 UTC → epoch seconds."""
    return int(datetime.fromisoformat(iso.replace("Z", "+00:00")).timestamp())


def _bar_from_gql(b: dict) -> dict:
    """Convertit la structure Ouinex en {time,open,high,low,close,volume}."""
    return {
        "time":   _iso_to_ts(b["updated_at"]),
        "open":   float(b["open"]),
        "high":   float(b["high"]),
        "low":    float(b["low"]),
        "close":  float(b["close"]),
        "volume": float(b.get("volume_to") or 0),
    }


def _aggregate(bars: list[dict], src_minutes: int, dst_minutes: int) -> list[dict]:
    """Agrège des barres src_minutes en barres dst_minutes."""
    if dst_minutes <= src_minutes or not bars:
        return bars
    ratio = dst_minutes // src_minutes
    if ratio < 2:
        return bars
    sorted_bars = sorted(bars, key=lambda b: b["time"])
    result = []
    bucket_secs = dst_minutes * 60
    cur_bucket = None
    for b in sorted_bars:
        bkey = (b["time"] // bucket_secs) * bucket_secs
        if cur_bucket is None or bkey != cur_bucket["time"]:
            if cur_bucket is not None:
                result.append(cur_bucket)
            cur_bucket = {**b, "time": bkey}
        else:
            cur_bucket["high"]   = max(cur_bucket["high"], b["high"])
            cur_bucket["low"]    = min(cur_bucket["low"], b["low"])
            cur_bucket["close"]  = b["close"]
            cur_bucket["volume"] = cur_bucket.get("volume", 0) + b.get("volume", 0)
    if cur_bucket is not None:
        result.append(cur_bucket)
    return result


# ── Buffer mémoire des bars reçues via WS ────────────────────────────────────
class BarBuffer:
    """Buffer mémoire (symbol, periodicity) → deque[bar] limité à `maxlen` bars."""

    def __init__(self, maxlen: int = 2000):
        self._buf: dict[tuple[str, str], deque] = defaultdict(lambda: deque(maxlen=maxlen))
        self._maxlen = maxlen

    def push(self, symbol: str, periodicity: str, bar: dict) -> None:
        key = (symbol, periodicity)
        d = self._buf[key]
        if d and d[-1]["time"] == bar["time"]:
            d[-1] = bar
        else:
            d.append(bar)

    def seed(self, symbol: str, periodicity: str, bars: Iterable[dict]) -> None:
        key = (symbol, periodicity)
        self._buf[key] = deque(sorted(bars, key=lambda b: b["time"]), maxlen=self._maxlen)

    def get(self, symbol: str, periodicity: str, count: int | None = None) -> list[dict]:
        d = self._buf.get((symbol, periodicity)) or deque()
        if count is None:
            return list(d)
        return list(d)[-count:]


buffer = BarBuffer()


# ── Query historique ─────────────────────────────────────────────────────────
_BARS_QUERY = """
query ($id: String!, $p: MarginInstrumentHistoryPeriodicity!, $limit: Int) {
  margin_instrument_price_bars(instrument_id: $id, periodicity: $p, limit: $limit) {
    open high low close volume_from volume_to updated_at
  }
}
"""


async def query_bars(symbol: str, periodicity: str = "hour", limit: int = 5000) -> list[dict]:
    """Snapshot historique d'un instrument à une périodicité Ouinex."""
    jwt = await _ensure_jwt()
    async with httpx.AsyncClient(timeout=20) as c:
        r = await c.post(
            _MARGIN_GQL,
            headers={"Content-Type": "application/json", "Authorization": f"Bearer {jwt}"},
            json={"query": _BARS_QUERY, "variables": {"id": symbol, "p": periodicity, "limit": limit}},
        )
        data = r.json()
    if "errors" in data:
        logger.warning(f"query_bars({symbol},{periodicity}) errors: {data['errors']}")
        return []
    raw = data.get("data", {}).get("margin_instrument_price_bars") or []
    return sorted([_bar_from_gql(b) for b in raw], key=lambda b: b["time"])


# ── Subscription WS ──────────────────────────────────────────────────────────
_SUBSCRIPTION_QUERY = """
subscription ($id: String!, $p: MarginInstrumentHistoryPeriodicity!) {
  margin_instrument_price_bar(instrument_id: $id, periodicity: $p) {
    open high low close volume_from volume_to updated_at
  }
}
"""

_live_tasks: list[asyncio.Task] = []
_stop_event: asyncio.Event | None = None


async def _stream_one(symbol: str, periodicity: str, stop: asyncio.Event) -> None:
    """Maintient une subscription WS pour (symbol, periodicity) avec auto-reconnect."""
    backoff = 1.0
    while not stop.is_set():
        try:
            jwt = await _ensure_jwt()
            async with websockets.connect(
                _MARGIN_WS,
                subprotocols=["graphql-transport-ws"],
                additional_headers={"Authorization": f"Bearer {jwt}"},
                ping_interval=20,
                ping_timeout=20,
            ) as ws:
                await ws.send(json.dumps({"type": "connection_init", "payload": {}}))
                ack = json.loads(await asyncio.wait_for(ws.recv(), timeout=10))
                if ack.get("type") != "connection_ack":
                    raise RuntimeError(f"unexpected: {ack}")
                sub_id = f"{symbol}:{periodicity}"
                await ws.send(json.dumps({
                    "id": sub_id, "type": "subscribe",
                    "payload": {
                        "query": _SUBSCRIPTION_QUERY,
                        "variables": {"id": symbol, "p": periodicity},
                    },
                }))
                logger.info(f"WS sub OK {symbol} @ {periodicity}")
                backoff = 1.0
                while not stop.is_set():
                    try:
                        raw = await asyncio.wait_for(ws.recv(), timeout=60)
                    except asyncio.TimeoutError:
                        continue
                    msg = json.loads(raw)
                    mtype = msg.get("type")
                    if mtype == "next":
                        bar_raw = msg["payload"]["data"]["margin_instrument_price_bar"]
                        if bar_raw:
                            bar = _bar_from_gql(bar_raw)
                            buffer.push(symbol, periodicity, bar)
                            try:
                                bar_store.append(symbol, periodicity, [bar])
                            except Exception as e:
                                logger.warning(f"bar_store append KO {symbol}/{periodicity}: {e}")
                    elif mtype == "error":
                        logger.warning(f"WS sub error {sub_id} : {msg['payload']}")
                        break
                    elif mtype == "complete":
                        logger.info(f"WS sub closed by server: {sub_id}")
                        break
        except Exception as e:
            if stop.is_set():
                return
            logger.warning(f"WS {symbol}/{periodicity} reco dans {backoff:.1f}s ({type(e).__name__}: {e})")
            try:
                await asyncio.wait_for(stop.wait(), timeout=backoff)
                return
            except asyncio.TimeoutError:
                pass
            backoff = min(60, backoff * 2)


async def start_live_streams(symbols: Iterable[str],
                             periodicities: Iterable[str] = ("minute5", "minute15")) -> None:
    """Lance une subscription WS par (symbol × periodicity) en background."""
    global _stop_event, _live_tasks
    if _live_tasks:
        logger.warning("Live streams déjà démarrés — stop_live_streams() d'abord")
        return
    _stop_event = asyncio.Event()
    for sym in symbols:
        for p in periodicities:
            task = asyncio.create_task(_stream_one(sym, p, _stop_event), name=f"stream:{sym}:{p}")
            _live_tasks.append(task)
    logger.info(f"Démarré {len(_live_tasks)} stream(s) live")


async def stop_live_streams() -> None:
    if _stop_event:
        _stop_event.set()
    for t in _live_tasks:
        t.cancel()
    await asyncio.gather(*_live_tasks, return_exceptions=True)
    _live_tasks.clear()


# ── API publique drop-in ─────────────────────────────────────────────────────
async def get_quote(symbol: str) -> dict:
    """Dernière bar disponible. Cascade minute → minute5 (WS alimenté) → minute15 → hour.

    Fix bug 2026-05-12 : sur CFD, minute & hour Ouinex sont souvent périmés.
    minute5 est lui alimenté en quasi-temps réel via WS, donc on le préfère
    avant de tomber sur hour qui peut dater de plusieurs jours.
    """
    for p in ("minute", "minute5", "minute15", "hour"):
        try:
            bars = await query_bars(symbol, periodicity=p, limit=1)
        except Exception:
            continue
        if bars:
            b = bars[-1]
            return {"symbol": symbol, "time": b["time"],
                    "open": b["open"], "high": b["high"], "low": b["low"],
                    "close": b["close"], "volume": b["volume"]}
    return {}


async def get_ohlcv(symbol: str, count: int = 100, tf: str = "5M") -> list[dict]:
    """Historique de `count` barres pour `symbol` au timeframe interne `tf`."""
    periodicity = TF_TO_PERIODICITY.get(tf, "hour")
    buffered = buffer.get(symbol, periodicity)
    if len(buffered) >= count:
        return buffered[-count:]
    bars = await query_bars(symbol, periodicity=periodicity, limit=count)
    if bars:
        return bars[-count:]
    return buffered


def _merge_by_time(*sources: list[dict]) -> list[dict]:
    """Fusionne plusieurs listes de bars, dédup par `time`, tri ascendant.
    Sur collision, la dernière source écrase (priorité = ordre des arguments,
    plus à droite = plus prioritaire — utile pour faire gagner les barres fraîches)."""
    merged: dict[int, dict] = {}
    for src in sources:
        for b in src or []:
            t = int(b.get("time") or 0)
            if t > 0:
                merged[t] = b
    return [merged[t] for t in sorted(merged)]


async def get_ohlcv_multi_tf(symbol: str, count_5m: int = 600) -> dict:
    """
    Construit le dict {"5M","15M","30M","1H"} en fusionnant 3 sources :
      1. `bar_store` (SQLite persistant, alimenté par le stream WS sur la durée)
      2. `query_bars` (snapshot HTTPS, frais mais plafonné côté Ouinex)
      3. `buffer` (deque mémoire WS, bars de la session courante)

    L'API Ouinex plafonne `query_bars` (~25 hour, ~100 minute5, ~58 minute15),
    donc une query directe seule ne suffit pas pour les stratégies qui
    réclament plus d'historique (ex: BB Magique 160×5M, IVT_ZONE 2 sem 1H).
    """
    target_15m = max(count_5m // 3, 200)
    target_30m = max(count_5m // 6, 100)
    target_1h  = max(count_5m // 12, 200)

    fresh_5m, fresh_15m, fresh_30m, fresh_1h = await asyncio.gather(
        query_bars(symbol, periodicity="minute5",  limit=count_5m),
        query_bars(symbol, periodicity="minute15", limit=target_15m),
        query_bars(symbol, periodicity="minute30", limit=target_30m),
        query_bars(symbol, periodicity="hour",     limit=target_1h),
        return_exceptions=True,
    )
    fresh_5m  = fresh_5m  if isinstance(fresh_5m,  list) else []
    fresh_15m = fresh_15m if isinstance(fresh_15m, list) else []
    fresh_30m = fresh_30m if isinstance(fresh_30m, list) else []
    fresh_1h  = fresh_1h  if isinstance(fresh_1h,  list) else []

    bars_5m  = _merge_by_time(bar_store.load(symbol, "minute5"),  buffer.get(symbol, "minute5"),  fresh_5m)
    bars_15m = _merge_by_time(bar_store.load(symbol, "minute15"), buffer.get(symbol, "minute15"), fresh_15m)
    bars_30m = _merge_by_time(bar_store.load(symbol, "minute30"), buffer.get(symbol, "minute30"), fresh_30m)
    bars_1h  = _merge_by_time(bar_store.load(symbol, "hour"),     buffer.get(symbol, "hour"),     fresh_1h)

    if not bars_15m and bars_5m:
        bars_15m = _aggregate(bars_5m, 5, 15)
    if not bars_30m and bars_5m:
        bars_30m = _aggregate(bars_5m, 5, 30)
    elif not bars_30m and bars_15m:
        bars_30m = _aggregate(bars_15m, 15, 30)

    # Fix bug 2026-05-12 : bars hour Ouinex souvent périmées (API plafonnée 25 bars
    # + pas de WS sub hour → bar_store stagne). Si les 5M sont plus fraîches que
    # les 1H, on reconstruit depuis 5M (toujours alimenté en WS).
    # Sans ce fix, MS4H/IVT_INTRADAY analysent des données vieilles de plusieurs
    # jours et envoient des signaux avec entry_price décalé de 50-100 pts.
    #
    # Fix 2026-05-19 : on rebuild aussi pour combler les trous historiques
    # (bar_store hour peut être figé alors que fresh API ramène ~25 bars récentes
    # → MAGIQUE 1H plafonnait à 136/160). On reconstruit dès qu'on a des 5M et
    # qu'il manque des bars 1H, ou que la 1H est périmée.
    if bars_5m:
        last_5m_time = bars_5m[-1]["time"]
        last_1h_time = bars_1h[-1]["time"] if bars_1h else 0
        stale = last_5m_time > last_1h_time + 3600
        has_gaps = len(bars_1h) < target_1h
        if stale or has_gaps:
            rebuilt_1h = _aggregate(bars_5m, 5, 60)
            seen = {b["time"] for b in bars_1h}
            added = 0
            for b in rebuilt_1h:
                if b["time"] not in seen:
                    bars_1h.append(b)
                    added += 1
            bars_1h.sort(key=lambda b: b["time"])
            logger.debug(
                f"[ohlcv][{symbol}] rebuild 1H depuis 5M "
                f"(stale={stale}, gaps={has_gaps}, +{added} bars, "
                f"total {len(bars_1h)})"
            )

    if len(bars_5m)  > count_5m:    bars_5m  = bars_5m[-count_5m:]
    if len(bars_15m) > target_15m:  bars_15m = bars_15m[-target_15m:]
    if len(bars_30m) > target_30m:  bars_30m = bars_30m[-target_30m:]
    if len(bars_1h)  > target_1h:   bars_1h  = bars_1h[-target_1h:]

    return {"5M": bars_5m, "15M": bars_15m, "30M": bars_30m, "1H": bars_1h}


async def get_full_market_context(symbol: str) -> dict:
    """Compatible MS4H : quote + indicators (vide) + niveaux IVT + last_50_bars.

    Fix bug 2026-05-12 : on passe par get_ohlcv_multi_tf pour les bars 1H afin de
    bénéficier du fix "bars hour périmées → rebuild depuis 5M". Sinon MS4H lisait
    des bars 1H vieilles de 8 jours (API Ouinex hour plafonnée + pas de WS).
    On demande count_5m=720 (12 bars × 60 = 60 bars 1H reconstruites).
    """
    quote_task  = asyncio.create_task(get_quote(symbol))
    multi_task  = asyncio.create_task(get_ohlcv_multi_tf(symbol, count_5m=720))
    levels_task = asyncio.create_task(get_pine_levels(symbol))
    quote, multi, levels = await asyncio.gather(
        quote_task, multi_task, levels_task, return_exceptions=True
    )
    bars_1h = (multi.get("1H", []) if isinstance(multi, dict) else [])[-50:]
    return {
        "symbol":        symbol,
        "quote":         quote if isinstance(quote, dict) else {},
        "indicators":    {},
        "levels":        levels if isinstance(levels, dict) else {"lines": [], "labels": []},
        "last_50_bars":  bars_1h,
        "multi_tf":      multi if isinstance(multi, dict) else {},
    }


async def get_indicator_values() -> dict:
    """Stub : les indicateurs sont calculés côté stratégie (pandas/numpy)."""
    return {}


async def get_pine_levels(symbol: str | None = None) -> dict:
    """
    Niveaux S/R IVT (port Python de tools/ivt_zones.pine).

    `symbol` est requis pour l'implémentation Ouinex (chaque query est par-instrument).
    Reste optionnel pour compat. avec la signature TradingView ; renvoie alors un dict vide.
    """
    if not symbol:
        return {"lines": [], "labels": []}
    from agent.strategies.ivt.pine_levels import compute_pine_levels
    return await compute_pine_levels(symbol, query_bars)


async def change_symbol(symbol: str, timeframe: str | None = None) -> bool:
    """No-op : Ouinex est par-instrument, pas de notion de chart actif."""
    return True


# ── CLI smoke test ───────────────────────────────────────────────────────────
if __name__ == "__main__":
    async def main():
        sym = "BTCUSD"
        logger.info(f"=== Smoke test {sym} ===")
        ctx = await get_full_market_context(sym)
        print(json.dumps({k: (len(v) if isinstance(v, list) else v)
                          for k, v in ctx.items()}, indent=2, default=str))
        multi = await get_ohlcv_multi_tf(sym, count_5m=200)
        print({k: len(v) for k, v in multi.items()})

    asyncio.run(main())
