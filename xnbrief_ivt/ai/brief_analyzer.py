"""
Analyse IA d'un briefing IVT — modèle configurable via env IVT_BRIEF_MODEL.

Modèles supportés (via shim ai.llm_client) :
  - claude-sonnet-4-6  (default historique, ~$3/M input)
  - gemini-2.5-flash   (recommandé, ~98% moins cher, qualité OK pour extraction JSON)
  - gemini-2.5-pro     (compromis qualité/prix)

Extrait :
  - Résumé concis (3-5 lignes)
  - Biais du jour par indice (HAUSSIER / BAISSIER / NEUTRE)
  - Niveaux clés (supports, résistances, zones d'intérêt)
  - Scénario principal + scénario alternatif
  - Points de vigilance (news, horaires importants)
"""

import json
import os
import re
import sys
from dataclasses import dataclass, field
from typing import Optional
import httpx
from loguru import logger

# Shim provider-agnostic (Claude / Gemini) — utils/ pour éviter le conflit de
# nom avec le package `ai/` local de xnbrief_ivt
sys.path.insert(0, str(__import__("pathlib").Path(__file__).resolve().parents[2]))
from utils.llm_client import generate as _llm_generate

_MODEL = os.getenv("IVT_BRIEF_MODEL", "gemini-2.5-flash")
# Vision : un coach peut poster son plan en image avec quasi pas de texte
# (ex. Xavier 2026-06-01 "Plan Swing CAC" : 22 chars + 1 PNG). On bascule le
# brief_analyzer en mode vision dans ce cas. Modèle par défaut = même que le
# brief texte (les deux Gemini 2.5 Flash/Pro et Claude 4.x supportent vision).
_VISION_MODEL = os.getenv("IVT_BRIEF_VISION_MODEL", _MODEL)
# Min chars du texte sous lequel on considère que le contenu utile est dans
# l'image. Le seuil legacy "trop court < 50" est conservé pour rejeter les
# briefs vides sans image.
_VISION_TEXT_FLOOR = 50

# Marqueurs de renvoi à l'image dans un brief : le coach annonce un trade dans
# le texte mais place ses niveaux (entry/SL/TP) sur le graphique joint.
# Cas 2026-06-07 brief #631 beman_ BTC/USDT : "tout est sur le graphe pour TP
# et SL" — texte 600 chars donc seuil _VISION_TEXT_FLOOR pas franchi → vision
# pas activée → actionable_trade=None → trade jamais pris.
# Avec ce regex, vision activée même sur texte long si renvoi explicite à l'image.
import re as _re_vision_kw
_VISION_KEYWORDS_RE = _re_vision_kw.compile(
    r"\b(?:tout\s+(?:est|reste)\s+sur\s+(?:le|mon|la)\s+(?:graph(?:e|ique)|chart|image)|"
    r"voir\s+(?:le|mon|ma|la)\s+(?:graph(?:e|ique)|chart|image)|"
    r"niveaux?\s+sur\s+(?:le|la|mon)\s+(?:graph(?:e|ique)|chart|image)|"
    r"(?:TP|SL|entr[ée]e)s?\s+sur\s+(?:le|mon|la|l['’])\s*(?:graph(?:e|ique)|chart|image)|"
    r"sur\s+(?:le|la)\s+(?:graph(?:e|ique)|chart|image)\s+(?:annot|joint|attach)|"
    r"graphique\s+(?:annot[ée]|joint|ci[- ]dessous))\b",
    _re_vision_kw.IGNORECASE,
)


def _text_refers_to_image(text: str) -> bool:
    """True si le texte renvoie explicitement aux niveaux sur l'image."""
    if not text:
        return False
    return bool(_VISION_KEYWORDS_RE.search(text))

_SYSTEM = """\
Tu es un analyste de trading expert spécialisé dans les indices boursiers européens et américains.
Tu analyses des briefings de coaches trading IVT (InteractivTrading) et en extrais les informations
structurées essentielles pour un trader intraday.

Indices couverts principalement : DAX, CAC40, SPX (S&P500), NAS (Nasdaq), DOW Jones, FTSE100.

Tu réponds UNIQUEMENT en JSON valide, sans markdown ni commentaire.\
"""

