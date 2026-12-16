"""Model configuration from environment variables.

Used by the CLI, the web server, and the web UI (which seeds its settings file from
these values). Lives here — not in an entry point — so feature code never imports a
launcher.

    OPENAI_BASE_URL / LLM_BASE_URL   OPENAI_API_KEY / LLM_API_KEY   OPENAI_MODEL / LLM_MODEL
"""
from __future__ import annotations

import os

__all__ = ["model_config"]


def model_config() -> dict:
    env = os.environ
    return {
        "base_url": env.get("OPENAI_BASE_URL") or env.get("LLM_BASE_URL") or "https://api.openai.com/v1",
        "api_key": env.get("OPENAI_API_KEY") or env.get("LLM_API_KEY") or "",
        "model": env.get("OPENAI_MODEL") or env.get("LLM_MODEL") or "gpt-4o-mini",
        "temperature": float(env["LLM_TEMPERATURE"]) if env.get("LLM_TEMPERATURE") else None,
        "max_tokens": int(env["LLM_MAX_TOKENS"]) if env.get("LLM_MAX_TOKENS") else None,
    }
