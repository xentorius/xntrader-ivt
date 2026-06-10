"""
Re-traite les briefs récents (N derniers jours) avec le nouveau prompt assoupli.
Cible : extraire actionable_trade depuis briefs où direction+entry sont mentionnés
mais SL/TP étaient absents (rejetés par l'ancien validator strict).

Usage :
  PYTHONPATH=xnbrief_ivt .venv/bin/python xnbrief_ivt/reprocess_recent.py [--days 3] [--dry-run]
"""
import argparse
import asyncio
import json
import os
import sqlite3
import subprocess
import sys
from pathlib import Path

# Charger .env (mode 600 owner=deploy → dotenv direct si on est deploy,
# sinon fallback sudo)
def _load_env(path=str(__import__("pathlib").Path(__file__).resolve().parents[1] / ".env")):
    if os.access(path, os.R_OK):
        try:
            from dotenv import load_dotenv
            load_dotenv(path)
            return
        except Exception:
            pass
    try:
        out = subprocess.check_output(
            ["sudo", "-n", "cat", path],
            stderr=subprocess.DEVNULL, text=True, timeout=5)
        for line in out.splitlines():
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            k, _, v = line.partition("=")
            v = v.split("#", 1)[0].strip().strip('"').strip("'")
            os.environ.setdefault(k.strip(), v)
    except Exception as e:
        print(f"  ⚠ Impossible de charger .env : {e}")

_load_env()

ROOT = Path(__file__).resolve().parent
# IMPORTANT : ROOT en tête (xnbrief_ivt/ai/ doit shadower un éventuel ai/ racine).
# On n'insère pas le parent, sinon un ai/ racine serait trouvé en premier.
sys.path.insert(0, str(ROOT))
os.chdir(str(ROOT))

from loguru import logger  # noqa: E402
from ai.brief_analyzer import analyze  # noqa: E402


DB_PATH = ROOT / "journal" / "briefs.db"


async def reprocess(days: int, dry_run: bool):
    con = sqlite3.connect(str(DB_PATH))
    con.row_factory = sqlite3.Row
    rows = con.execute("""
        SELECT id, title, coach, date, category, raw_content, transcript, actionable_trade
        FROM briefs
        WHERE date >= date('now', ?)
        ORDER BY date DESC, id DESC
    """, (f"-{days} day",)).fetchall()
    print(f"  {len(rows)} briefs trouvés sur les {days} derniers jours")

    updated, added_actionable, skipped = 0, 0, 0

    for r in rows:
        title = r["title"] or ""
        coach = r["coach"] or ""
        # Privilégie le transcript (vidéo) sinon raw_content (article)
        content = (r["transcript"] or "").strip() or (r["raw_content"] or "").strip()
        if not content or len(content) < 50:
            skipped += 1
            continue

        # Compare avec l'existant
        existing_actionable = r["actionable_trade"]
        existing_had = existing_actionable not in (None, "", "null")

        try:
            analysis = await analyze(
                title=title, coach=coach,
                date=r["date"], category=r["category"] or "",
                content=content,
            )
        except Exception as e:
            print(f"    [#{r['id']}] {coach} {title[:50]!r} → ERREUR : {e}")
            skipped += 1
            continue

        new_at = analysis.actionable_trade
        new_has = new_at is not None

        if existing_had == new_has and existing_had is False:
            # Pas de changement (toujours null)
            continue

        if not existing_had and new_has:
            print(f"    [#{r['id']}] {coach:12s} {title[:55]:55s} → +actionable {new_at.get('direction')} {new_at.get('asset')} @ {new_at.get('entry_ref')}")
            added_actionable += 1
            if not dry_run:
                con.execute("UPDATE briefs SET actionable_trade=? WHERE id=?",
                            (json.dumps(new_at), r["id"]))
                con.commit()
                updated += 1
        elif existing_had and not new_has:
            print(f"    [#{r['id']}] {coach:12s} {title[:55]:55s} → -actionable (nouveau prompt l'écarte)")
        else:
            # Les deux ont un actionable — comparer si différent (peu probable)
            pass

    print()
    print(f"  Total : {len(rows)} traités, {added_actionable} nouveaux actionable_trade, "
          f"{updated} mises à jour DB, {skipped} skip")
    if dry_run:
        print("  (DRY RUN — aucune écriture DB)")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--days", type=int, default=3, help="Fenêtre jours (default 3)")
    ap.add_argument("--dry-run", action="store_true", help="Pas d'écriture DB")
    args = ap.parse_args()
    asyncio.run(reprocess(args.days, args.dry_run))


if __name__ == "__main__":
    main()