_PROMPT = """\
Analyse ce briefing de trading et extrais les informations clés en JSON strict.

Titre : {title}
Coach : {coach}
Date  : {date}
Catégorie : {category}

Contenu du briefing :
---
{content}
---

RÈGLES DE CLASSEMENT DES NIVEAUX (très important) :
  - Niveau précédé de 🟢 / "vert" / "favorable à l'achat" / "polarité haussière" / "support" → support[]
  - Niveau précédé de 🔴 / "rouge" / "favorable à la vente" / "polarité baissière" / "résistance" → resistance[]
  - Niveau cité sans aucune direction explicite (ni couleur ni mot-clé) → zones[]
  - Ne mets JAMAIS un niveau coloré 🟢/🔴 dans zones[]. Pas de doublons entre support/resistance/zones.

RÈGLES POUR `actionable_trade` (mis à jour 2026-05-11) :
  Détecte un trade exécutable dès que le brief annonce une prise de position
  avec un SENS et un POINT D'ENTRÉE. Les niveaux SL/TP sont OPTIONNELS — s'ils
  manquent, le système les calcule automatiquement (SL standard par ticker,
  TP1 dérivé du R:R). Retourne `actionable_trade: null` UNIQUEMENT si le brief
  est purement analytique sans intention de trade.

  - "direction" : "BUY" ou "SELL" (obligatoire)
  - "asset" : code court parmi DAX, CAC, SPX, NAS, DOW, FTSE, BTC, ETH,
              EURUSD, GBPUSD, USDJPY, USDCHF, AUDUSD, EURCAD, GBPJPY (obligatoire)
  - "entry_ref" : prix de référence du trade (obligatoire). Ordre de priorité :
        1. niveau de déclenchement explicite ("clôture sous X", "à X", etc.)
        2. niveau touché à l'instant du brief si annoncé (ex: "le DAX est sur X, on vend")
        3. null seulement si aucun chiffre ne peut servir de référence — dans ce cas
           retourne actionable_trade=null (trade non actionnable sans entry)
  - "sl" : niveau d'invalidation. OPTIONNEL — laisse null si non mentionné explicitement.
        Cohérence : pour BUY sl<entry, pour SELL sl>entry.
  - "tp1" / "tp2" / "tp3" : objectifs. TOUS OPTIONNELS — laisse null si non mentionné.
        Le système calculera TP1 = entry ± 2×|entry-SL| en fallback si SL existe,
        ou TP1 = entry ± 2×SL_default si SL absent.
  - "be" : prix qui déclenche le déplacement du SL vers l'entrée (Break Even).
        OPTIONNEL — laisse null si non mentionné. Méthode coach IVT classique
        « BE à X » : quand le prix touche X, le SL est remonté/baissé au prix
        d'entrée, le trade ne peut plus perdre. Distinct du SL→BE automatique
        après TP1 hit (lui géré par TP Manager). Reconnaissance :
        * « BE à 8165 », « BE 8165 », « Break-even 8165 »
        * « sécurise à 8165 », « SL→BE à 8165 », « j'amène SL à BE à 8165 »
        * Cohérence : pour SELL be<entry (prix descend), pour BUY be>entry.
        * NE PAS confondre avec TP1 : si le coach dit « TP1 8165 et passe en BE »
          alors tp1=8165 ET be=8165 (les deux). Si le coach dit « TP1 7990, BE
          à 8165 » alors tp1=7990 et be=8165 (BE distinct, plus proche).
  - "trigger_kind" : comment l'entrée est déclenchée. Choisis le plus précis
                     selon les mots du coach (NE PAS rabattre sur "limit" si
                     une HTF est mentionnée).
        * "market"           : entrée immédiate au prix actuel
        * "close_below_5m"   : clôture 5m STRICTEMENT < entry_ref (SELL)
        * "close_above_5m"   : clôture 5m STRICTEMENT > entry_ref (BUY)
        * "close_below_h1"   : VRAI breakout H1 baissier — bougie qui TOUCHE
                               entry_ref puis ferme sous (SELL)
        * "close_above_h1"   : breakout H1 haussier — touche entry_ref puis
                               ferme au-dessus (BUY)
        * "close_below_h4"   : breakout H4 baissier — touche + ferme sous (SELL)
        * "close_above_h4"   : breakout H4 haussier — touche + ferme au-dessus (BUY)
        * "limit"            : ordre limite, prix touche entry_ref (utiliser
                               UNIQUEMENT si aucune timeframe ni "clôture"
                               n'est mentionnée)
  Règles de mapping :
    - "Breakout baissier H4 sous X" / "cassure H4 < X" / "clôture 4h sous X"
      → trigger_kind="close_below_h4"
    - "Breakout haussier H4 au-dessus de X" / "cassure H4 > X"
      → trigger_kind="close_above_h4"
    - Idem H1 / "1h" / "UT 60m" → close_*_h1
    - "Clôture 5m" / "UT5m" / "cassure M5" → close_*_5m
    - "sous X à l'open" / "à X c'est la base" / "vente à X" (sans timeframe)
      → "limit" (si entry_ref ≠ marché courant) ou "market" (si "maintenant")
  Exemples valides :
    Benj : "Clôture UT5m sous 24760 → vente, SL 24805, TP1 24720"
         → {{"asset":"DAX","direction":"SELL","entry_ref":24760,"sl":24805,"tp1":24720,"trigger_kind":"close_below_5m"}}
    Xavier : "À 8260 je veux un Breakout baissier H4 pour rentrer vente avec un SL clair"
         → {{"asset":"CAC","direction":"SELL","entry_ref":8260,"sl":null,"tp1":null,"tp2":null,"tp3":null,"trigger_kind":"close_below_h4"}}
    Rodolphe : "DAX vente à 24500 c'est la base" (sans SL ni TP)
         → {{"asset":"DAX","direction":"SELL","entry_ref":24500,"sl":null,"tp1":null,"tp2":null,"tp3":null,"trigger_kind":"limit"}}
    Xavier : "CAC sous 8100 à l'open, TP1 7990" (avec TP mais sans SL)
         → {{"asset":"CAC","direction":"SELL","entry_ref":8100,"sl":null,"tp1":7990,"tp2":null,"tp3":null,"trigger_kind":"close_below_5m"}}
    Xavier (avec BE explicite) : "OC vente CAC 8190, SL 8252, TP1 7990, BE à 8165"
         → {{"asset":"CAC","direction":"SELL","entry_ref":8190,"sl":8252,"tp1":7990,"be":8165,"trigger_kind":"limit"}}

  RÈGLE CRITIQUE — "SL aligné sur polarité ennemie" (méthode IVT standard) :
    Quand le brief mentionne une POLARITÉ DIRECTIONNELLE (🔴 résistance ou
    🟢 support) ET un trigger d'entrée du même côté, le SL doit être placé
    AU-DELÀ de cette polarité (méthode IVT classique : invalidation au-dessus
    de la résistance pour SELL, sous le support pour BUY). NE JAMAIS poser
    un SL serré entre l'entry et la polarité ennemie.

    Cas concret Xavier #584 2026-06-04 "SPX500 plan du jour" :
      « Je vends via OC si sous 7515. Polarités 🔴 désormais 7560 »
      → entry_ref=7515 (trigger SELL sous 7515)
      → ❌ ERREUR : sl=7519 (SL serré 4pts) — l'IA invente entre entry et polarité
      → ✅ CORRECT : sl=7565 (5-10pts au-dessus polarité 🔴 7560)
      → JSON : {{"asset":"SPX","direction":"SELL","entry_ref":7515,"sl":7565,
                "tp1":7507,"trigger_kind":"close_below_5m"}}

    Application :
    - SELL : si key_levels contient une résistance (🔴) entre 0 et +5% de entry_ref,
      le SL doit être ≥ resistance + buffer (5pts indices, 5 pip forex, 50$ BTC)
    - BUY : si key_levels contient un support (🟢) entre -5% et 0 de entry_ref,
      le SL doit être ≤ support − buffer
    - Si SL coach explicite > polarité → garder le SL coach (il sait mieux)
    - Si SL coach explicite < polarité mais cohérent → marquer warning dans summary

  RÈGLE CRITIQUE — "alerte polarité / baissière / haussière" :
    Si le brief (texte OU image) cite un niveau comme « ALERTE POLARITÉ X »,
    « ALERTE BAISSIÈRE X », « ALERTE HAUSSIÈRE X », « alerte placée pour
    anticiper », « alarme à X » — c'est un WATCHPOINT du coach (notification
    sur son outil), JAMAIS un point d'entrée actionnable. Ne JAMAIS poser
    entry_ref sur un niveau d'alerte. Ces niveaux vont dans `watchpoints`,
    ou éventuellement dans `key_levels.<asset>.zones` si non orientés.

    Exemple (Xavier 2026-06-01 "Plan Swing CAC" image) :
      Image : « Position swing vendeuse en cours — Entrée 8218, SL 8295,
               TP1 7980, TP2 7600. Alerte polarité 8190. Alerte baissière 8150. »
      → actionable_trade reflète la POSITION EN COURS (pas l'alerte) :
        {{"asset":"CAC","direction":"SELL","entry_ref":8218,"sl":8295,
          "tp1":7980,"tp2":7600,"tp3":null,"trigger_kind":"market"}}
      → watchpoints contient "Alerte polarité 8190", "Alerte baissière 8150"

  RÈGLE — "position en cours / déjà en cours / en cours depuis" (image ou texte) :
    Si le coach annonce qu'il TIENT une position swing/intraday avec entry,
    SL, TPs explicites (souvent annoté « ENTRÉE 8218 / SL 8295 / TP1 7980 /
    TP2 7600 » sur le plan visuel), retourne un actionable_trade avec :
      - entry_ref = l'entrée originale de la position
      - sl, tp1, tp2, tp3 = ceux explicitement écrits par le coach
      - trigger_kind = "market" (le système checke le gap FOMO avant exec
        et filtrera si trop tard)
    NE PAS confondre l'entrée originale (le bon entry_ref) avec un niveau
    d'alerte (à mettre en watchpoint).

  → Retourne actionable_trade=null seulement si :
    * brief purement analytique / point de vigilance / sentiment
    * pas de direction explicite
    * pas de niveau d'entrée chiffrable
    * le coach annonce une SORTIE de position (prise de perte, stop touché,
      BE atteint, clôture, "pas de relance") — ce n'est PAS une nouvelle entrée
      même si un prix est cité. Exemples à NE PAS extraire :
        "Je prends ma perte à 24425"           → null (sortie BUY, pas SELL)
        "Stop touché à 8050, pas de relance"   → null (sortie SELL existante)
        "Sorti à BE sur le renfort"            → null

  CAS PARTICULIER — briefs de suivi de position existante :
  Si le coach annonce qu'il TIENT une position (en cours), avec un side BUY/SELL,
  un niveau d'entrée chiffrable (même cité comme "déjà cassé" ou "BE depuis X"),
  ET au moins un TP, alors RETOURNE un actionable_trade avec :
    - trigger_kind="market" (entrée au prix actuel, le système vérifiera le gap FOMO)
    - entry_ref = le niveau le plus récent mentionné (BE / break / pivot)
    - sl=null si non explicite (le système met le SL standard du ticker)
    - tp1 = le TP mentionné
  Exemple Xavier : "Vente 8295 toujours en cours, SL BE = 0 risque, TP1 7990, on
  tient sous 8100" → {{"asset":"CAC","direction":"SELL","entry_ref":8100,"sl":null,
  "tp1":7990,"tp2":null,"tp3":null,"trigger_kind":"market"}}
  L'idée : tu n'as PAS à juger si c'est "trop tard" — le brief_trader vérifie le
  gap FOMO (≤ 0.10% par défaut) avant d'exécuter, donc un signal périmé sera
  filtré automatiquement.

Réponds avec ce JSON (tous les champs sont obligatoires, utilise null si information absente) :
{{
  "summary": "<résumé concis 3-5 lignes en français>",
  "bias": {{
    "DAX":  "HAUSSIER" | "BAISSIER" | "NEUTRE" | null,
    "CAC":  "HAUSSIER" | "BAISSIER" | "NEUTRE" | null,
    "SPX":  "HAUSSIER" | "BAISSIER" | "NEUTRE" | null,
    "NAS":  "HAUSSIER" | "BAISSIER" | "NEUTRE" | null,
    "DOW":  "HAUSSIER" | "BAISSIER" | "NEUTRE" | null,
    "FTSE": "HAUSSIER" | "BAISSIER" | "NEUTRE" | null
  }},
  "key_levels": {{
    "DAX":  {{"support": [], "resistance": [], "zones": []}},
    "CAC":  {{"support": [], "resistance": [], "zones": []}},
    "SPX":  {{"support": [], "resistance": [], "zones": []}},
    "NAS":  {{"support": [], "resistance": [], "zones": []}}
  }},
  "scenario_main": "<description du scénario principal attendu>",
  "scenario_alt": "<description du scénario alternatif en cas d'invalidation>",
  "watchpoints": ["<point de vigilance 1>", "<point de vigilance 2>"],
  "indices_covered": ["DAX", "NAS"],
  "key_news": "<événements macro / news importants mentionnés ou null>",
  "actionable_trade": null
}}\
"""


