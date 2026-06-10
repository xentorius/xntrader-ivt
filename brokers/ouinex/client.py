"""
Client Ouinex GraphQL.
  Spot   : OUINEX_BASE_URL/graphql   → auth, balance
  Margin : OUINEX_MARGIN_URL/graphql → ordres dérivés, positions

URLs et clés sont dérivées de XN_MODE (simu/demo/live) via config.settings —
ne lire jamais directement les env vars ici, sinon risque de divergence
avec le mode actif (ex: settings calcule demo-api mais l'env n'a rien défini).
"""
import asyncio
import os
import time
import httpx
from loguru import logger

from config.settings import (
    OUINEX_BASE_URL, OUINEX_MARGIN_URL,
    OUINEX_API_KEY, OUINEX_API_SECRET,
    XN_MODE,
)

_SPOT_BASE   = OUINEX_BASE_URL.rstrip("/")
_MARGIN_BASE = OUINEX_MARGIN_URL.rstrip("/")

SPOT_GQL   = f"{_SPOT_BASE}/graphql"
MARGIN_GQL = f"{_MARGIN_BASE}/graphql"

API_KEY    = OUINEX_API_KEY
API_SECRET = OUINEX_API_SECRET

# ── Mutations / Queries ────────────────────────────────────────────────────────

_AUTH = """
mutation ($k: String!, $s: String!) {
  service_signin(service_api_key: $k, service_api_secret: $s) {
    jwt expires_at
  }
}
"""

_BALANCE = """
{
  accounts_balances {
    currency_id
    wallet_id
    free_balance
    total_balance
    exposed_balance
    margin_exposure
    free_balance_USDT: free_balance_quoted(quote_currency_id: "USDT")
  }
}
"""

_INSTRUMENTS = """
query ($is_active: ToggleSwitch!, $pager: PagerInput) {
  margin_instruments(is_active: $is_active, pager: $pager) {
    margin_instrument_id
    name
    min_quantity
    max_quantity
    step_size
    min_leverage
    max_leverage
  }
}
"""

_OPEN_POSITIONS = """
query ($pager: PagerInput) {
  open_margin_positions(pager: $pager) {
    margin_position_id
    instrument_id
    side
    amount
    entry_price
    stop_loss
    take_profit
    pnl
    leverage
  }
}
"""

# closed_margin_positions n'expose pas margin_order_id ni created_at/closed_at —
# le timestamp de fermeture est `updated_at`. Le matching avec un trade DB se fait
# sur (instrument_id, side, amount±ε, entry_price±ε, ts_proche).
_CLOSED_POSITIONS = """
query ($pager: PagerInput) {
  closed_margin_positions(pager: $pager) {
    margin_position_id
    instrument_id
    side
    amount
    entry_price
    exit_price
    pnl
    leverage
    stop_loss
    take_profit
    updated_at
  }
}
"""

_OPEN_ORDERS = """
query ($pager: PagerInput) {
  open_margin_orders(pager: $pager) {
    margin_order_id
    instrument_id
    side
    quantity
    price
    status
  }
}
"""

_CREATE_ORDER = """
mutation (
  $quantity:      Float!
  $instrument_id: String!
  $leverage:      Int!
  $side:          MarginPositionSide!
  $type:          MarginOrderType!
  $price:         Float
  $stop_loss:     Float
  $take_profit:   Float
) {
  create_margin_order(
    quantity:      $quantity
    instrument_id: $instrument_id
    leverage:      $leverage
    side:          $side
    type:          $type
    price:         $price
    stop_loss:     $stop_loss
    take_profit:   $take_profit
  ) {
    margin_order_id
  }
}
"""

_CANCEL_ORDER = """
mutation ($margin_order_id: String!) {
  cancel_margin_order(margin_order_id: $margin_order_id)
}
"""

