"""
Script ponctuel : traite les briefings des N derniers jours et les insère en DB.
Usage : PYTHONPATH=. python process_recent.py [days=3]
"""
import asyncio
import sys
from datetime import date, timedelta
from html.parser import HTMLParser
from dotenv import load_dotenv

load_dotenv(dotenv_path=".env")

from ivt.notifications import fetch_all_briefs
from ivt.video import extract_transcript
from ai.brief_analyzer import analyze
from journal.brief_db import already_processed, save_brief
from loguru import logger


class _Stripper(HTMLParser):
    def __init__(self):
        super().__init__()
        self._parts: list[str] = []

    def handle_data(self, data: str):
        self._parts.append(data)

    def text(self) -> str:
        return " ".join(p.strip() for p in self._parts if p.strip())


async def run(days: int = 3):
    cutoff = (date.today() - timedelta(days=days)).isoformat()
    logger.info(f"Traitement briefings depuis {cutoff} ({days} jours)")

    briefs = await fetch_all_briefs(limit=100)
    targets = [b for b in briefs if b.date >= cutoff]
    logger.info(f"{len(targets)} briefing(s) à traiter")

    processed = 0
    for b in targets:
        if already_processed(b.source_id):
            logger.debug(f"[SKIP] {b.date} {b.title}")
            continue

        logger.info(f"[START] {b.date} | {b.coach} | {b.title}")

        # Extraction transcript vidéo
        transcript = ""
        if b.video_url:
            logger.info(f"  extraction vidéo : {b.video_url[:60]}…")
            transcript = await asyncio.get_event_loop().run_in_executor(
                None, extract_transcript, b.video_url
            )
            logger.info(f"  transcript : {len(transcript)} chars")

        # Texte brut (HTML nettoyé)
        stripper = _Stripper()
        stripper.feed(b.raw_content or "")
        raw_text = stripper.text()

        content = transcript or raw_text or b.title

        # Analyse Claude
        logger.info("  analyse Claude…")
        analysis = await analyze(b.title, b.coach, b.date, b.category, content)
        logger.info(f"  bias={analysis.bias} | summary={analysis.summary[:80]}")

        save_brief(
            source_id       = b.source_id,
            source_type     = b.source_type,
            title           = b.title,
            coach           = b.coach,
            category        = b.category,
            date            = b.date,
            video_url       = b.video_url,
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
        )
        logger.success(f"  ✓ {b.title} sauvegardé")
        processed += 1
        await asyncio.sleep(1)  # évite de spammer Claude

    logger.info(f"Terminé — {processed} briefing(s) traité(s)")


if __name__ == "__main__":
    days = int(sys.argv[1]) if len(sys.argv) > 1 else 3
    asyncio.run(run(days))
