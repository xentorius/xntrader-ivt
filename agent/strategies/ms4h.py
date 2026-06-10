"""
Stratégie MS4H — Market Structure 4H/15M.
Analyse multi-timeframe via Claude API, opère sur indices + forex.
"""
import math
import os
from datetime import datetime, timedelta
import pytz
import anthropic
from loguru import logger

from agent.strategies.base import BaseStrategy
from config.settings import (
    ANTHROPIC_API_KEY, RISK_PER_TRADE_PCT, MAX_OPEN_POSITIONS
)
from journal.database import get_open_trades, get_recent_decisions

CET = pytz.timezone("Europe/Paris")

# Cadence : on n'analyse que dans la fenêtre des 15 premières minutes après
# chaque close de bougie 4H (8h, 12h, 16h, 20h CET). Aligne la fréquence de
# décision sur le timeframe analysé et limite le sur-trading intra-bougie.
MS4H_4H_CLOSE_HOURS = {8, 12, 16, 20}
MS4H_4H_WINDOW_MIN = 15

# Cooldown : pas de re-signal sur un même symbole+side dans cette fenêtre.
MS4H_COOLDOWN_HOURS = 24

# Filtres de qualité (override en WAIT si l'IA répond en dessous).
MS4H_MIN_CONFIDENCE = 8
MS4H_MIN_RR = 2.5


def _is_indices_open() -> bool:
    """Plage d'ouverture globale des indices : lun-ven 08:00-22:00 CET."""
    now = datetime.now(CET)
    if now.weekday() >= 5:
        return False
    h = now.hour + now.minute / 60
    return 8.0 <= h < 22.0


def _is_4h_close_window() -> bool:
    """True dans les 15 min suivant un close de bougie 4H (8/12/16/20 CET)."""
    now = datetime.now(CET)
    return now.hour in MS4H_4H_CLOSE_HOURS and now.minute < MS4H_4H_WINDOW_MIN


_client = anthropic.Anthropic(api_key=ANTHROPIC_API_KEY)

# Watchlist par défaut — override possible via MS4H_SYMBOLS (CSV) dans .env
_DEFAULT_WATCHLIST = [
    "GER40", "FRA40",
    "EURUSD", "GBPUSD", "USDJPY", "USDCHF", "AUDUSD", "GBPJPY",
]
MS4H_WATCHLIST = [
    s.strip().upper() for s in os.getenv("MS4H_SYMBOLS", "").split(",") if s.strip()
] or _DEFAULT_WATCHLIST

_SYSTEM_PROMPT = f"""Tu es XnTrader, un agent de trading algorithmique professionnel spécialisé en Forex et indices.

## Tes règles de trading (non négociables)
1. R:R minimum 1:{MS4H_MIN_RR} — refuse toute opportunité en dessous
2. Confiance minimum {MS4H_MIN_CONFIDENCE}/10 pour émettre un BUY/SELL — sinon réponds WAIT
3. Maximum {MAX_OPEN_POSITIONS} positions ouvertes simultanément
4. Pas de trade dans les 15 premières minutes après l'ouverture NY (21h15 CET)
5. Arrêt après 2 pertes consécutives dans la journée
6. Risque par trade : {RISK_PER_TRADE_PCT}% du capital
7. Toujours placer un Stop Loss — jamais de trade sans SL

## Politique de sélectivité
Tu n'analyses qu'une fois par bougie 4H (8h/12h/16h/20h CET). En conséquence chaque signal compte :
préfère répondre WAIT si le setup est marginal plutôt que de forcer un trade. Cible ~1 trade/jour
réparti sur la watchlist, pas un trade par bougie.

## Méthodologie d'analyse
- Structure de marché 4H : Higher Highs/Higher Lows (bullish) ou Lower Highs/Lower Lows (bearish)
- Confluences : EMA 20, niveaux de support/résistance, RSI, MACD
- Entrée sur le timeframe 15M après confirmation de la direction 4H
- Placer SL sous/au-dessus du dernier swing significatif
- TP1 au prochain niveau clé, TP2 à au moins {MS4H_MIN_RR}x le risque

## Format de réponse
Tu dois TOUJOURS répondre avec l'outil `trading_decision`. Même si ta décision est de ne rien faire.

## Raisonnement
Pense étape par étape : structure de marché → momentum → confluence → niveau d'entrée → R:R → décision.
"""

