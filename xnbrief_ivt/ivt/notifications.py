"""
Fetche les briefings publiés par les coaches IVT depuis 3 sources :
  - platform-replays  : vidéos briefing (Brief Pre-Market, Tour 360, etc.)
  - landing-articles  : articles texte (rapports, analyses écrites)
  - alerts/v2         : alertes texte des coaches (Xavier, Benj, etc.)
                        filtrées sur order="_" + enter=0 + contenu substantiel
"""

import os
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Optional
import httpx
from loguru import logger
from dotenv import load_dotenv

from .auth_login import authed_get

load_dotenv()

_IVT_ADMIN  = "https://ivtadmin.interactivtrading.com/api"
_IVT_API    = "https://api.interactivtrading.com"

# Coaches IVT connus pour l'extraction depuis titres/slugs
_KNOWN_COACHES = [
    "benj", "ludo", "rodolphe", "romain", "nico",
    "thomas", "alex", "axel", "xavier",
]

# Mots-clés pour les titres de replays/articles
_BRIEF_KEYWORDS = (
    "brief", "briefing", "pre-market", "premarket",
    "analyse", "morning", "tour 360", "360",
)

# Mots-clés pour les alertes coaches (champ `name` de l'alerte)
_ALERT_BRIEF_KEYWORDS = (
    "polarit", "plan du jour", "plan de", "brief", "briefing",
    "analyse", "point marché", "point du jour", "bilan", "outlook",
    "morning", "pre-market", "vue ", "setup", "macro",
)

# Mots-clés qui indiquent une gestion de trade (à exclure)
_ALERT_TRADE_KEYWORDS = (
    "tp1", "tp2", "sl", "stop", "be ", "break even",
    "clôtur", "ferme", "sortie", "pris", "atteint",
)


@dataclass
class BriefNotification:
    source_id:    str
    source_type:  str            # "replay" | "article" | "alert"
    title:        str
    coach:        str
    category:     str
    date:         str            # YYYY-MM-DD
    video_url:    Optional[str]
    raw_content:  str
    published_at: datetime
    # URLs des pièces jointes image (PNG/JPG) de l'alerte coach. Utilisé par
    # brief_analyzer pour activer le mode vision quand un coach poste un
    # plan en image (ex. Xavier 2026-06-01 "Plan Swing CAC" : 22 chars de
    # texte + 1 PNG de plan complet — le pipeline texte le rejette comme
    # "trop court", la vision permet d'extraire les niveaux du graphique).
    image_urls:   list[str] = field(default_factory=list)


def _extract_coach(title: str, slug: str = "", image_name: str = "") -> str:
    text = f"{title} {slug} {image_name}".lower()
    for coach in _KNOWN_COACHES:
        if coach in text:
            return coach.capitalize()
    return "IVT"


def _is_brief(title: str) -> bool:
    t = title.lower()
    return any(kw in t for kw in _BRIEF_KEYWORDS)


def _is_alert_brief(name: str, content: str, coach: str = "") -> bool:
    """Détermine si une alerte coach est un briefing (pas une gestion de trade)."""
    name_low = (name or "").lower()
    cont_low = (content or "").lower()
    # Exclut les alertes de gestion de trade
    if any(kw in name_low for kw in _ALERT_TRADE_KEYWORDS):
        return False
    # Coach whitelisté → on garde même sans keyword/contenu (cas Rodolphe :
    # titres "INDICES !!!" + contenu vidéo de quelques chars). Le
    # brief_analyzer Claude filtre derrière sur le contenu réel (transcript).
    if coach and coach.lower() in _KNOWN_COACHES:
        return True
    # Sinon : keyword briefing dans le nom OU contenu substantiel
    has_brief_kw = any(kw in name_low for kw in _ALERT_BRIEF_KEYWORDS)
    has_content  = len(content.strip()) > 80
    return has_brief_kw or has_content


def _parse_date(raw: str) -> str:
    try:
        return raw[:10]
    except Exception:
        return datetime.now(timezone.utc).strftime("%Y-%m-%d")


def _parse_published(raw: str) -> datetime:
    try:
        return datetime.fromisoformat(raw.replace("Z", "+00:00"))
    except Exception:
        return datetime.now(timezone.utc)


# ── Sources ────────────────────────────────────────────────────────────────────

async def fetch_replays(client: httpx.AsyncClient, limit: int = 50) -> list[BriefNotification]:
    """Vidéos briefing (platform-replays)."""
    try:
        r = await authed_get(
            client,
            f"{_IVT_ADMIN}/platform-replays",
            params={"sort": "date:desc", "pagination[limit]": limit},
            timeout=15,
        )
        r.raise_for_status()
        items = r.json().get("data", [])
    except Exception as e:
        logger.error(f"Erreur fetch platform-replays : {e}")
        return []

    result = []
    for item in items:
        attr  = item.get("attributes", {})
        title = attr.get("title", "")
        if not _is_brief(title):
            continue

        category = ""
        cat_data = attr.get("category", {})
        if isinstance(cat_data, dict) and cat_data.get("data"):
            category = (cat_data["data"].get("attributes") or {}).get("name", "")

        picture_name = ""
        pic = attr.get("picture", {})
        if isinstance(pic, dict) and pic.get("data"):
            picture_name = (pic["data"].get("attributes") or {}).get("name", "")

        slug  = attr.get("slug", "")
        coach = _extract_coach(title, slug, picture_name)

        result.append(BriefNotification(
            source_id    = f"replay:{item['id']}",
            source_type  = "replay",
            title        = title,
            coach        = coach,
            category     = category or "Général",
            date         = _parse_date(attr.get("date", "")),
            video_url    = attr.get("videoUrl"),
            raw_content  = attr.get("description") or "",
            published_at = _parse_published(attr.get("publishedAt", "")),
        ))
    return result


