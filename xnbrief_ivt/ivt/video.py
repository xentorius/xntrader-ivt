"""
Extraction du contenu d'une vidéo briefing IVT (SproutVideo).

Stratégie :
  1. yt-dlp (API Python) : tente d'extraire sous-titres automatiques (VTT/SRT)
  2. Whisper             : si pas de sous-titres, télécharge l'audio et transcrit
  3. Fallback            : retourne chaîne vide si toutes les tentatives échouent
"""

import os
import re
import tempfile
from pathlib import Path
from loguru import logger

_WHISPER_MODEL = os.getenv("WHISPER_MODEL", "small")
_WHISPER_LANG  = os.getenv("WHISPER_LANG", "fr")


def _clean_vtt(vtt_text: str) -> str:
    lines  = vtt_text.splitlines()
    seen   = set()
    result = []
    for line in lines:
        line = line.strip()
        if not line or line.startswith("WEBVTT") or re.match(r"^\d+$", line):
            continue
        if re.match(r"[\d:.,\s]+ --> [\d:.,\s]+", line):
            continue
        if line not in seen:
            seen.add(line)
            result.append(line)
    return " ".join(result)


def extract_transcript(video_url: str) -> str:
    """Extrait la transcription d'une vidéo SproutVideo. Retourne '' si échec."""
    if not video_url:
        return ""

    with tempfile.TemporaryDirectory() as tmp:
        tmp_path = Path(tmp)

        transcript = _try_subtitles(video_url, tmp_path)
        if transcript:
            logger.info(f"Transcription via sous-titres ({len(transcript)} chars)")
            return transcript

        transcript = _try_whisper(video_url, tmp_path)
        if transcript:
            logger.info(f"Transcription via Whisper ({len(transcript)} chars)")
            return transcript

    logger.warning(f"Transcription impossible pour {video_url[:80]}")
    return ""


def _try_subtitles(video_url: str, tmp: Path) -> str:
    """Extrait les sous-titres via l'API Python yt-dlp."""
    try:
        import yt_dlp  # type: ignore

        opts = {
            "writesubtitles":    True,
            "writeautomaticsub": True,
            "subtitleslangs":    ["fr", "fr-FR", "en", "en-US"],
            "skip_download":     True,
            "no_playlist":       True,
            "outtmpl":           str(tmp / "sub.%(ext)s"),
            "quiet":             True,
            "no_warnings":       True,
            "noprogress":        True,
        }
        with yt_dlp.YoutubeDL(opts) as ydl:
            ydl.download([video_url])

        for vtt_file in tmp.glob("*.vtt"):
            text    = vtt_file.read_text(encoding="utf-8", errors="ignore")
            cleaned = _clean_vtt(text)
            if len(cleaned) > 100:
                return cleaned

    except ImportError:
        logger.debug("yt-dlp non disponible")
    except Exception as e:
        logger.debug(f"yt-dlp subtitles : {e}")
    return ""


def _try_whisper(video_url: str, tmp: Path) -> str:
    """Télécharge l'audio via yt-dlp Python et transcrit avec Whisper."""
    audio_out = tmp / "audio"

    try:
        import yt_dlp  # type: ignore

        opts = {
            "format":     "bestaudio/best",
            "outtmpl":    str(audio_out) + ".%(ext)s",
            "no_playlist": True,
            "quiet":      True,
            "no_warnings": True,
            "noprogress":  True,
            "postprocessors": [{
                "key":            "FFmpegExtractAudio",
                "preferredcodec": "wav",
            }],
        }
        with yt_dlp.YoutubeDL(opts) as ydl:
            ydl.download([video_url])

    except ImportError:
        logger.debug("yt-dlp non disponible")
        return ""
    except Exception as e:
        logger.debug(f"yt-dlp audio : {e}")
        return ""

    # Cherche le fichier audio produit
    audio_files = list(tmp.glob("audio.*"))
    if not audio_files:
        logger.debug("yt-dlp n'a produit aucun fichier audio")
        return ""
    audio_path = audio_files[0]

    try:
        import whisper  # type: ignore
        logger.info(f"Whisper '{_WHISPER_MODEL}' sur {audio_path.name} ({audio_path.stat().st_size//1024} Ko)…")
        model  = whisper.load_model(_WHISPER_MODEL)
        result = model.transcribe(str(audio_path), language=_WHISPER_LANG, fp16=False, verbose=False)
        return result.get("text", "").strip()
    except ImportError:
        logger.warning("openai-whisper non installé — pip install openai-whisper")
    except Exception as e:
        logger.error(f"Whisper : {e}")

    return ""