_TOOLS = [
    {
        "name": "trading_decision",
        "cache_control": {"type": "ephemeral"},
        "description": "Émet une décision de trading structurée après analyse du marché.",
        "input_schema": {
            "type": "object",
            "properties": {
                "symbol": {"type": "string", "description": "Paire forex ou indice ex: EURUSD, GER40"},
                "action": {
                    "type": "string",
                    "enum": ["BUY", "SELL", "WAIT"],
                    "description": "BUY = long, SELL = short, WAIT = pas de trade maintenant"
                },
                "entry_price": {"type": "number", "description": "Prix d'entrée suggéré (null si WAIT)"},
                "stop_loss": {"type": "number", "description": "Niveau de Stop Loss (null si WAIT)"},
                "take_profit_1": {"type": "number", "description": "Premier Take Profit (null si WAIT)"},
                "take_profit_2": {"type": "number", "description": "Deuxième Take Profit (null si WAIT)"},
                "risk_reward": {"type": "number", "description": "Ratio Risk:Reward calculé"},
                "confidence": {
                    "type": "integer",
                    "minimum": 1,
                    "maximum": 10,
                    "description": "Confiance dans le setup de 1 (faible) à 10 (très fort)"
                },
                "reasoning": {"type": "string", "description": "Raisonnement concis : pourquoi cette décision"},
                "wait_reason": {"type": "string", "description": "Si WAIT : pourquoi ne pas trader maintenant"}
            },
            "required": ["symbol", "action", "confidence", "reasoning"]
        }
    }
]


def _sma(values: list, period: int) -> float | None:
    if len(values) < period:
        return None
    return sum(values[-period:]) / period


def _ema(values: list, period: int) -> float | None:
    if len(values) < period:
        return None
    k = 2 / (period + 1)
    ema = sum(values[:period]) / period
    for v in values[period:]:
        ema = v * k + ema * (1 - k)
    return ema


def _stdev(values: list, period: int) -> float | None:
    if len(values) < period:
        return None
    window = values[-period:]
    mean = sum(window) / period
    return math.sqrt(sum((x - mean) ** 2 for x in window) / period)


def _rsi(values: list, period: int = 14) -> float | None:
    if len(values) < period + 1:
        return None
    gains, losses = [], []
    for i in range(1, len(values)):
        d = values[i] - values[i - 1]
        gains.append(max(d, 0))
        losses.append(max(-d, 0))
    avg_gain = sum(gains[-period:]) / period
    avg_loss = sum(losses[-period:]) / period
    if avg_loss == 0:
        return 100.0
    rs = avg_gain / avg_loss
    return round(100 - 100 / (1 + rs), 2)


def _macd(values: list) -> tuple | None:
    if len(values) < 35:
        return None
    ema12 = _ema(values, 12)
    ema26 = _ema(values, 26)
    if ema12 is None or ema26 is None:
        return None
    macd_line = ema12 - ema26
    return round(macd_line, 4)


def _compute_indicators(bars: list) -> dict:
    """Calcule les indicateurs techniques depuis les barres OHLCV."""
    if not bars:
        return {}
    closes = [b.get("close", 0) for b in bars]
    highs  = [b.get("high", 0) for b in bars]
    lows   = [b.get("low", 0) for b in bars]
    result = {}

    for p in [20, 50, 200]:
        v = _sma(closes, p)
        if v:
            result[f"SMA{p}"] = round(v, 4)

    for p in [20, 50]:
        v = _ema(closes, p)
        if v:
            result[f"EMA{p}"] = round(v, 4)

    basis = _sma(closes, 20)
    std   = _stdev(closes, 20)
    if basis and std:
        result["BB_upper"] = round(basis + 2 * std, 4)
        result["BB_lower"] = round(basis - 2 * std, 4)
        result["BB_basis"] = round(basis, 4)

    rsi = _rsi(closes)
    if rsi:
        result["RSI14"] = rsi

    macd = _macd(closes)
    if macd is not None:
        result["MACD"] = macd

    return result