async def fetch_articles(client: httpx.AsyncClient, limit: int = 20) -> list[BriefNotification]:
    """Articles texte (landing-articles)."""
    try:
        r = await authed_get(
            client,
            f"{_IVT_ADMIN}/landing-articles",
            params={"sort": "date:desc", "pagination[limit]": limit},
            timeout=15,
        )
        r.raise_for_status()
        items = r.json().get("data", [])
    except Exception as e:
        logger.error(f"Erreur fetch landing-articles : {e}")
        return []

    result = []
    for item in items:
        attr  = item.get("attributes", {})
        title = attr.get("title", "")
        if not _is_brief(title):
            continue

        content = attr.get("content") or attr.get("contenu") or ""
        result.append(BriefNotification(
            source_id    = f"article:{item['id']}",
            source_type  = "article",
            title        = title,
            coach        = _extract_coach(title),
            category     = "Général",
            date         = _parse_date(attr.get("date", "")),
            video_url    = None,
            raw_content  = content,
            published_at = _parse_published(attr.get("publishedAt", "")),
        ))
    return result


async def fetch_coach_alerts(client: httpx.AsyncClient, limit: int = 50) -> list[BriefNotification]:
    """
    Alertes texte des coaches (Xavier, Benj, etc.) depuis /alerts/v2.
    Filtre : order="_" + enter=0 + contenu substantiel = briefing, pas un trade.
    """
    try:
        r = await authed_get(client, f"{_IVT_API}/alerts/v2", timeout=15)
        r.raise_for_status()
        alerts = r.json().get("alerts", [])
    except Exception as e:
        logger.error(f"Erreur fetch alerts/v2 : {e}")
        return []

    result = []
    seen_ids: set[str] = set()

    for alert in alerts:
        alert_id = alert.get("_id", "")
        if alert_id in seen_ids:
            continue
        seen_ids.add(alert_id)

        trade   = alert.get("trade") or {}
        order   = trade.get("order", "_")
        enter   = float(trade.get("enter") or 0)
        content = alert.get("content") or ""
        name    = trade.get("name") or ""
        user    = alert.get("user") or {}
        coach   = user.get("username", "IVT")

        # Pièces jointes :
        #   - video  → yt-dlp + Whisper (Rodolphe poste souvent un .m3u8 CloudFront)
        #   - image  → brief_analyzer en mode vision (Xavier poste parfois son plan
        #              en PNG/JPG avec quasi pas de texte). On collecte les URLs ;
        #              le téléchargement est fait paresseusement à l'analyse.
        video_url = None
        image_urls: list[str] = []
        for att in (alert.get("attachments") or []):
            atype = att.get("attachmentType")
            url = att.get("resourceUrl")
            if not url:
                continue
            if atype == "video" and video_url is None:
                video_url = url
            elif atype == "image":
                image_urls.append(url)

        # Garde les briefings (sans prix d'entrée). Un order BUY/SELL sans
        # enter > 0 reste un brief avec biais directionnel (cas Rodolphe :
        # "Hyper Important pour commencer !" tagué BUY mais sans niveau).
        # Le copytrader_ivt n'exécute que si enter > 0, donc pas de doublon.
        if enter > 0:
            continue
        if order not in ("_", "", None, "BUY", "SELL"):
            continue

        # Filtre briefing vs gestion de trade
        if not _is_alert_brief(name, content, coach):
            continue

        try:
            pub_at = datetime.fromisoformat(alert.get("date", "").replace("Z", "+00:00"))
        except Exception:
            pub_at = datetime.now(timezone.utc)

        date_str = pub_at.strftime("%Y-%m-%d")
        title    = name or f"Analyse {coach} {date_str}"

        # Catégorie déduite du contenu
        cat = "Indices"
        if any(k in (name + content).upper() for k in ("BTC", "ETH", "CRYPTO")):
            cat = "Crypto"

        result.append(BriefNotification(
            source_id    = f"alert:{alert_id}",
            source_type  = "alert",
            title        = title,
            coach        = coach,
            category     = cat,
            date         = date_str,
            video_url    = video_url,
            raw_content  = content,
            published_at = pub_at,
            image_urls   = image_urls,
        ))

    return result


# ── Agrégateur ─────────────────────────────────────────────────────────────────

async def fetch_all_briefs(limit: int = 50) -> list[BriefNotification]:
    """Agrège les 3 sources, déduplique, trie par date décroissante."""
    import asyncio
    async with httpx.AsyncClient() as client:
        replays, articles, coach_alerts = await asyncio.gather(
            fetch_replays(client, limit),
            fetch_articles(client, limit),
            fetch_coach_alerts(client, limit),
        )

    all_briefs = replays + articles + coach_alerts
    all_briefs.sort(key=lambda b: b.published_at, reverse=True)
    logger.info(
        f"Briefings trouvés : {len(replays)} replays + "
        f"{len(articles)} articles + {len(coach_alerts)} alertes coaches"
    )
    return all_briefs
