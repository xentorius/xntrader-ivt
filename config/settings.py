from dotenv import load_dotenv
import os

load_dotenv()

# Anthropic (stratégie MS4H + synthèse hebdo)
ANTHROPIC_API_KEY = os.getenv("ANTHROPIC_API_KEY", "")

# ── Mode d'exécution ──────────────────────────────────────────────────────────
# simu : aucun ordre envoyé à Ouinex, journal seulement (recommandé pour débuter)
# demo : ordres envoyés sur le compte démo (demo-api.ouinex.com)
# live : ordres envoyés sur le compte réel (live-api.ouinex.com)
#
# Lu depuis XN_MODE dans .env. Pour rétrocompat :
#   XN_MODE absent + DEMO_MODE=true  → "simu"
#   XN_MODE absent + DEMO_MODE=false → "demo" (par sécurité, pas live par défaut)
_xn_mode_env = os.getenv("XN_MODE", "").lower()
if _xn_mode_env in ("simu", "demo", "live"):
    XN_MODE = _xn_mode_env
elif _xn_mode_env:
    raise ValueError(
        f"XN_MODE invalide : '{_xn_mode_env}' (attendu : simu | demo | live)"
    )
else:
    # Rétrocompat : on garde le comportement de DEMO_MODE
    _legacy_demo = os.getenv("DEMO_MODE", "true").lower() == "true"
    XN_MODE = "simu" if _legacy_demo else "demo"

# True si aucun ordre n'est envoyé au broker (équivalent ancien DEMO_MODE)
DEMO_MODE = (XN_MODE == "simu")
# True si on doit ouvrir une connexion broker et envoyer des ordres réels
SEND_REAL_ORDERS = (XN_MODE in ("demo", "live"))

# Ouinex — URLs dérivées du mode (overridables via .env)
if XN_MODE == "live":
    _DEFAULT_SPOT   = "https://live-api.ouinex.com"
    _DEFAULT_MARGIN = "https://live-margin-api.ouinex.com"
else:  # simu ou demo : on tape la démo (en simu, peu importe)
    _DEFAULT_SPOT   = "https://demo-api.ouinex.com"
    _DEFAULT_MARGIN = "https://demo-margin-api.ouinex.com"

OUINEX_API_KEY    = os.getenv("OUINEX_API_KEY", "")
OUINEX_API_SECRET = os.getenv("OUINEX_API_SECRET", "")
OUINEX_BASE_URL   = os.getenv("OUINEX_BASE_URL",   _DEFAULT_SPOT)
OUINEX_MARGIN_URL = os.getenv("OUINEX_MARGIN_URL", _DEFAULT_MARGIN)

# Risk management
ACCOUNT_BALANCE = float(os.getenv("ACCOUNT_BALANCE", "10000"))
RISK_PER_TRADE_PCT = float(os.getenv("RISK_PER_TRADE_PCT", "1.0"))
MAX_OPEN_POSITIONS = int(os.getenv("MAX_OPEN_POSITIONS", "2"))
MAX_DAILY_LOSSES = int(os.getenv("MAX_DAILY_LOSSES", "2"))
# Floor R:R TP1 (protège contre SL trop serré masqué par moyenne des tranches).
RISK_RR_TP1_MIN = float(os.getenv("RISK_RR_TP1_MIN", "1.2"))

# Agent
ANALYSIS_INTERVAL_MINUTES = int(os.getenv("ANALYSIS_INTERVAL_MINUTES", "15"))
DEFAULT_BROKER = os.getenv("DEFAULT_BROKER", "ouinex")

# Instruments
# NB Ouinex : certaines paires sont listées mais marquées is_active=off →
# `find_instrument_id` les rejette.
FOREX_PAIRS = ["EURUSD", "GBPUSD", "AUDUSD", "GBPJPY", "EURJPY"]
INDICES = ["US500", "GER40", "UK100", "FRA40"]
WATCHLIST = FOREX_PAIRS + INDICES

# Timeframes
ANALYSIS_TIMEFRAME = 240   # 4H analyse principale
ENTRY_TIMEFRAME = 15       # 15M confirmation entrée

# Plage CFD Ouinex indices : lun-ven 08:00-22:00 CET → fenêtre effective
# 08:30-21:30 (skip 1ère et dernière demi-heure, faible liquidité / spread élevé).
# Utilisée par agent/session.py pour le filtre per-symbole avant place_order.
IVT_CFD_OPEN_HOUR_CET   = int(os.getenv("IVT_CFD_OPEN_HOUR_CET",  "8"))
IVT_CFD_OPEN_MIN_CET    = int(os.getenv("IVT_CFD_OPEN_MIN_CET",   "0"))
IVT_CFD_CLOSE_HOUR_CET  = int(os.getenv("IVT_CFD_CLOSE_HOUR_CET", "22"))
IVT_CFD_CLOSE_MIN_CET   = int(os.getenv("IVT_CFD_CLOSE_MIN_CET",  "0"))
IVT_CFD_EDGE_BUFFER_MIN = int(os.getenv("IVT_CFD_EDGE_BUFFER_MIN", "30"))  # skip 30 min en début/fin