def _format_market_context(ctx: dict) -> str:
    quote = ctx.get("quote", {})
    tv_indicators = ctx.get("indicators", {})
    levels = ctx.get("levels", {})
    bars = ctx.get("last_50_bars", [])

    # Indicateurs calculés depuis les barres (toujours disponibles)
    computed = _compute_indicators(bars)
    # Fusion : indicateurs TradingView en priorité, calculés en complément
    all_indicators = {**computed, **{k: v for k, v in tv_indicators.items() if v}}

    lines = [
        f"## Analyse de marché — {ctx.get('symbol', 'N/A')}",
        "",
        "### Prix actuel",
        f"- Open: {quote.get('open')} | High: {quote.get('high')} | Low: {quote.get('low')} | Close: {quote.get('close')}",
        "",
        "### Indicateurs techniques",
    ]
    for name, values in all_indicators.items():
        lines.append(f"- {name}: {values}")

    lines += ["", "### Niveaux clés (Pine Script)"]
    for level in levels.get("lines", [])[:10]:
        lines.append(f"- [{level.get('study')}] {level.get('price')}")
    for label in levels.get("labels", [])[:10]:
        lines.append(f"- [{label.get('study')}] {label.get('text')}: {label.get('price')}")

    if bars:
        lines += ["", "### 5 dernières bougies (OHLCV)"]
        for b in bars[-5:]:
            lines.append(f"- {b.get('time')} O:{b.get('open')} H:{b.get('high')} L:{b.get('low')} C:{b.get('close')}")

    return "\n".join(lines)


