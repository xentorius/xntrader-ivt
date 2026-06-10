"""
Shim provider-agnostic pour les appels LLM (Anthropic Claude / Google Gemini).

Permet de basculer un module entre Claude et Gemini en changeant uniquement le
nom du modèle (ex. `claude-sonnet-4-6` → `gemini-2.5-flash`). Conserve le
tracking de coût uniforme via `journal.cost_tracker`.

Usage minimal :
    from ai.llm_client import generate
    result = generate(
        model="gemini-2.5-flash",        # ou "claude-sonnet-4-6"
        system="Tu es un analyste...",
        user_prompt="Analyse ce briefing : ...",
        max_tokens=2000,
        project="XnBriefIVT",
        context="BriefAnalysis",
    )
    text  = result.text          # contenu textuel
    model = result.model         # nom modèle effectivement utilisé
    in_tk = result.input_tokens
    out_tk = result.output_tokens

Le coût est automatiquement loggé dans cost_tracker si project/context fournis.
"""
from __future__ import annotations

import os
from dataclasses import dataclass
from typing import Optional

from loguru import logger

# Cache lazy pour éviter d'init les SDK au chargement
_anthropic_client = None
_gemini_client = None


@dataclass
class LLMResult:
    text: str
    model: str
    input_tokens: int
    output_tokens: int


def _get_anthropic():
    global _anthropic_client
    if _anthropic_client is None:
        import anthropic  # type: ignore
        _anthropic_client = anthropic.Anthropic(api_key=os.getenv("ANTHROPIC_API_KEY", ""))
    return _anthropic_client


def _get_gemini():
    global _gemini_client
    if _gemini_client is None:
        from google import genai  # type: ignore
        _gemini_client = genai.Client(api_key=os.getenv("GEMINI_API_KEY", ""))
    return _gemini_client


def _is_gemini(model: str) -> bool:
    return model.startswith("gemini")


def _is_claude(model: str) -> bool:
    return model.startswith("claude")


def generate(
    *,
    model: str,
    user_prompt: str,
    system: Optional[str] = None,
    max_tokens: int = 2000,
    temperature: Optional[float] = None,
    project: Optional[str] = None,
    context: Optional[str] = None,
    images: Optional[list[tuple[bytes, str]]] = None,
) -> LLMResult:
    """
    Appelle le LLM (Claude ou Gemini) et retourne un LLMResult unifié.
    Si project + context fournis, le coût est loggé dans cost_tracker.

    `images` : liste de tuples (bytes, media_type) — ex. [(png_bytes, "image/png")].
    Routé en multimodal vers Claude (`content[type=image]` base64) ou Gemini
    (`types.Part.from_bytes`). Le modèle doit supporter la vision (tous les
    Claude 4.x et Gemini 2.5 le supportent).
    """
    if _is_claude(model):
        result = _call_anthropic(
            model=model, system=system, user_prompt=user_prompt,
            max_tokens=max_tokens, temperature=temperature, images=images,
        )
    elif _is_gemini(model):
        result = _call_gemini(
            model=model, system=system, user_prompt=user_prompt,
            max_tokens=max_tokens, temperature=temperature, images=images,
        )
    else:
        raise ValueError(f"Modèle non supporté : {model} (préfixe attendu 'claude-*' ou 'gemini-*')")

    if project and context:
        try:
            # Import direct via importlib pour bypass conflits de package `journal/`
            # (xnbrief_ivt/journal/ et journal/ racine coexistent)
            import importlib.util
            spec = importlib.util.spec_from_file_location(
                "_cost_tracker_unique",
                str(__import__("pathlib").Path(__file__).resolve().parents[1] / "journal" / "cost_tracker.py"),
            )
            mod = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(mod)
            mod.log_call(project, result.model, context,
                         result.input_tokens, result.output_tokens)
        except Exception as e:
            logger.debug(f"cost_tracker indisponible : {e}")

    return result


def _call_anthropic(*, model, system, user_prompt, max_tokens, temperature, images=None) -> LLMResult:
    import base64
    client = _get_anthropic()

    if images:
        parts: list[dict] = []
        for data, media_type in images:
            parts.append({
                "type": "image",
                "source": {
                    "type": "base64",
                    "media_type": media_type or "image/png",
                    "data": base64.standard_b64encode(data).decode(),
                },
            })
        parts.append({"type": "text", "text": user_prompt})
        content: object = parts
    else:
        content = user_prompt

    kwargs = dict(
        model=model,
        max_tokens=max_tokens,
        messages=[{"role": "user", "content": content}],
    )
    if system:
        kwargs["system"] = system
    if temperature is not None:
        kwargs["temperature"] = temperature
    resp = client.messages.create(**kwargs)
    text = resp.content[0].text if resp.content else ""
    return LLMResult(
        text=text,
        model=resp.model,
        input_tokens=resp.usage.input_tokens if hasattr(resp, "usage") else 0,
        output_tokens=resp.usage.output_tokens if hasattr(resp, "usage") else 0,
    )


def _call_gemini(*, model, system, user_prompt, max_tokens, temperature, images=None) -> LLMResult:
    """Wrapper google-genai. system → system_instruction ; user_prompt → contents.

    NB Gemini 2.5 : par défaut activé en mode "thinking" qui consomme une partie
    de max_output_tokens en réflexion avant de produire l'output.
    - Flash : thinking off (thinking_budget=0) → rapide + pas cher
    - Pro   : thinking budget borné (incident 2026-05-19 sur StrategySynthesis :
              thinking=-1 auto + max_tokens=4000 → thinking mange tout, output vide).
              Budget plafonné à 40% de max_tokens, mini 800, maxi 4096.

    `images` : list[(bytes, media_type)] envoyée comme types.Part.from_bytes.
    """
    from google.genai import types  # type: ignore
    client = _get_gemini()

    # Thinking budget : off pour Flash, borné pour Pro
    if "flash" in model:
        thinking = types.ThinkingConfig(thinking_budget=0)
    else:
        budget = max(800, min(4096, int(max_tokens * 0.4)))
        thinking = types.ThinkingConfig(thinking_budget=budget)

    config = types.GenerateContentConfig(
        max_output_tokens=max_tokens,
        temperature=temperature if temperature is not None else 0.7,
        system_instruction=system if system else None,
        thinking_config=thinking,
    )

    if images:
        contents: object = [
            types.Part.from_bytes(data=data, mime_type=mtype or "image/png")
            for data, mtype in images
        ] + [user_prompt]
    else:
        contents = user_prompt

    resp = client.models.generate_content(
        model=model,
        contents=contents,
        config=config,
    )
    text = resp.text or ""
    usage = resp.usage_metadata
    # Thoughts tokens (Gemini 2.5 thinking) sont facturés comme output tokens.
    # Sans les inclure, le cost tracker sous-estime de 30-50% sur Pro.
    thoughts = (getattr(usage, "thoughts_token_count", 0) or 0) if usage else 0
    output_visible = (usage.candidates_token_count or 0) if usage else 0
    return LLMResult(
        text=text,
        model=model,
        input_tokens=(usage.prompt_token_count or 0) if usage else 0,
        output_tokens=output_visible + thoughts,
    )
