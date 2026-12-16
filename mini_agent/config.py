"""Model configuration: env -> model dict. Feature code never imports a launcher.

    OPENAI_BASE_URL / LLM_BASE_URL   OPENAI_API_KEY / LLM_API_KEY   OPENAI_MODEL / LLM_MODEL
"""
from __future__ import annotations

import os

__all__ = ["model_config", "model_from"]

_MODEL_FIELDS = ("base_url", "api_key", "model", "temperature", "max_tokens")


def model_from(config: dict) -> dict:
    """The model fields the LLM client uses, pulled from any config dict."""
    return {k: config.get(k) for k in _MODEL_FIELDS}


def _opt_float(value) -> float | None:
    if not value:
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _opt_int(value) -> int | None:
    if not value:
        return None
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def model_config() -> dict:
    env = os.environ
    return model_from({
        "base_url": env.get("OPENAI_BASE_URL") or env.get("LLM_BASE_URL") or "https://api.openai.com/v1",
        "api_key": env.get("OPENAI_API_KEY") or env.get("LLM_API_KEY") or "",
        "model": env.get("OPENAI_MODEL") or env.get("LLM_MODEL") or "gpt-4o-mini",
        "temperature": _opt_float(env.get("LLM_TEMPERATURE")),
        "max_tokens": _opt_int(env.get("LLM_MAX_TOKENS")),
    })
