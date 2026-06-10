"""
Gestionnaire de risque XnTrader.
Calcule les volumes, vérifie les règles avant chaque ordre.
"""
import os
from loguru import logger
from config.settings import (
    ACCOUNT_BALANCE,
    RISK_PER_TRADE_PCT,
    MAX_OPEN_POSITIONS,
    MAX_DAILY_LOSSES,
    RISK_RR_TP1_MIN,
)

# Fallback USDJPY si pas de taux live fourni (env USDJPY_REF, default 150).
# Sert à convertir les SL/notional des cross JPY (EURJPY, GBPJPY…) en USD.
# Le runner peut surcharger via le param usdjpy_rate des méthodes publiques.
_USDJPY_FALLBACK = float(os.getenv("USDJPY_REF", "150.0"))


_DEFAULT_RR_TP1_MIN_PER_STRAT = {
    # Combos A/B/C/D : SL = mèche extrême + 5 pts (souvent 30-50 pts) + TP1
    # plafonné à entry ± 30 pts (DAX) → rr_tp1 typique 0.6-0.9. Floor 0.8.
    "IVT_INTRADAY": 0.8,
    # Zone S/R : seuil 1.0 calibré sur backtest GER40 réel (TradingView, 5
    # semaines avril-mai). Quasi-équivalent à 0.4 en € (-1,1% wallet) avec
    # 4 trades de moins → meilleur ratio risk-adjusted. Garantit TP au moins
    # aussi distant que SL.
    "IVT_ZONE":     1.0,
    # ROD Non-croisement haussier : TP1 = 1×SL_dist (R:R 1.0 = optimum backtest).
    # Seuil 0.8 pour absorber légère erreur d'arrondi sans bloquer le sweet spot.
    "ROD_NC_15M_CASH": 0.8,
    "ROD_NC_DAILY":    0.8,
    # IVT_MAGIQUE et MS4H utilisent le default global (RISK_RR_TP1_MIN=1.2 par
    # défaut, calibré sur backtest semaine 2026-05-05).
}

# Seuil R:R moyen (sur 3 tranches) per-stratégie. Le filtre global est rr<2.0
# mais Combo M peut produire des R:R moyens 1.5-2.0 valides (TP1 court vers
# MM7 = rr1 faible, TP3 loin = rr3 élevé, moyenne autour de 1.8 fréquente).
# Override via env RISK_RR_MIN_<NAME> ou via cette table.
_DEFAULT_RR_MIN_PER_STRAT = {
    "IVT_MAGIQUE":      1.5,   # Combo M : avg R:R souvent 1.5-2 (Pine align 2026-05-11)
    "IVT_MAGIQUE_1H":   1.5,   # variante swing 1H — même profil R:R que la 5M
    "IVT_MAGIQUE_CASH": 1.5,   # variante détection cash IBKR (alignée sur IVT_MAGIQUE)
    "IVT_INTRADAY_CASH": 1.5,  # Combos A/B/C/D 15M cash, R:R alignés sur IVT_INTRADAY
    "TDI_INTRADAY":     1.5,   # méthode TDI Cas 1 strict, R:R 1.5-2 typique
    "RODOLPHE_HOURLY":  1.5,   # Bougie horaire : R:R 1.5-3 selon position dans range
    # ROD Non-croisement haussier : 3-tranche TP1=1×SL TP2=2×SL TP3=3×SL → moyenne 2.0
    # Passe le seuil global 2.0 mais on aligne par sécurité.
    "ROD_NC_15M_CASH":  1.8,
    "ROD_NC_DAILY":     1.8,
    # LUDO_ZONE (méthode Ludo Module 2) : TP zone-à-zone, R:R typique 2-4
    # (souvent plus large que la zone qu'on quitte). 1.5 plancher pour absorber
    # les setups serrés où la zone TP est proche (consolidation).
    "LUDO_ZONE":        1.5,
    # MS4H_ORIGINAL : version pré-rework (05/05). Prompt Claude exige R:R >= 2.5
    # côté IA mais le filtre global est plus permissif. Cohérent avec MS4H actuelle.
    "MS4H_ORIGINAL":    2.5,
}