class MS4HStrategy(BaseStrategy):

    @property
    def name(self) -> str:
        return "MS4H"

    @property
    def symbols(self) -> list[str]:
        return MS4H_WATCHLIST

    @property
    def interval_minutes(self) -> int:
        return 15

    async def analyze(self, symbol: str, open_positions: int = 0, daily_losses: int = 0, **kwargs) -> dict:
        if not _is_indices_open():
            return {
                "symbol": symbol,
                "action": "WAIT",
                "confidence": 0,
                "reasoning": "Hors plage d'ouverture indices (08:00-22:00 CET lun-ven).",
                "wait_reason": "Hors heures marché indices"
            }

        if not _is_4h_close_window():
            return {
                "symbol": symbol,
                "action": "WAIT",
                "confidence": 0,
                "reasoning": "Hors fenêtre de close 4H — analyse réservée aux 15 min suivant 8h/12h/16h/20h CET.",
                "wait_reason": "Hors fenêtre 4H",
            }

        if open_positions >= MAX_OPEN_POSITIONS:
            logger.info(f"[MS4H] Max positions atteint ({open_positions}/{MAX_OPEN_POSITIONS}), skip {symbol}")
            return {
                "symbol": symbol,
                "action": "WAIT",
                "confidence": 0,
                "reasoning": "Nombre maximum de positions ouvertes atteint.",
                "wait_reason": f"{open_positions}/{MAX_OPEN_POSITIONS} positions actives"
            }

        market_context = kwargs.get("market_context", {"symbol": symbol})

        # Skip pré-appel : si OHLC manquant, Claude répondra WAIT de toute façon.
        # Évite le coût API inutile (vu sur US500 quand le bridge ne remonte rien).
        quote = (market_context.get("quote") or {}) if isinstance(market_context, dict) else {}
        if quote.get("close") is None:
            logger.debug(f"[MS4H] OHLC manquant pour {symbol}, skip pré-appel Claude")
            return {
                "symbol": symbol,
                "action": "WAIT",
                "confidence": 0,
                "reasoning": "Données OHLC indisponibles côté bridge marché.",
                "wait_reason": "OHLC None",
            }

        # Anti-pyramidage : refuse si une position MS4H est déjà ouverte sur ce symbole.
        # On ne discrimine pas par side : ouvrir l'opposé reviendrait à hedger sans marge
        # supplémentaire (Ouinex agrège par symbole).
        try:
            open_ms4h = await get_open_trades(strategy="MS4H")
        except Exception as e:
            logger.warning(f"[MS4H] get_open_trades échoué ({e}), filtre anti-pyramidage désactivé pour ce cycle")
            open_ms4h = []
        if any(t.get("symbol") == symbol for t in open_ms4h):
            return {
                "symbol": symbol,
                "action": "WAIT",
                "confidence": 0,
                "reasoning": f"Position MS4H déjà ouverte sur {symbol} — pas de pyramidage.",
                "wait_reason": "Position déjà ouverte",
            }

        # Cooldown : refuse si une décision exécutée (BUY/SELL) sur le même symbole
        # a moins de MS4H_COOLDOWN_HOURS. Évite le re-signal du même setup à chaque
        # bougie 4H suivante.
        try:
            recent = await get_recent_decisions(limit=80, strategy="MS4H")
        except Exception as e:
            logger.warning(f"[MS4H] get_recent_decisions échoué ({e}), filtre cooldown désactivé pour ce cycle")
            recent = []
        cutoff = datetime.now(CET) - timedelta(hours=MS4H_COOLDOWN_HOURS)
        for d in recent:
            if d.get("symbol") != symbol:
                continue
            if d.get("action") not in ("BUY", "SELL"):
                continue
            ts_raw = d.get("timestamp")
            if not ts_raw:
                continue
            try:
                ts = datetime.fromisoformat(ts_raw)
                if ts.tzinfo is None:
                    ts = CET.localize(ts)
            except (ValueError, TypeError):
                continue
            if ts >= cutoff:
                return {
                    "symbol": symbol,
                    "action": "WAIT",
                    "confidence": 0,
                    "reasoning": f"Cooldown {MS4H_COOLDOWN_HOURS}h actif sur {symbol} (dernière décision exécutée à {ts_raw}).",
                    "wait_reason": f"Cooldown {MS4H_COOLDOWN_HOURS}h",
                }

        user_message = _format_market_context(market_context)

        if daily_losses > 0:
            user_message += f"\n\n⚠️ Note : {daily_losses} perte(s) consécutive(s) aujourd'hui."

        logger.debug(f"[MS4H] Envoi contexte à Claude pour {symbol}")

        response = _client.messages.create(
            model="claude-sonnet-4-6",
            max_tokens=1024,
            system=[{
                "type": "text",
                "text": _SYSTEM_PROMPT,
                "cache_control": {"type": "ephemeral"}
            }],
            tools=_TOOLS,
            messages=[{"role": "user", "content": user_message}]
        )

        if hasattr(response, "usage"):
            try:
                from journal.cost_tracker import log_call as _log_cost
                _log_cost("XnTrader", response.model, "MS4H",
                          response.usage.input_tokens, response.usage.output_tokens)
            except Exception:
                pass

        for block in response.content:
            if block.type == "tool_use" and block.name == "trading_decision":
                decision = block.input
                logger.info(
                    f"[MS4H] Décision [{decision['symbol']}]: {decision['action']} "
                    f"(confiance: {decision['confidence']}/10)"
                )

                # Garde-fous post-décision : on n'exécute jamais en dessous des
                # seuils, même si Claude juge le setup acceptable. Override en WAIT.
                if decision.get("action") in ("BUY", "SELL"):
                    conf = decision.get("confidence") or 0
                    rr = decision.get("risk_reward") or 0
                    if conf < MS4H_MIN_CONFIDENCE or rr < MS4H_MIN_RR:
                        logger.info(
                            f"[MS4H] Décision {decision['action']} {symbol} rejetée "
                            f"(conf={conf}/{MS4H_MIN_CONFIDENCE}, R:R={rr}/{MS4H_MIN_RR})"
                        )
                        return {
                            "symbol": symbol,
                            "action": "WAIT",
                            "confidence": conf,
                            "reasoning": decision.get("reasoning", ""),
                            "wait_reason": (
                                f"Filtre qualité : conf {conf}<{MS4H_MIN_CONFIDENCE} "
                                f"ou R:R {rr}<{MS4H_MIN_RR}"
                            ),
                        }
                return decision

        logger.warning(f"[MS4H] Claude n'a pas retourné de décision structurée pour {symbol}")
        return {
            "symbol": symbol,
            "action": "WAIT",
            "confidence": 0,
            "reasoning": "Pas de décision retournée par l'agent.",
            "wait_reason": "Erreur interne agent"
        }