@dataclass
class BriefAnalysis:
    summary:        str
    bias:           dict                    = field(default_factory=dict)
    key_levels:     dict                    = field(default_factory=dict)
    scenario_main:  str                     = ""
    scenario_alt:   str                     = ""
    watchpoints:    list[str]               = field(default_factory=list)
    indices_covered: list[str]              = field(default_factory=list)
    key_news:       Optional[str]           = None
    actionable_trade: Optional[dict]        = None
    raw_json:       str                     = ""


async def analyze(
    title: str,
    coach: str,
    date: str,
    category: str,
    content: str,
    image_urls: Optional[list[str]] = None,
) -> BriefAnalysis:
    """
    Analyse le contenu d'un briefing (texte ou transcription vidéo).
    Si `image_urls` non vide ET que le texte est trop court, on bascule en
    mode vision : on télécharge l'image et on l'envoie au LLM avec un prompt
    indiquant que le contenu utile est dans le graphique.

    Retourne une BriefAnalysis structurée.
    """
    text_clean = (content or "").strip()
    has_images = bool(image_urls)
    # Vision activée si :
    #  - texte vide/court (< _VISION_TEXT_FLOOR) avec image → contenu utile dans l'image
    #  - OU texte normal mais avec marqueur de renvoi à l'image (cf. _VISION_KEYWORDS_RE)
    #    Cas brief #631 beman_ BTC/USDT 2026-06-07 : "tout est sur le graphe pour TP et SL"
    use_vision = has_images and (
        len(text_clean) < _VISION_TEXT_FLOOR
        or _text_refers_to_image(text_clean)
    )

    if not text_clean and not has_images:
        logger.warning(f"Contenu trop court pour analyser : {title}")
        return BriefAnalysis(
            summary="Contenu non disponible ou trop court pour analyse.",
        )

    if not text_clean and has_images:
        # Texte vide mais image dispo — on injecte un placeholder pour que le
        # prompt formatte proprement.
        text_clean = "(le contenu utile est dans l'image jointe — analyse-la)"

    # Tronque si nécessaire (limite contexte)
    max_chars = 12_000
    if len(text_clean) > max_chars:
        text_clean = text_clean[:max_chars] + "\n[... contenu tronqué ...]"

    prompt = _PROMPT.format(
        title=title, coach=coach, date=date,
        category=category, content=text_clean,
    )

    # Téléchargement images si mode vision activé
    images_payload: list[tuple[bytes, str]] = []
    if use_vision:
        prompt = (
            "MODE VISION — le coach a posté son plan principalement en image. "
            "Lis le graphique attaché : titre du plan, instrument, niveaux "
            "annotés (zones support/résistance, entrée, SL, TPs), polarité, "
            "et reporte-les dans le JSON. Le texte ci-dessous est minimal.\n\n"
            + prompt
        )
        for url in image_urls[:3]:  # plafond 3 images
            data, mtype = await _fetch_image(url)
            if data:
                images_payload.append((data, mtype))
            else:
                logger.warning(f"Image non téléchargeable : {url[:80]}")
        if not images_payload:
            logger.warning(f"Aucune image téléchargeable pour {title} — analyse texte standard")
            use_vision = False

    model_used = _VISION_MODEL if use_vision and images_payload else _MODEL

    try:
        result = _llm_generate(
            model=model_used,
            system=_SYSTEM,
            user_prompt=prompt,
            max_tokens=2000,
            project="XnBriefIVT",
            context="BriefAnalysisVision" if images_payload else "BriefAnalysis",
            images=images_payload or None,
        )
        raw = (result.text or "").strip()

        # Nettoie les backticks markdown si présents
        if raw.startswith("```"):
            raw = raw.split("```")[1]
            if raw.startswith("json"):
                raw = raw[4:]

        data = json.loads(raw)
        logger.info(f"Analyse IA OK : {title} — biais={_dominant_bias(data.get('bias', {}))}")

        # Garde-fou : si le brief décrit une SORTIE de position (perte prise,
        # stop touché, BE, clôture), on rejette tout actionable_trade extrait.
        # Évite que Gemini transforme une annonce de sortie en signal d'entrée
        # à contre-sens (ex. Benj #335 « Je prends ma perte à 24425 » → SELL
        # 24425 généré alors qu'il SORTAIT son BUY).
        actionable = _validate_actionable(data.get("actionable_trade"))
        if actionable is not None:
            exit_match = _looks_like_exit_context(
                content,
                data.get("summary"),
                data.get("scenario_main"),
                data.get("scenario_alt"),
            )
            if exit_match:
                logger.warning(
                    f"[actionable_trade] contexte de sortie détecté "
                    f"({exit_match!r}) — actionable_trade rejeté pour {title}"
                )
                actionable = None

        # Garde-fou "alerte polarité" : si l'entry_ref extraite correspond à
        # un niveau d'ALERTE/POLARITÉ cité dans le brief (watchpoints ou
        # contenu), on rejette — le LLM a confondu un watchpoint avec une
        # entrée. Incident 2026-06-01 brief #499 Xavier "Plan Swing CAC" :
        # Gemini a extrait entry_ref=8190 (alerte polarité) alors que la
        # vraie entrée swing était 8218 (déjà engagée depuis le 29 mai).
        if actionable is not None:
            alert_match = _entry_matches_alert_level(
                actionable["entry_ref"],
                content,
                data.get("watchpoints"),
                data.get("summary"),
                data.get("scenario_main"),
                data.get("scenario_alt"),
            )
            if alert_match:
                logger.warning(
                    f"[actionable_trade] entry_ref={actionable['entry_ref']} "
                    f"correspond à un niveau d'alerte ({alert_match!r}) — "
                    f"rejeté pour {title}"
                )
                actionable = None

        return BriefAnalysis(
            summary        = data.get("summary", ""),
            bias           = data.get("bias", {}),
            key_levels     = data.get("key_levels", {}),
            scenario_main  = data.get("scenario_main", ""),
            scenario_alt   = data.get("scenario_alt", ""),
            watchpoints    = data.get("watchpoints", []),
            indices_covered = data.get("indices_covered", []),
            key_news       = data.get("key_news"),
            actionable_trade = actionable,
            raw_json       = raw,
        )

    except json.JSONDecodeError as e:
        logger.error(f"JSON parse error : {e} | raw={raw[:200]}")
    except Exception as e:
        logger.error(f"Claude analyze error : {e}")

    return BriefAnalysis(summary="Erreur lors de l'analyse IA.")