def _rr_tp1_min_for(strategy_name: str | None) -> float:
    """Seuil R:R TP1 par stratégie. Priorité :
    1. Env override `RISK_RR_TP1_MIN_<NAME>` (force une valeur explicite)
    2. Default per-strat (`_DEFAULT_RR_TP1_MIN_PER_STRAT`)
    3. Default global `RISK_RR_TP1_MIN`
    """
    if strategy_name:
        v = os.getenv(f"RISK_RR_TP1_MIN_{strategy_name.upper()}")
        if v is not None:
            try:
                return float(v)
            except ValueError:
                pass
        if strategy_name in _DEFAULT_RR_TP1_MIN_PER_STRAT:
            return _DEFAULT_RR_TP1_MIN_PER_STRAT[strategy_name]
    return RISK_RR_TP1_MIN


def _rr_min_for(strategy_name: str | None, symbol: str | None = None) -> float:
    """Seuil R:R moyen (3 tranches) par stratégie + symbole. Priorité :
    1. Env override per-symbole `RISK_RR_MIN_<NAME>_<SYM>` (le plus prioritaire)
    2. Env override per-strat `RISK_RR_MIN_<NAME>`
    3. Default per-strat (`_DEFAULT_RR_MIN_PER_STRAT`)
    4. Default global 2.0

    Le per-symbole permet d'ajuster sur les indices où la stratégie a un profil
    R:R différent. Ex. IVT_MAGIQUE NAS100 : seuil optimum 1.0 (mean-reversion en
    range, WR 74%) vs 1.5 par défaut (backtest 64j 2026-04→06 +270 pts).
    """
    if strategy_name:
        if symbol:
            v = os.getenv(f"RISK_RR_MIN_{strategy_name.upper()}_{symbol.upper()}")
            if v is not None:
                try:
                    return float(v)
                except ValueError:
                    pass
        v = os.getenv(f"RISK_RR_MIN_{strategy_name.upper()}")
        if v is not None:
            try:
                return float(v)
            except ValueError:
                pass
        if strategy_name in _DEFAULT_RR_MIN_PER_STRAT:
            return _DEFAULT_RR_MIN_PER_STRAT[strategy_name]
    return 2.0


