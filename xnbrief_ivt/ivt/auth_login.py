"""
Auto-login IVT via /api/auth/local — JWT obtenu depuis IVT_EMAIL/IVT_PASSWORD,
caché en mémoire et invalidé/renouvelé sur 401.

Évite la dépendance à un IVT_AUTH_TOKEN statique qui expire (Strapi JWT ≈ 30j).
"""
import os
import time
import asyncio
from typing import Optional

import httpx
from dotenv import load_dotenv
from loguru import logger

# .env local (xnbrief) puis .env racine XnTrader (où vivent IVT_EMAIL/PASSWORD)
load_dotenv()
load_dotenv(dotenv_path=str(__import__("pathlib").Path(__file__).resolve().parents[2] / ".env"), override=False)

_LOGIN_URL = "https://ivtadmin.interactivtrading.com/api/auth/local"
_TOKEN_TTL = 6 * 3600           # re-login préventif toutes les 6h

_token: Optional[str] = None
_obtained_at: float = 0.0
_lock = asyncio.Lock()


async def get_token(force: bool = False) -> str:
    """Retourne un JWT valide, login si pas en cache ou si TTL dépassé."""
    global _token, _obtained_at
    async with _lock:
        if _token and not force and (time.time() - _obtained_at) < _TOKEN_TTL:
            return _token

        email = os.getenv("IVT_EMAIL", "").strip("'\"")
        pwd   = os.getenv("IVT_PASSWORD", "").strip("'\"")
        if not email or not pwd:
            raise RuntimeError(
                "IVT_EMAIL / IVT_PASSWORD manquants — voir .env racine"
            )

        async with httpx.AsyncClient(timeout=15) as c:
            r = await c.post(_LOGIN_URL, json={"identifier": email, "password": pwd})
        if r.status_code != 200:
            raise RuntimeError(f"Login IVT échec HTTP {r.status_code} : {r.text[:200]}")
        jwt = r.json().get("jwt")
        if not jwt:
            raise RuntimeError("Login IVT : pas de jwt dans la réponse")

        _token = jwt
        _obtained_at = time.time()
        logger.info(f"Token IVT renouvelé ({len(jwt)} chars)")
        return jwt


def invalidate() -> None:
    """Force un re-login au prochain get_token()."""
    global _token
    _token = None


async def auth_headers() -> dict:
    """Headers prêts pour l'API IVT (Bearer token frais)."""
    return {"Accept": "application/json",
            "Authorization": f"Bearer {await get_token()}"}


async def authed_get(client: httpx.AsyncClient, url: str, **kwargs) -> httpx.Response:
    """GET IVT avec retry-on-401 (token expiré → re-login → retry une fois)."""
    headers = kwargs.pop("headers", None) or {}
    h = await auth_headers()
    h.update(headers)
    r = await client.get(url, headers=h, **kwargs)
    if r.status_code == 401:
        logger.warning(f"401 sur {url} — invalidate + retry")
        invalidate()
        h = await auth_headers()
        h.update(headers)
        r = await client.get(url, headers=h, **kwargs)
    return r


if __name__ == "__main__":
    async def smoke():
        t = await get_token()
        print(f"jwt = {t[:25]}...{t[-10:]} ({len(t)} chars)")

    asyncio.run(smoke())