_VALID_TRIGGERS = {
    "market", "limit",
    "close_below_5m", "close_above_5m",
    "close_below_h1", "close_above_h1",
    "close_below_h4", "close_above_h4",
}
_VALID_DIRECTIONS = {"BUY", "SELL"}

# Phrases qui décrivent une SORTIE de position (pas une entrée). Si le brief
# parle de couper/stoppé/BE/perte prise, l'extracteur Gemini a tendance à
# reformuler ça en actionable_trade SELL au prix de sortie — ce qui est faux
# (ex. Benj 2026-05-19 #335 : "Je prends ma perte à 24425" → SELL 24425 généré
# alors qu'il SORT son BUY). On invalide l'actionable_trade dans ce cas.
_EXIT_CONTEXT_PATTERNS = [
    re.compile(r"\bje\s+(prends|reprends)\s+(ma|mon)\s+(perte|stop|sl)\b", re.IGNORECASE),
    re.compile(r"\b(je\s+(coupe|sors|clôture|cloture|ferme)|on\s+(coupe|sort|sors|clôture|cloture|ferme))\b", re.IGNORECASE),
    re.compile(r"\b(stop|sl)\s+(touché|touche|atteint|déclenché|declenche)\b", re.IGNORECASE),
    re.compile(r"\b(stoppé|stoppe|stopped)\s+(à|a|au|sur)\b", re.IGNORECASE),
    re.compile(r"\bpas\s+de\s+relance\b", re.IGNORECASE),
    re.compile(r"\bbe\s+(touché|touche|atteint|déclenché|declenche)\b", re.IGNORECASE),
    re.compile(r"\bsorti(?:s|es)?\s+(à|a|au|sur|en)\s+be\b", re.IGNORECASE),
    re.compile(r"\bposition\s+(fermée|fermee|cloturée|cloturee|coupée|coupee|stoppée|stoppee)\b", re.IGNORECASE),
    re.compile(r"\btp\d?\s+(touché|touche|atteint)\b", re.IGNORECASE),
]