class RiskManager:

    def __init__(self):
        self.daily_losses = 0
        self.consecutive_losses = 0
        self.daily_pnl = 0.0

    def reset_daily(self):
        self.daily_losses = 0
        self.consecutive_losses = 0
        self.daily_pnl = 0.0
        logger.info("Compteurs journaliers réinitialisés")

    def record_trade_result(self, profit: float):
        self.daily_pnl += profit
        if profit < 0:
            self.consecutive_losses += 1
            self.daily_losses += 1
        else:
            self.consecutive_losses = 0

    @staticmethod
    def _count_non_be(positions: list[dict]) -> int:
        """Compte les positions ouvertes qui ne sont pas encore à breakeven."""
        count = 0
        for p in positions:
            sl    = p.get("stop_loss")
            entry = p.get("entry_price")
            side  = (p.get("side") or "").lower()
            if sl is None or entry is None:
                count += 1
                continue
            at_be = (side == "buy" and sl >= entry) or (side == "sell" and sl <= entry)
            if not at_be:
                count += 1
        return count

    def can_trade(self, open_positions: "list[dict] | int") -> tuple[bool, str]:
        """Vérifie toutes les règles avant de valider un signal."""
        count = open_positions if isinstance(open_positions, int) else self._count_non_be(open_positions)
        if self.consecutive_losses >= MAX_DAILY_LOSSES:
            return False, f"Arrêt journalier : {self.consecutive_losses} pertes consécutives"
        if count >= MAX_OPEN_POSITIONS:
            return False, f"Max positions atteint : {count}/{MAX_OPEN_POSITIONS} (hors BE)"
        return True, ""

    # Symboles forex Ouinex (step_size=1000, sizing en unités de base).
    _FOREX_SYMBOLS = {
        "EURUSD","GBPUSD","AUDUSD","NZDUSD",     # USD-quoted (perte/unit = sl_dist USD)
        "USDJPY","USDCHF","USDCAD","USDHKD","USDTRY","USDZAR",  # USD-based
        "EURJPY","GBPJPY","EURGBP","EURCHF","AUDJPY","CHFJPY", # crosses
    }

    _FOREX_STEP_MIN = 1000.0     # step Ouinex pour le forex (unités base)
    _INDEX_STEP_MIN = 0.01       # step Ouinex pour indices/crypto (lots)

    def step_min_for(self, symbol: str) -> float:
        sym = (symbol or "").upper().replace("/", "").replace("-", "")
        return self._FOREX_STEP_MIN if sym in self._FOREX_SYMBOLS else self._INDEX_STEP_MIN

    def _quote_to_usd_rate(
        self, symbol: str, entry: float, usdjpy_rate: float | None = None
    ) -> float:
        """Valeur en USD de 1 unité de la devise QUOTE du symbol.

        Sert à convertir une perte exprimée en devise quote vers USD :
          perte_USD_par_unit_base = sl_dist × quote_to_usd_rate
          nominal_USD_par_unit_base = entry × quote_to_usd_rate

        - USD-quoted (EURUSD/GBPUSD/AUDUSD/NZDUSD) : quote=USD → 1.0
        - USD-base (USDJPY/USDCHF/USDCAD…) : quote≠USD mais 1 unit USD = 1 USD
          donc on prend l'inverse de l'entry (USD/quote rate)
        - Cross JPY (EURJPY/GBPJPY/AUDJPY/CHFJPY) : quote=JPY → 1/USDJPY
          (fallback env USDJPY_REF si rate non fourni)
        - Autres crosses (EURGBP/EURCHF) : fallback legacy 1/entry
        """
        sym = (symbol or "").upper().replace("/", "").replace("-", "")
        if sym not in self._FOREX_SYMBOLS:
            return 1.0  # indices : déjà géré côté appelant (point_value=1)
        if sym.endswith("USD"):
            return 1.0
        if sym.startswith("USD"):
            return 1.0 / entry if entry > 0 else 1.0
        if sym.endswith("JPY"):
            rate = usdjpy_rate if (usdjpy_rate and usdjpy_rate > 0) else _USDJPY_FALLBACK
            return 1.0 / rate
        # EURGBP/EURCHF : approximation legacy (pas dans la watchlist MS4H actuelle)
        return 1.0 / entry if entry > 0 else 1.0

    def _risk_per_unit(
        self, symbol: str, entry: float, sl_dist: float,
        usdjpy_rate: float | None = None,
    ) -> float:
        """Perte USD par unité de quantité pour 1 SL touché.

        - Indices/crypto en lots : sl_dist × point_value (point_value≈1 USD/pt)
        - Forex : sl_dist × quote_to_usd_rate (conversion devise quote → USD)
        """
        sym = (symbol or "").upper().replace("/", "").replace("-", "")
        if sym not in self._FOREX_SYMBOLS:
            return sl_dist  # indices : point_value=1 USDT/pt par défaut
        return sl_dist * self._quote_to_usd_rate(symbol, entry, usdjpy_rate)

    def adapt_volume_and_sl(
        self,
        symbol: str,
        entry: float,
        stop_loss: float,
        target_volume: float,
        free_balance: float,
        leverage: int,
        margin_safety_pct: float = 0.15,
        max_sl_widen_factor: float = None,
        usdjpy_rate: float | None = None,
    ) -> tuple[float | None, float | None, str]:
        """Ramène (volume, SL) dans les bornes broker en préservant le risque cible.

        Cas traités :
          A. Volume idéal entre step_min et max_qty_margin → laisse tel quel.
          B. Volume > max_qty_margin (margin guard) → cap au max ET élargit le
             SL pour que le risque réel reste = risque cible.
          C. Volume < step_min (forex SL trop serré) → force volume=step_min,
             vérifie que la margin requise tient, et élargit le SL idem.
          D. SL élargi > `max_sl_widen_factor` × SL original → SKIP : on refuse
             un SL qui dénature le setup initial.
          E. Step_min × prix / leverage > limite margin → SKIP : infaisable
             structurellement (cas typique GBPJPY à lev 20x + faible solde).

        Retourne (volume, new_sl, raison_log). Si infaisable : (None, None, reason).
        """
        sym = (symbol or "").upper().replace("/", "").replace("-", "")
        is_forex = sym in self._FOREX_SYMBOLS
        step_min = self._FOREX_STEP_MIN if is_forex else self._INDEX_STEP_MIN
        max_widen = (
            max_sl_widen_factor
            if max_sl_widen_factor is not None
            else float(os.getenv("RISK_SL_MAX_WIDEN_FACTOR", "3.0"))
        )

        sl_dist_orig = abs(entry - stop_loss)
        if sl_dist_orig <= 0:
            return None, None, "SL distance nulle"

        # Capacité margin par trade (en USD) puis convertie en max_qty.
        # Pour les forex non-USD-quoted (cross JPY notamment), le nominal USD
        # par unité base ≠ entry. Ex : 1 EURJPY (entry=184) vaut ~1.23 USD,
        # pas 184 USD. Sans cette conversion, le margin guard surestime la
        # margin engagée d'un facteur USDJPY (~150×) et cape le volume à
        # ~1/150 de ce qui serait possible. Cf. incident EURJPY 2026-05-22.
        margin_limit_usd = free_balance * margin_safety_pct
        if is_forex:
            quote_to_usd = self._quote_to_usd_rate(symbol, entry, usdjpy_rate)
            notional_per_unit_usd = entry * quote_to_usd
        else:
            notional_per_unit_usd = entry  # indices : 1 lot ≈ entry USD nominal
        max_qty_margin = margin_limit_usd * max(leverage, 1) / max(notional_per_unit_usd, 1e-9)

        # Risque cible préservé : risk_amount = volume_initial × perte_par_unite
        risk_per_unit_orig = self._risk_per_unit(symbol, entry, sl_dist_orig, usdjpy_rate)
        risk_amount = target_volume * risk_per_unit_orig

        if risk_amount <= 0:
            return None, None, "risque cible nul"

        side_sign = 1 if entry > stop_loss else -1  # BUY si SL < entry

        # Cas A : volume idéal dans les bornes → retourne tel quel
        if target_volume >= step_min and target_volume <= max_qty_margin:
            return target_volume, stop_loss, "ok"

        # Cas B : volume > max margin → cap, GARDE le SL initial (le risque réel
        # devient < risque cible, ce qui est plus sûr que d'élargir le SL et
        # déformer le setup). Comportement legacy AUTOCAP préservé.
        if target_volume > max_qty_margin:
            qty_final = max_qty_margin
            if qty_final < step_min:
                # Sous-cas : même au cap on est sous le step → infaisable
                return None, None, (
                    f"margin guard donne qty_max={qty_final:.4f} < step_min={step_min} "
                    f"({symbol} entry={entry} lev={leverage}x free={free_balance:.0f}$)"
                )
            real_risk = qty_final * risk_per_unit_orig
            return round(qty_final, 4), stop_loss, (
                f"cap margin : vol {target_volume:.4f}→{qty_final:.4f} "
                f"(risque réel {real_risk:.2f}$ vs cible {risk_amount:.2f}$, SL inchangé)"
            )

        # Cas C : volume < step_min → SKIP. Le sizing demandé est en-dessous
        # du step broker, généralement parce que le SL est trop serré (cas
        # typique forex : SL 5 pips → volume calculé 500 < step 1000). Forcer
        # step_min dénaturerait le risque cible (×2 ou plus). Mieux : skip propre,
        # le coach doit reprendre le setup avec un SL plus large.
        if target_volume < step_min:
            required_margin = step_min * notional_per_unit_usd / max(leverage, 1)
            if required_margin > margin_limit_usd:
                needed_lev = (
                    step_min * notional_per_unit_usd / margin_limit_usd
                    if margin_limit_usd > 0
                    else float("inf")
                )
                return None, None, (
                    f"step_min={step_min} requiert margin {required_margin:.0f}$ > "
                    f"limite {margin_limit_usd:.0f}$ — infaisable à lev={leverage}x "
                    f"(besoin ≥{needed_lev:.0f}x ou solde plus gros)"
                )
            return None, None, (
                f"volume calculé {target_volume:.4f} < step Ouinex {step_min} "
                f"(SL {sl_dist_orig:.4f} trop serré pour ce step — risque réel "
                f"serait ×{step_min / max(target_volume, 1e-9):.1f} cible)"
            )

        # Filet (ne devrait pas arriver)
        return target_volume, stop_loss, "ok (fallback)"

    def calculate_volume(
        self,
        symbol: str,
        entry: float,
        stop_loss: float,
        account_balance: float = None,
        point_value_usdt: float = 1.0,
        usdjpy_rate: float | None = None,
        risk_pct: float | None = None,
    ) -> float:
        """
        Calcule le volume pour risquer exactement RISK_PER_TRADE_PCT% si SL touché.

        Pour indices/crypto (step Ouinex < 1) : qty en lots.
            qty = risk_usd / (sl_dist × point_value_usdt)

        Pour forex (step Ouinex = 1000) : qty en unités de base.
            perte_USD_par_unit = sl_dist × quote_to_usd_rate
            qty = risk_USD / perte_USD_par_unit

        Cross JPY : quote_to_usd_rate = 1/USDJPY (param usdjpy_rate ou fallback
        env USDJPY_REF). L'ancienne approximation `entry / sl_dist` surestimait
        qty d'un facteur entry/USDJPY (~1.23× EURJPY, 1.42× GBPJPY).
        """
        balance = account_balance or ACCOUNT_BALANCE
        effective_risk_pct = risk_pct if risk_pct is not None else RISK_PER_TRADE_PCT
        risk_amount = balance * (effective_risk_pct / 100)
        sl_dist = abs(entry - stop_loss)

        if sl_dist == 0:
            logger.warning(f"[Risk] SL distance nulle pour {symbol} — volume min appliqué")
            return 0.01

        sym = (symbol or "").upper().replace("/", "").replace("-", "")
        is_forex = sym in self._FOREX_SYMBOLS

        if is_forex:
            quote_to_usd = self._quote_to_usd_rate(symbol, entry, usdjpy_rate)
            loss_per_unit_usd = sl_dist * quote_to_usd
            if loss_per_unit_usd <= 0:
                logger.warning(f"[Risk] perte/unit nulle pour {symbol} — volume min")
                return self._FOREX_STEP_MIN
            qty_units = risk_amount / loss_per_unit_usd
            qty = round(max(self._FOREX_STEP_MIN, min(qty_units, 3_000_000.0)), 0)
            logger.debug(
                f"[Risk][FOREX] {symbol} | balance={balance:.0f}$ risque={risk_amount:.2f}$ | "
                f"entry={entry} sl_dist={sl_dist} q2usd={quote_to_usd:.5f} → {qty:.0f} unités"
            )
            return qty

        # Indices / crypto : sizing en lots (legacy)
        qty = risk_amount / (sl_dist * point_value_usdt)
        qty = round(max(0.01, min(qty, 10000.0)), 4)

        logger.debug(
            f"[Risk] {symbol} | balance={balance:.0f} USDT | "
            f"risque={risk_amount:.2f} USDT ({effective_risk_pct}%) | "
            f"SL={sl_dist:.1f}pts | val={point_value_usdt} USDT/pt | "
            f"→ {qty} lots"
        )
        return qty

    def validate_decision(self, decision: dict, open_positions: "list[dict] | int", strategy_name: str | None = None) -> tuple[bool, str]:
        """
        Validation finale d'une décision agent avant exécution.
        Retourne (ok, raison_du_refus).
        `strategy_name` permet de personnaliser le seuil R:R TP1 par stratégie
        via env RISK_RR_TP1_MIN_<NAME>.
        """
        if decision.get("action") == "WAIT":
            return False, "Décision WAIT"

        # R:R minimum (moyenne 3 tranches) per-strategy avec override per-symbole
        rr = decision.get("risk_reward", 0)
        symbol = decision.get("symbol")
        rr_min = _rr_min_for(strategy_name, symbol=symbol)
        if rr < rr_min:
            return False, f"R:R insuffisant: {rr:.1f} (minimum {rr_min:.1f} pour {strategy_name or 'default'})"

        # R:R TP1 minimum : protège contre les SL trop serrés masqués par la
        # moyenne sur 3 TP. Seuil per-strategy via RISK_RR_TP1_MIN_<NAME>.
        rr_tp1_min = _rr_tp1_min_for(strategy_name)
        entry = decision.get("entry_price")
        sl = decision.get("stop_loss")
        tp1 = decision.get("take_profit_1") or decision.get("tp1")
        if entry and sl and tp1:
            sl_dist = abs(entry - sl)
            tp1_dist = abs(tp1 - entry)
            if sl_dist > 0:
                rr_tp1 = tp1_dist / sl_dist
                if rr_tp1 < rr_tp1_min:
                    return False, f"R:R TP1 insuffisant: {rr_tp1:.2f} (minimum {rr_tp1_min}) — SL trop proche"

        # Confiance minimum
        confidence = decision.get("confidence", 0)
        if confidence < 6:
            return False, f"Confiance trop faible: {confidence}/10 (minimum 6)"

        # SL obligatoire
        if not decision.get("stop_loss"):
            return False, "Stop Loss manquant"

        can, reason = self.can_trade(open_positions)
        if not can:
            return False, reason

        return True, ""
