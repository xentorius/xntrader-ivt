"""
XnBrief IVT — Agrégateur de briefings coaches IVT.

Cycle :
  1. Polling platform-replays + landing-articles toutes les N minutes
  2. Pour chaque nouveau briefing (non encore traité) :
     a. Vidéo → extraction transcript (yt-dlp + Whisper)
     b. Texte  → nettoyage HTML
     c. Claude → résumé + biais + niveaux + scénarios
  3. Sauvegarde en SQLite (briefs.db)
"""

import asyncio
import os
from datetime import datetime, timezone
from html.parser import HTMLParser
from typing import Optional
from loguru import logger
from dotenv import load_dotenv

from ivt.notifications import fetch_all_briefs, BriefNotification
from ivt.video import extract_transcript
from ai.brief_analyzer import analyze
from journal.brief_db import already_processed, save_brief

load_dotenv()

POLL_INTERVAL  = int(os.getenv("BRIEF_POLL_MINUTES", "15")) * 60
LOOKBACK_DAYS  = int(os.getenv("BRIEF_LOOKBACK_DAYS", "3"))


# ── Utilitaires ────────────────────────────────────────────────────────────────

class _HTMLStripper(HTMLParser):
    def __init__(self):
        super().__init__()
        self._parts: list[str] = []
    def handle_data(self, data):
        self._parts.append(data)
    def get_text(self) -> str:
        return " ".join(p.strip() for p in self._parts if p.strip())


def _strip_html(html: str) -> str:
    if not html:
        return ""
    parser = _HTMLStripper()
    parser.feed(html)
    return parser.get_text()


async def _process_brief(brief: BriefNotification) -> bool:
    """Traite un briefing : extraction contenu + analyse IA + sauvegarde."""
    logger.info(f"Traitement : [{brief.coach}] {brief.title} ({brief.date})")

    # ── Contenu textuel ────────────────────────────────────────────────────────
    transcript = ""
    if brief.video_url:
        logger.info(f"  Extraction vidéo : {brief.video_url[:60]}…")
        transcript = await asyncio.get_event_loop().run_in_executor(
            None, extract_transcript, brief.video_url
        )
        if not transcript:
            # Whisper/yt-dlp ont échoué malgré video_url présent. Cas observé
            # 2026-06-02 : SproutVideo embed (videos.sproutvideo.com/embed/...)
            # rejette yt-dlp. Sur CloudFront m3u8 (Rodolphe/Xavier) le pipeline
            # marche à ~96%. Log WARNING pour détection rapide des nouveaux
            # patterns d'échec (SproutVideo DRM, audio-only attachments, etc.).
            host = brief.video_url.split("/")[2] if "//" in brief.video_url else "?"
            logger.warning(
                f"  Transcript échoué : [{brief.coach}] {brief.title[:60]} | "
                f"host={host} | url={brief.video_url[:80]}"
            )

    raw_text = _strip_html(brief.raw_content)
    content  = transcript or raw_text
    image_urls = getattr(brief, "image_urls", []) or []

    if not content and not image_urls:
        logger.warning(f"  Contenu vide — briefing ignoré : {brief.title}")
        # Marque le brief comme traité pour stopper la boucle de retry
        # (sinon yt-dlp re-tente toutes les 5 min en log DEBUG).
        try:
            save_brief(
                source_id=brief.source_id, source_type=brief.source_type,
                title=brief.title, coach=brief.coach, category=brief.category,
                date=brief.date, video_url=brief.video_url,
                raw_content="", transcript="",
                summary="(contenu indisponible — vidéo SproutVideo 403 ou raw vide)",
                bias={}, key_levels={}, scenario_main="", scenario_alt="",
                watchpoints=[], indices_covered=[], key_news=None,
                actionable_trade=None,
            )
        except Exception as e:
            logger.warning(f"  save_brief stub échec : {e}")
        return False

    # ── Analyse IA ─────────────────────────────────────────────────────────────
    analysis = await analyze(
        title      = brief.title,
        coach      = brief.coach,
        date       = brief.date,
        category   = brief.category,
        content    = content,
        image_urls = image_urls,
    )

    # ── Sauvegarde ─────────────────────────────────────────────────────────────
    save_brief(
        source_id       = brief.source_id,
        source_type     = brief.source_type,
        title           = brief.title,
        coach           = brief.coach,
        category        = brief.category,
        date            = brief.date,
        video_url       = brief.video_url,
        raw_content     = raw_text,
        transcript      = transcript,
        summary         = analysis.summary,
        bias            = analysis.bias,
        key_levels      = analysis.key_levels,
        scenario_main   = analysis.scenario_main,
        scenario_alt    = analysis.scenario_alt,
        watchpoints     = analysis.watchpoints,
        indices_covered = analysis.indices_covered,
        key_news        = analysis.key_news,
        actionable_trade = analysis.actionable_trade,
    )
    logger.success(f"  ✓ Briefing enregistré : {brief.title}")

    return True