async def _fetch_image(url: str) -> tuple[Optional[bytes], str]:
    """Télécharge une image (CloudFront IVT) et retourne (bytes, media_type).
    Inspiré de copytrader_ivt/ai/vision_analyzer.py:_fetch_image."""
    try:
        async with httpx.AsyncClient() as client:
            r = await client.get(url, timeout=20, follow_redirects=True)
            if r.status_code == 200:
                ct = r.headers.get("content-type", "image/png").split(";")[0].strip()
                if ct not in ("image/png", "image/jpeg", "image/gif", "image/webp"):
                    ct = "image/png"
                return r.content, ct
    except Exception as e:
        logger.warning(f"Erreur téléchargement image ({url[:60]}...) : {e}")
    return None, "image/png"


def _looks_like_exit_context(*texts: str) -> Optional[str]:
    """Renvoie le pattern matché si l'un des textes décrit une sortie de
    position (clôture, stop, BE, prise de perte). Sinon None."""
    blob = " ".join(t or "" for t in texts)
    for pat in _EXIT_CONTEXT_PATTERNS:
        m = pat.search(blob)
        if m:
            return m.group(0)
    return None


# Regex : capture les niveaux suivants un mot-clé "alerte/polarité/alarme/seuil".
# Tolère les espaces dans les chiffres (Xavier écrit "8 190" en image OCR).
_ALERT_LEVEL_PATTERN = re.compile(
    r"(?:alerte|alarme|polarit[ée]|seuil)\b[^\d]{0,30}"
    r"(\d{1,3}(?:[  ]?\d{3})*(?:[.,]\d+)?)",
    re.IGNORECASE,
)