_UPDATE_POSITION = """
mutation (
  $margin_position_id: String!
  $leverage:           Int!
  $stop_loss:          Float
  $take_profit:        Float
) {
  update_open_margin_position(
    margin_position_id: $margin_position_id
    leverage:           $leverage
    stop_loss:          $stop_loss
    take_profit:        $take_profit
  ) {
    margin_position_id
    stop_loss
    take_profit
  }
}
"""


class OuinexClient:
    def __init__(self):
        self.jwt: str = ""
        self.jwt_expires: int = 0
        # Cache du payload accounts_balances (sizing critique).
        # Absorbe les microblackouts API : 18/05/2026 trade FRA40 RR=4.2
        # perdu sur timeout 15s isolé alors que la balance était lue OK
        # 4s plus tôt dans le même cycle.
        self._balance_data_cache: tuple[list | None, float] = (None, 0.0)
        self._balance_cache_ttl: float = 30.0
        # Fallback "last-known-good" balance (TTL long, 2h) :
        # 2026-05-20 NAS100 SELL Magique refusé 2× le matin suite à ReadTimeout,
        # puis 2× SPX500 BUY ZONE le soir (17:46 et 19:43) avec un TTL initial
        # de 10 min : le dernier sizing réussi datait de 12:18 (OC#33), donc
        # le cache était expiré depuis 5h. La balance ne bouge pas
        # significativement sur 1-2h (sizing risk basé sur capital/équity),
        # et un sizing stale reste très loin meilleur que rater un trade
        # R:R 2+ sur un timeout réseau isolé. Reste live (vraie balance
        # broker) — distinct du fallback ACCOUNT_BALANCE config (proscrit).
        self._last_good_balance_data: tuple[list | None, float] = (None, 0.0)
        self._last_good_ttl: float = 7200.0
        logger.info(f"Ouinex [{XN_MODE.upper()}] | spot={SPOT_GQL} | margin={MARGIN_GQL}")

    # ── Transport ──────────────────────────────────────────────────────────────

    async def _gql(self, url: str, query: str,
                   variables: dict | None = None, auth: bool = True,
                   retries: int = 0, timeout: float = 15.0) -> dict:
        """
        retries : nombre de réessais sur erreurs transitoires (timeout, réseau).
                  Doit rester à 0 pour les mutations non-idempotentes (place_order,
                  cancel_order, update_position) — sinon risque de double-effet
                  si la requête a été appliquée puis la réponse perdue.
        timeout : délai HTTP par tentative (la durée totale max ≈ timeout × (retries+1)).
        """
        headers = {"Content-Type": "application/json"}
        if auth:
            await self._ensure_auth()
            headers["Authorization"] = f"Bearer {self.jwt}"
        payload = {"query": query, "variables": variables or {}}

        attempt = 0
        while True:
            try:
                async with httpx.AsyncClient(timeout=timeout) as c:
                    r = await c.post(url, json=payload, headers=headers)
                    r.raise_for_status()
                    result = r.json()
                if "errors" in result:
                    raise RuntimeError(f"GraphQL errors: {result['errors']}")
                return result.get("data", {})
            except (httpx.TimeoutException, httpx.NetworkError,
                    httpx.RemoteProtocolError) as e:
                if attempt < retries:
                    logger.warning(
                        f"[Ouinex] {type(e).__name__} (tentative {attempt+1}"
                        f"/{retries+1}) — retry après blip réseau"
                    )
                    attempt += 1
                    continue
                raise

    async def _ensure_auth(self):
        if self.jwt and time.time() < self.jwt_expires - 60:
            return
        if not API_KEY or not API_SECRET:
            raise RuntimeError("OUINEX_API_KEY / OUINEX_API_SECRET manquants dans .env")
        data = await self._gql(
            SPOT_GQL, _AUTH,
            {"k": API_KEY, "s": API_SECRET},
            auth=False,
        )
        self.jwt          = data["service_signin"]["jwt"]
        self.jwt_expires  = data["service_signin"]["expires_at"] / 1000
        logger.info("JWT Ouinex renouvelé")

    async def connect(self) -> bool:
        """Vérifie la connexion en forçant une authentification JWT."""
        try:
            await self._ensure_auth()
            return True
        except Exception as e:
            logger.error(f"Ouinex connexion échouée: {e}")
            return False

    # ── Compte ─────────────────────────────────────────────────────────────────

    async def _get_balance_data(self) -> list[dict]:
        """
        Retourne `accounts_balances` avec cache TTL et retry court.

        Le sizing risk est appelé plusieurs fois par cycle (equity puis
        free_balance) — sans cache, chaque blip Ouinex coûte un trade.
        Le TTL 30s permet aussi de servir des données fraîches même si
        l'API timeout sur un appel isolé.

        Fallback last-known-good (TTL 10min) : si l'API échoue ET qu'on
        a une lecture récente, on la sert avec warning plutôt que lever.
        La balance ne bouge pas significativement en quelques minutes —
        et un sizing sur valeur stale réelle reste très loin meilleur
        que rater un trade R:R 2+ sur un timeout réseau isolé.
        """
        cached, expires_at = self._balance_data_cache
        now = time.time()
        if cached is not None and expires_at > now:
            return cached
        try:
            bal_timeout = float(os.getenv("OUINEX_BALANCE_TIMEOUT_SEC", "8.0"))
            data = await self._gql(SPOT_GQL, _BALANCE, retries=1, timeout=bal_timeout)
        except Exception as e:
            last_good, last_good_expires = self._last_good_balance_data
            if last_good is not None and last_good_expires > now:
                age = self._last_good_ttl - (last_good_expires - now)
                logger.warning(
                    f"[Ouinex] balance API échec ({type(e).__name__}) — "
                    f"fallback last-known-good (age {age:.0f}s)"
                )
                return last_good
            raise
        balances = data.get("accounts_balances", [])
        self._balance_data_cache = (balances, now + self._balance_cache_ttl)
        self._last_good_balance_data = (balances, now + self._last_good_ttl)
        return balances

    async def get_equity_usdt(self) -> float:
        """
        Retourne l'equity totale USDT = total_balance USDT (free + exposed/collateral)
        + somme des PnL flottants des positions ouvertes.

        Reflète le capital réellement disponible pour le sizing risk, contrairement à
        free_balance seul qui ignore le collateral bloqué dans les positions ouvertes.
        """
        # 1) Total USDT (free + collateral bloqué) — somme tous les comptes USDT
        balances = await self._get_balance_data()
        usdt_total = sum(
            float(a.get("total_balance") or 0)
            for a in balances if a.get("currency_id") == "USDT"
        )
        # Fallback USD si pas d'USDT (rare, comptes legacy)
        if usdt_total == 0:
            usdt_total = sum(
                float(a.get("free_balance_USDT") or a.get("total_balance") or 0)
                for a in balances if a.get("currency_id") == "USD"
            )

        # 2) PnL flottant des positions ouvertes
        try:
            positions = await self.get_open_positions()
            open_pnl  = sum(float(p.get("pnl") or 0) for p in positions)
        except Exception:
            open_pnl = 0.0

        return usdt_total + open_pnl

    # Alias pour compatibilité (ex-get_balance_usdt → maintenant equity)
    async def get_balance_usdt(self) -> float:
        return await self.get_equity_usdt()

    async def get_balance_usd(self) -> float:
        return await self.get_equity_usdt()

    async def get_free_balance_usdt(self) -> float:
        """
        Free margin USDT disponible pour ouvrir de nouvelles positions margin.

        Contrairement à une simple somme cross-wallet, Ouinex ne convertit PAS
        automatiquement les autres currencies (EUR, GBP...) en collateral
        margin USDT. L'incident 2026-05-13 NAS100 (rejet `NOT_ENOUGH_MARGIN`
        avec available 1014.90 < required 2963.37) a révélé que l'ancienne
        version sommait tout — USDT margin (1499) + EUR cash (9302 ≈ 10887
        USDT equiv) — et retournait 12 391$, faussant le garde-fou
        margin × 0.15 = 1858$ alors que la vraie capacité était ~1015$.

        Logique :
          1. Filtre `wallet_id='MAIN'` (sub-wallets UUID auto-créés ignorés).
          2. Si au moins une currency a `margin_exposure > 0` (= collateral
             margin actif), retourne la somme de leur `free_balance_quoted`
             USDT — c'est le collateral que Ouinex accepte pour les positions.
          3. Sinon (aucune position ouverte) : retourne USDT.free puis USD
             en fallback (Ouinex utilise USDT comme quote margin par défaut).
        """
        balances = await self._get_balance_data()
        # 1) Filtre wallet principal
        main = [a for a in balances if a.get("wallet_id") == "MAIN"]
        if not main:
            main = balances   # fallback robustesse si tagging change

        # 2) Currencies avec collateral margin actif
        collateral = [a for a in main if (a.get("margin_exposure") or 0) > 0]
        if collateral:
            return sum(
                float(a.get("free_balance_USDT") or a.get("free_balance") or 0)
                for a in collateral
            )

        # 3) Pas de position ouverte → fallback USDT puis USD
        for cid in ("USDT", "USD"):
            for a in main:
                if a.get("currency_id") == cid:
                    fb = float(a.get("free_balance") or 0)
                    if fb > 0:
                        return fb
        return 0.0

    # ── Instruments ────────────────────────────────────────────────────────────

    async def get_margin_instruments(self) -> list[dict]:
        data = await self._gql(
            MARGIN_GQL, _INSTRUMENTS,
            {"is_active": "on", "pager": {"limit": 200, "offset": 0}},
        )
        return data.get("margin_instruments", [])

    # Cache step_size / min_quantity par instrument_id (TTL 1h).
    _instrument_specs_cache: dict = {}
    _instrument_specs_ts: float = 0.0

    async def get_instrument_specs(self, instrument_id: str) -> dict:
        """Retourne {step_size, min_quantity, max_quantity} pour un instrument.

        Fix bug GBPJPY 2026-05-12 : Ouinex impose step_size par instrument
        (forex = 1000, indices = 0.01). place_order doit envoyer quantity
        multiple de step_size sinon GraphQL `QUANTITY_MUST_BE_A_MULTIPLE_OF_STEP_SIZE`.
        """
        import time
        if time.time() - self._instrument_specs_ts > 3600 or not self._instrument_specs_cache:
            instruments = await self.get_margin_instruments()
            self._instrument_specs_cache = {
                i["margin_instrument_id"].upper(): {
                    "step_size":    float(i.get("step_size") or 0.01),
                    "min_quantity": float(i.get("min_quantity") or 0.01),
                    "max_quantity": float(i.get("max_quantity") or 1e9),
                    "name":         i.get("name", ""),
                }
                for i in instruments
            }
            self._instrument_specs_ts = time.time()
        return self._instrument_specs_cache.get(instrument_id.upper(), {})

    async def find_instrument_id(self, asset: str) -> str | None:
        mapping = self._instrument_map()
        asset_up = asset.upper()
        for ivt_key, ouinex_id in mapping.items():
            if ivt_key in asset_up or asset_up in ivt_key:
                return ouinex_id
        instruments = await self.get_margin_instruments()
        normalized  = asset_up.replace("/", "").replace("-", "").replace("_", "").replace(" ", "")
        for inst in instruments:
            iid  = inst["margin_instrument_id"].upper()
            name = inst.get("name", "").upper().replace("/", "").replace("-", "")
            if iid == normalized or name == normalized:
                return inst["margin_instrument_id"]
        logger.warning(f"Instrument introuvable pour '{asset}'")
        return None

    def _instrument_map(self) -> dict[str, str]:
        raw = os.getenv("INSTRUMENT_MAP", "DAX:GER40")
        result = {}
        for pair in raw.split(","):
            pair = pair.strip()
            if ":" in pair:
                k, v = pair.split(":", 1)
                result[k.strip().upper()] = v.strip()
        return result

    # ── Positions ──────────────────────────────────────────────────────────────

    async def get_open_positions(self, instrument_id: str | None = None) -> list[dict]:
        # retries=2 : query read-only idempotente, absorbe les ConnectTimeout
        # transients vers demo-margin-api.ouinex.com (cf. incidents 2026-05-27).
        data      = await self._gql(MARGIN_GQL, _OPEN_POSITIONS,
                                    {"pager": {"limit": 100, "offset": 0}},
                                    retries=2)
        positions = data.get("open_margin_positions", [])
        if instrument_id:
            positions = [p for p in positions if p["instrument_id"] == instrument_id]
        return positions

    async def get_closed_positions(
        self,
        instrument_id: str | None = None,
        limit: int = 100,
        offset: int = 0,
    ) -> list[dict]:
        """Positions clôturées sur Ouinex (les plus récentes d'abord, via updated_at)."""
        data      = await self._gql(MARGIN_GQL, _CLOSED_POSITIONS,
                                    {"pager": {"limit": limit, "offset": offset}},
                                    retries=2)
        positions = data.get("closed_margin_positions", [])
        if instrument_id:
            positions = [p for p in positions if p["instrument_id"] == instrument_id]
        return positions

    async def get_open_orders(self, instrument_id: str | None = None) -> list[dict]:
        """Ordres en attente (non encore filled). Vide si tous les ordres sont au marché."""
        data   = await self._gql(MARGIN_GQL, _OPEN_ORDERS,
                                 {"pager": {"limit": 100, "offset": 0}},
                                 retries=2)
        orders = data.get("open_margin_orders", [])
        if instrument_id:
            orders = [o for o in orders if o["instrument_id"] == instrument_id]
        return orders

    # ── Ordres ─────────────────────────────────────────────────────────────────

    async def place_order(
        self,
        instrument_id: str,
        side: str,
        quantity: float,
        stop_loss:   float | None = None,
        take_profit: float | None = None,
        leverage: int = 1,
        order_type: str = "market",
        price: float | None = None,
    ) -> str:
        # Arrondi quantity au step_size de l'instrument (fix bug GBPJPY 2026-05-12 :
        # forex requiert quantity multiple de 1000, indices multiple de 0.01).
        # Round-down pour ne jamais dépasser le sizing initial du RiskManager.
        # Si après arrondi quantity < min_quantity → lève une RuntimeError explicite
        # plutôt que de laisser passer un trade trop petit qui sera rejeté Ouinex.
        try:
            specs = await self.get_instrument_specs(instrument_id)
        except Exception as e:
            logger.warning(f"step_size lookup échec pour {instrument_id} : {e} — sans arrondi")
            specs = {}
        step = float(specs.get("step_size") or 0.0)
        min_qty = float(specs.get("min_quantity") or 0.0)
        if step > 0:
            import math
            qty_orig = quantity
            quantity = math.floor(quantity / step) * step
            # Précision flottante : recalibrer le nombre de décimales sur step.
            if step >= 1:
                quantity = round(quantity)
            else:
                decimals = max(0, -int(math.floor(math.log10(step))))
                quantity = round(quantity, decimals)
            if abs(quantity - qty_orig) > 1e-9:
                logger.info(f"[{instrument_id}] quantity {qty_orig} → {quantity} (step={step})")
            if quantity < min_qty:
                raise RuntimeError(
                    f"Quantity {quantity} < min {min_qty} pour {instrument_id} "
                    f"(qty initial {qty_orig}, step {step}). "
                    f"Sizing inadapté pour ce type d'instrument."
                )

        variables: dict = {
            "quantity":      quantity,
            "instrument_id": instrument_id,
            "leverage":      leverage,
            "side":          side.lower(),
            "type":          order_type.lower(),
        }
        if price       is not None: variables["price"]       = price
        if stop_loss   is not None: variables["stop_loss"]   = stop_loss
        if take_profit is not None: variables["take_profit"] = take_profit

        data     = await self._gql(MARGIN_GQL, _CREATE_ORDER, variables)
        order_id = data["create_margin_order"]["margin_order_id"]
        logger.info(f"Ordre créé {order_id} | {side.upper()} {quantity} {instrument_id} "
                    f"SL={stop_loss} TP={take_profit} lev={leverage}x")
        # Invalidation : un nouvel ordre change le collateral bloqué, le free_balance
        # cached n'est plus fiable pour sizer un trade suivant dans les 30s.
        self._balance_data_cache = (None, 0.0)

        # Vérification leverage post-placement : Ouinex peut silencieusement
        # downgrader le levier (incident 2026-06-03 OC #54 FRA40 lev=20→1 → over-
        # margin → auto-liquidation 19h plus tard). On query la position résultante
        # et on ferme + alerte si mismatch. Limité aux market orders : un limit non
        # rempli n'a pas encore de position à vérifier.
        if order_type.lower() == "market" and leverage > 1:
            await self._verify_leverage_or_close(
                instrument_id=instrument_id,
                side=side,
                quantity=quantity,
                requested_lev=leverage,
            )

        return order_id

    async def _verify_leverage_or_close(
        self,
        instrument_id: str,
        side:          str,
        quantity:      float,
        requested_lev: int,
    ) -> None:
        """Confirme que la position vient d'être créée au levier demandé.

        Si mismatch détecté → ferme immédiatement la position et envoie un email
        d'alerte critique. Raise RuntimeError pour que l'appelant (OC watcher,
        IVT executor, etc.) marque le trade en échec.

        Tolère 3 polls de 1s pour absorber la latence de propagation broker.
        """
        target = None
        for _ in range(3):
            await asyncio.sleep(1.0)
            try:
                positions = await self.get_open_positions(instrument_id=instrument_id)
            except Exception as e:
                logger.warning(f"[leverage-check] get_open_positions échec : {e}")
                continue
            target = next(
                (p for p in positions
                 if p.get("instrument_id") == instrument_id
                 and (p.get("side") or "").lower() == side.lower()
                 and abs(float(p.get("amount") or 0) - quantity) < 1e-6),
                None,
            )
            if target is not None:
                break
        if target is None:
            # Position pas encore visible (latence ou netting qui a réduit une
            # position opposée existante au lieu d'ouvrir). On loggue sans bloquer.
            logger.warning(
                f"[leverage-check] {instrument_id} {side} qty={quantity} : "
                f"position introuvable après order — skip vérif (latence broker "
                f"ou netting reduction)."
            )
            return

        actual_lev = int(target.get("leverage") or 1)
        if actual_lev == requested_lev:
            return

        # Mismatch — fermer + alerter
        mpid       = target.get("margin_position_id")
        entry_px   = float(target.get("entry_price") or 0)
        logger.critical(
            f"[LEVERAGE DOWNGRADE] {instrument_id} {side} qty={quantity} : "
            f"demandé lev={requested_lev}x, broker assigné lev={actual_lev}x. "
            f"Fermeture immédiate de {mpid} pour éviter over-margin."
        )

        closed = False
        close_err = ""
        try:
            closed = await self.close_margin_position(mpid)
            if closed:
                logger.info(f"[LEVERAGE DOWNGRADE] Position {mpid} fermée pour sécurité")
            else:
                close_err = "close_margin_position a retourné False"
        except Exception as e:
            close_err = str(e)
            logger.exception(f"[LEVERAGE DOWNGRADE] Échec close {mpid} : {e}")

        # Email d'alerte (best-effort, ne pas bloquer le raise)
        try:
            from alerts.emailer import send_leverage_downgrade_alert
            send_leverage_downgrade_alert(
                instrument=instrument_id,
                side=side,
                quantity=quantity,
                requested_lev=requested_lev,
                actual_lev=actual_lev,
                entry_price=entry_px,
                position_id=mpid or "?",
                closed=closed,
                close_error=close_err,
            )
        except Exception as e:
            logger.warning(f"[LEVERAGE DOWNGRADE] Email alert échec : {e}")

        raise RuntimeError(
            f"Leverage downgrade {instrument_id} {side} : "
            f"requested={requested_lev}x got={actual_lev}x — "
            f"position {mpid} fermée={closed}"
        )

    async def cancel_order(self, margin_order_id: str) -> None:
        await self._gql(MARGIN_GQL, _CANCEL_ORDER, {"margin_order_id": margin_order_id})
        logger.info(f"Ordre annulé : {margin_order_id}")

    async def close_position(self, instrument_id: str, quantity: float, leverage: int = 1) -> str:
        """Ferme une position en plaçant un ordre SELL market de même quantité.

        ⚠️ En mode netting Ouinex, cette méthode est INCORRECTE pour fermer une
        BUY (un SELL ajouterait/réduirait au lieu de fermer). Utiliser
        `close_margin_position(margin_position_id)` à la place.
        """
        return await self.place_order(instrument_id, "sell", quantity, leverage=leverage)

    async def close_margin_position(
        self,
        margin_position_id: str,
        amount: float | None = None,
        percentage: float | None = None,
        wallet_id: str = "MAIN",
    ) -> bool:
        """Ferme une position margin via mutation dédiée.

        Modes (en mode netting Ouinex, capturés via HAR de l'UI Ouinex 2026-05-11) :
          - `amount=None, percentage=None` → full close : on récupère l'amount réel
            via `open_margin_positions` puis on l'envoie explicitement (sans amount,
            l'API renvoie `Quantity must be a multiple of 0.01` car l'amount interne
            a parfois plus de décimales que le step_size).
          - `amount=0.01`                  → partial close de 0.01 lot
          - `percentage=33`                → partial close 33% de la position

        Méthode propre (vs ancien `close_position` qui placait un ordre opposé buggé
        pour les SELL). Fonctionne peu importe le side. Retourne True si succès.
        """
        if amount is None and percentage is None:
            positions = await self.get_open_positions()
            target = next(
                (p for p in positions if p.get("margin_position_id") == margin_position_id),
                None,
            )
            if target is None:
                raise RuntimeError(f"Position {margin_position_id} introuvable pour full close")
            amount = float(target.get("amount") or 0)
            if amount <= 0:
                raise RuntimeError(f"Position {margin_position_id} amount={amount} invalide")

        q = """mutation ($margin_position_id: String!, $percentage: Percentage, $amount: Float, $wallet_id: String!) {
          close_margin_position(margin_position_id: $margin_position_id, percentage: $percentage, amount: $amount, wallet_id: $wallet_id)
        }"""
        variables = {
            "margin_position_id": margin_position_id,
            "amount":     amount,
            "percentage": percentage,
            "wallet_id":  wallet_id,
        }
        data = await self._gql(MARGIN_GQL, q, variables)
        ok = bool(data.get("close_margin_position"))
        mode = f"amount={amount}" if amount else f"percentage={percentage}" if percentage else "full"
        logger.info(f"Position {margin_position_id} fermée ({mode}) : {ok}")
        # Une fermeture libère du collateral → cache balance obsolète.
        if ok:
            self._balance_data_cache = (None, 0.0)
        return ok

    async def update_position(
        self,
        margin_position_id: str,
        stop_loss:   float | None = None,
        take_profit: float | None = None,
        leverage: int | None = None,
    ) -> dict:
        """Update SL/TP/leverage d'une position margin.

        `leverage` est désormais requis (pas de default=1 — incident 2026-06-03 :
        un caller oubliant le paramètre downgradait silencieusement le levier à 1).

        Après la mutation, vérifie que Ouinex n'a pas downgradé le levier
        à notre insu (bug Ouinex reproductible 2026-06-03 sur NAS100 demo :
        SL→BE → leverage 20→1 silencieux → over-margin → liquidation). Si
        downgrade détecté, ferme la position + envoie une alerte critique.
        """
        if leverage is None or int(leverage) < 1:
            raise ValueError(
                f"update_position requiert un leverage explicite ≥1 (reçu {leverage}). "
                f"Default supprimé pour éviter downgrade silencieux."
            )
        requested_lev = int(leverage)
        data = await self._gql(MARGIN_GQL, _UPDATE_POSITION, {
            "margin_position_id": margin_position_id,
            "leverage":           requested_lev,
            "stop_loss":          stop_loss,
            "take_profit":        take_profit,
        })
        logger.info(
            f"Position {margin_position_id} mise à jour : SL={stop_loss} "
            f"TP={take_profit} lev={requested_lev}x"
        )

        # Vérif post-update : Ouinex peut downgrader silencieusement le levier
        # même quand on envoie la bonne valeur (cas constaté : SL→BE sur NAS100
        # demo 2026-06-03 → lev 20→1 sans erreur GraphQL). Si downgrade détecté,
        # ferme immédiatement la position pour éviter une over-margin invisible.
        try:
            await asyncio.sleep(0.5)
            positions = await self.get_open_positions()
            target = next(
                (p for p in positions if p.get("margin_position_id") == margin_position_id),
                None,
            )
            if target is None:
                # Position déjà fermée par le SL touché juste après l'update —
                # rien à faire ici (le code appelant verra la disparition).
                logger.info(
                    f"[leverage-check post-update] {margin_position_id} : "
                    f"position introuvable post-update (SL touché ?) — skip vérif"
                )
            else:
                actual_lev = int(target.get("leverage") or 0)
                if actual_lev and actual_lev != requested_lev:
                    instrument_id = target.get("instrument_id") or "?"
                    side = (target.get("side") or "?").lower()
                    qty = float(target.get("amount") or 0)
                    entry_px = float(target.get("entry_price") or 0)
                    logger.critical(
                        f"[LEVERAGE DOWNGRADE post-update] {instrument_id} {side} "
                        f"qty={qty} : update_position avec lev={requested_lev}x → "
                        f"position broker en lev={actual_lev}x. Fermeture immédiate "
                        f"de {margin_position_id} pour éviter over-margin/liquidation."
                    )
                    closed = False
                    close_err = ""
                    try:
                        closed = await self.close_margin_position(margin_position_id)
                    except Exception as e:
                        close_err = str(e)
                        logger.exception(
                            f"[LEVERAGE DOWNGRADE post-update] Échec close "
                            f"{margin_position_id} : {e}"
                        )
                    try:
                        from alerts.emailer import send_leverage_downgrade_alert
                        send_leverage_downgrade_alert(
                            instrument=instrument_id,
                            side=side,
                            quantity=qty,
                            requested_lev=requested_lev,
                            actual_lev=actual_lev,
                            entry_price=entry_px,
                            position_id=margin_position_id,
                            closed=closed,
                            close_error=close_err,
                        )
                    except Exception as e:
                        logger.warning(
                            f"[LEVERAGE DOWNGRADE post-update] Email alert échec : {e}"
                        )
                    raise RuntimeError(
                        f"Leverage downgrade post-update {instrument_id} {side} : "
                        f"requested={requested_lev}x got={actual_lev}x — "
                        f"position fermée (closed={closed})."
                    )
        except RuntimeError:
            raise
        except Exception as e:
            logger.warning(f"[leverage-check post-update] vérif échouée : {e}")

        return data.get("update_open_margin_position", {})