async def _poll_once():
    """Un cycle de polling : fetch → filtre N derniers jours + nouveaux → traite."""
    from datetime import timedelta
    briefs = await fetch_all_briefs(limit=50)
    cutoff = datetime.now(timezone.utc) - timedelta(days=LOOKBACK_DAYS)
    briefs_recent = [b for b in briefs if b.published_at >= cutoff]
    skipped_old = len(briefs) - len(briefs_recent)
    if skipped_old:
        logger.debug(f"Filtre âge : {skipped_old} briefing(s) > {LOOKBACK_DAYS}j ignoré(s)")

    new_count = 0
    for brief in briefs_recent:
        if already_processed(brief.source_id):
            continue
        try:
            ok = await _process_brief(brief)
            if ok:
                new_count += 1
            await asyncio.sleep(2)  # Évite de spammer l'API Claude
        except Exception as e:
            logger.error(f"Erreur traitement {brief.source_id} : {e}")

    if new_count:
        logger.info(f"Cycle terminé : {new_count} nouveau(x) briefing(s) traité(s)")
    else:
        logger.debug("Aucun nouveau briefing")


async def _poll_loop():
    while True:
        try:
            await _poll_once()
        except Exception as e:
            logger.error(f"Erreur cycle polling briefings : {e}")
        await asyncio.sleep(POLL_INTERVAL)


async def _strategy_loop():
    """Synthèse hebdo : refresh chaque heure + email lundi 7h CET (idempotent)."""
    import sys
    sys.path.insert(0, str(__import__("pathlib").Path(__file__).resolve().parents[1]))
    from ai.strategy_synthesis import synthesize
    from zoneinfo import ZoneInfo
    try:
        from alerts.emailer import send_strategy_email
    except ImportError:
        send_strategy_email = None
        logger.warning("alerts.emailer non disponible — email stratégie désactivé")

    cet = ZoneInfo("Europe/Paris")
    last_email_date = None

    # Délai initial : laisse le poll initial se faire d'abord
    await asyncio.sleep(60)

    while True:
        try:
            data = await synthesize(lookback_days=LOOKBACK_DAYS)
            now_cet = datetime.now(cet)
            # Email lundi entre 7h-8h CET, une seule fois par jour
            if (send_strategy_email is not None
                and now_cet.weekday() == 0
                and now_cet.hour == 7
                and last_email_date != now_cet.date()):
                ok = await asyncio.get_event_loop().run_in_executor(
                    None, send_strategy_email, data
                )
                if ok:
                    last_email_date = now_cet.date()
                    logger.info("Email stratégie hebdo envoyé")
        except Exception as e:
            logger.error(f"Erreur cycle stratégie : {e}")
        await asyncio.sleep(3600)


async def _zone_watch_loop():
    """Surveille les zones touchées par le prix Ouinex et envoie des alertes mail + notif app."""
    if os.getenv("ZONE_WATCH_ENABLED", "true").lower() not in ("1", "true", "yes"):
        logger.info("[zone_watch] désactivé (ZONE_WATCH_ENABLED=false)")
        return
    import sys
    sys.path.insert(0, str(__import__("pathlib").Path(__file__).resolve().parents[1]))
    from ai.zone_watcher import check_once, advice, find_level_coach, CHECK_MINUTES
    from journal.notifications_db import ARENA_TICKERS
    try:
        from alerts.emailer import send_zone_alert_email
    except ImportError:
        send_zone_alert_email = None
        logger.warning("alerts.emailer non disponible — alertes zone désactivées")
        return

    # Délai initial : laisse le 1er strategy_loop populer le cache
    await asyncio.sleep(120)

    while True:
        try:
            touches = await check_once()
            for t in touches:
                emoji, text = advice(t.level.type, t.direction)
                logger.info(
                    f"[zone] {t.ticker} ({t.ouinex_ticker}) prix={t.price:g} "
                    f"touche {t.level.type} {t.level.value:g} — {t.direction}"
                )
                # Push Android désactivée pour les alertes niveaux (trop bruyant),
                # on garde uniquement l'email. Le coach est conservé pour
                # affichage dans le mail.
                is_arena = t.ouinex_ticker.upper() in ARENA_TICKERS
                coach    = find_level_coach(t.ticker, t.level.value) or "coach IVT"
                # Email — alerte niveau
                await asyncio.get_event_loop().run_in_executor(
                    None, send_zone_alert_email,
                    t.ticker, t.ouinex_ticker, t.price,
                    t.level.type, t.level.value, t.direction,
                    emoji, text, t.summary,
                    coach, is_arena,
                )
        except Exception as e:
            logger.error(f"Erreur zone_watch : {e}")
        await asyncio.sleep(CHECK_MINUTES * 60)


async def main():
    logger.info("=" * 50)
    logger.info("XnBrief IVT — Démarrage")
    logger.info(f"Polling briefings : {POLL_INTERVAL // 60} min | Lookback : {LOOKBACK_DAYS}j")
    logger.info("Synthèse hebdo : refresh 1h | Email lundi 7h CET")
    logger.info("Zone watch : check 2 min | tolerance 0.1% | dedup quotidien")
    logger.info("=" * 50)

    # systemd watchdog (cf WatchdogSec= du unit) : ready + ping toutes les 30s.
    from utils.sd_notify import ready as _sd_ready, watchdog_loop as _sd_watchdog_loop
    _sd_ready()

    await asyncio.gather(
        _poll_loop(),
        _strategy_loop(),
        _zone_watch_loop(),
        _sd_watchdog_loop(),
    )


if __name__ == "__main__":
    asyncio.run(main())