def _entry_matches_alert_level(
    entry_ref: float,
    *texts,
    tolerance: float = 5.0,
) -> Optional[str]:
    """Si entry_ref tombe à ±tolerance pts d'un niveau cité dans un contexte
    « alerte/polarité/alarme/seuil » par le coach, retourne la chaîne matchée.

    Pourquoi : les coachs (notamment Xavier) annotent leurs plans avec des
    "alerte polarité 8190", "alerte baissière 8150" — ce sont des watchpoints
    de leur outil, PAS des points d'entrée. Le LLM peut les confondre quand
    le brief est en image et que le vrai entry est ailleurs (cas brief #499
    2026-06-01 : entry réel SELL 8218 swing, alerte 8190 confondue comme
    entry par Gemini → OC armé à tort, déclenché à 8173 avec slippage).
    """
    # Concatène tous les textes pertinents — watchpoints peut être une list.
    parts: list[str] = []
    for t in texts:
        if isinstance(t, list):
            parts.extend(str(x) for x in t)
        elif t:
            parts.append(str(t))
    blob = " | ".join(parts)
    for m in _ALERT_LEVEL_PATTERN.finditer(blob):
        raw = m.group(1).replace(" ", "").replace(" ", "").replace(",", ".")
        try:
            level = float(raw)
        except ValueError:
            continue
        if abs(level - entry_ref) <= tolerance:
            return m.group(0)
    return None

_VALID_ASSETS = {
    "DAX", "CAC", "SPX", "NAS", "DOW", "FTSE", "BTC", "ETH",
    # Forex ajouté 2026-05-12 (Xavier trade EURUSD régulièrement, brief #165
    # ignoré faute de whitelist).
    "EURUSD", "GBPUSD", "USDJPY", "USDCHF", "AUDUSD", "EURCAD", "GBPJPY",
}

# Range raisonnable de prix par asset (rejette les extractions LLM aberrantes
# comme "BTC @ 320" ou "SPX @ 420" — typiquement des chiffres non-prix qui
# traînent dans le brief). Larges pour ne pas être restrictif outre mesure.
_PRICE_RANGES = {
    "DAX":  (10000, 40000),
    "CAC":  (4000,  15000),
    "SPX":  (2000,  12000),
    "NAS":  (8000,  40000),
    "DOW":  (20000, 60000),
    "FTSE": (5000,  15000),
    "BTC":  (5000,  500000),
    "ETH":  (500,   20000),
    # Forex pairs en quotation USD (EURUSD≈1.10, GBPUSD≈1.27, etc.) ou JPY.
    "EURUSD": (0.8,   1.6),
    "GBPUSD": (1.0,   1.8),
    "USDJPY": (80,    200),
    "USDCHF": (0.7,   1.3),
    "AUDUSD": (0.4,   1.2),
    "EURCAD": (1.2,   2.0),
    "GBPJPY": (120,   250),
}


def _validate_actionable(at: Optional[dict]) -> Optional[dict]:
    """Validation assouplie (2026-05-11) : direction + asset + entry_ref + trigger
    obligatoires. SL et TP1/2/3 optionnels — le brief_trader complète avec les
    valeurs par défaut du ticker si manquants. Garde les checks de cohérence
    directionnelle quand les niveaux sont présents."""
    if not at or not isinstance(at, dict):
        return None
    asset     = at.get("asset")
    direction = at.get("direction")
    entry_ref = at.get("entry_ref")
    sl        = at.get("sl")
    tp1       = at.get("tp1")
    trigger   = at.get("trigger_kind")

    if asset not in _VALID_ASSETS:               return None
    if direction not in _VALID_DIRECTIONS:        return None
    if not isinstance(entry_ref, (int, float)):  return None
    if trigger not in _VALID_TRIGGERS:            return None

    # Sanity check : entry_ref dans le range raisonnable pour l'asset
    lo, hi = _PRICE_RANGES.get(asset, (0, 1e9))
    if not (lo <= entry_ref <= hi):
        logger.warning(f"[actionable_trade] entry_ref hors range {asset} : {entry_ref} ∉ [{lo}, {hi}]")
        return None

    # SL et TP1 sont maintenant optionnels. Si présents, vérifier cohérence.
    sl_val  = float(sl)  if isinstance(sl,  (int, float)) else None
    tp1_val = float(tp1) if isinstance(tp1, (int, float)) else None

    if direction == "BUY":
        if sl_val is not None and sl_val >= entry_ref:
            logger.warning(f"[actionable_trade] BUY SL au-dessus de l'entry rejeté : entry={entry_ref} sl={sl_val}")
            return None
        if tp1_val is not None and tp1_val <= entry_ref:
            logger.warning(f"[actionable_trade] BUY TP1 sous l'entry rejeté : entry={entry_ref} tp1={tp1_val}")
            return None
    else:  # SELL
        if sl_val is not None and sl_val <= entry_ref:
            logger.warning(f"[actionable_trade] SELL SL sous l'entry rejeté : entry={entry_ref} sl={sl_val}")
            return None
        if tp1_val is not None and tp1_val >= entry_ref:
            logger.warning(f"[actionable_trade] SELL TP1 au-dessus de l'entry rejeté : entry={entry_ref} tp1={tp1_val}")
            return None

    return {
        "asset":        asset,
        "direction":    direction,
        "entry_ref":    float(entry_ref),
        "sl":           sl_val,                                       # peut être None
        "tp1":          tp1_val,                                      # peut être None
        "tp2":          float(at["tp2"]) if isinstance(at.get("tp2"), (int, float)) else None,
        "tp3":          float(at["tp3"]) if isinstance(at.get("tp3"), (int, float)) else None,
        "trigger_kind": trigger,
    }


def _dominant_bias(bias: dict) -> str:
    counts = {"HAUSSIER": 0, "BAISSIER": 0, "NEUTRE": 0}
    for v in bias.values():
        if v in counts:
            counts[v] += 1
    return max(counts, key=counts.get)
