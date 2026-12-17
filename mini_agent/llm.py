"""Minimal OpenAI-compatible /chat/completions client: SSE streaming plus
incremental tool_call reassembly. Stdlib only (urllib), no SDK.
"""
from __future__ import annotations

import json
import threading
import urllib.error
import urllib.request
import uuid
from typing import Iterator

__all__ = ["normalize_base_url", "models_url", "list_models", "stream_chat", "build_tool_spec", "chat_once"]

DEFAULT_REQUEST_TIMEOUT = 300  # seconds; the normal chat path never sets config["timeout"]


def normalize_base_url(base_url: str) -> str:
    """Accept anything from "api.x.com" to a full .../chat/completions URL."""
    url = (base_url or "").strip().rstrip("/") or "https://api.openai.com/v1"
    if not url.lower().startswith(("http://", "https://")):
        url = "https://" + url
    if url.lower().endswith("/chat/completions"):
        return url
    return url + "/chat/completions"


def models_url(base_url: str) -> str:
    """The sibling /models endpoint, derived from whatever base_url the user typed."""
    chat = normalize_base_url(base_url)
    return chat[: -len("/chat/completions")] + "/models"


def _model_ids(payload) -> list[str]:
    """Pull id strings out of the shapes providers actually return.

    OpenAI & friends answer {"data": [{"id": ...}]}; some gateways use {"models": [...]}
    or a bare array. Anything unrecognised is an error rather than a silent empty list —
    "0 models" and "we could not read the answer" are different things to the user.
    """
    items = payload
    if isinstance(payload, dict):
        items = payload.get("data")
        if items is None:
            items = payload.get("models")
    if not isinstance(items, list):
        raise RuntimeError(f"listing models failed: unexpected response shape — {str(payload)[:200]}")
    ids: list[str] = []
    seen: set[str] = set()
    for item in items:
        if isinstance(item, str):
            name = item
        elif isinstance(item, dict):
            name = item.get("id") or item.get("name") or item.get("model")
        else:
            name = None
        if not isinstance(name, str):
            continue
        name = name.strip()
        if name and name not in seen:
            seen.add(name)
            ids.append(name)
    return ids


def list_models(config: dict) -> list[str]:
    """GET {base}/models; returns the model ids the endpoint currently serves.

    Timeout is capped at 10s on purpose: the settings page calls this while the user
    waits, and a slow endpoint must not freeze the drawer.
    """
    api_key = config.get("api_key")
    if not api_key:
        raise RuntimeError("Missing API key. Set OPENAI_API_KEY (or LLM_API_KEY).")
    try:
        timeout = float(config.get("timeout") or 10)
    except (TypeError, ValueError):
        timeout = 10.0
    timeout = max(1.0, min(timeout, 10.0))

    req = urllib.request.Request(
        models_url(config.get("base_url", "")),
        headers={"Accept": "application/json", "Authorization": f"Bearer {api_key}"},
        method="GET",
    )
    try:
        resp = urllib.request.urlopen(req, timeout=timeout)
    except urllib.error.HTTPError as err:
        detail = err.read().decode("utf-8", "replace")[:300]
        raise RuntimeError(f"listing models failed: HTTP {err.code} {err.reason} — {detail}")
    except urllib.error.URLError as err:
        raise RuntimeError(f"listing models failed: {err.reason}")

    try:
        raw = resp.read().decode("utf-8", "replace")
    finally:
        resp.close()
    try:
        payload = json.loads(raw)
    except json.JSONDecodeError:
        raise RuntimeError(f"listing models failed: the endpoint did not answer with JSON — {raw[:160]!r}") from None
    return _model_ids(payload)


def build_tool_spec(tool: dict) -> dict:
    return {
        "type": "function",
        "function": {
            "name": tool["name"],
            "description": tool["description"],
            "parameters": tool["parameters"],
        },
    }


def stream_chat(
    config: dict,
    messages: list[dict],
    tools: list[dict] | None,
    abort: threading.Event,
) -> Iterator[dict]:
    """Yield {"type": "text"|"thinking"|"tool_call"|"done", ...}. Silent stop on abort."""
    api_key = config.get("api_key")
    if not api_key:
        raise RuntimeError("Missing API key. Set OPENAI_API_KEY (or LLM_API_KEY).")

    body: dict = {"model": config.get("model") or "gpt-4o-mini", "messages": messages, "stream": True}
    if tools:
        body["tools"] = [build_tool_spec(t) for t in tools]
    if isinstance(config.get("temperature"), (int, float)):
        body["temperature"] = config["temperature"]
    if isinstance(config.get("max_tokens"), int):
        body["max_tokens"] = config["max_tokens"]
    if config.get("reasoning_effort"):
        body["reasoning_effort"] = config["reasoning_effort"]

    req = urllib.request.Request(
        normalize_base_url(config.get("base_url", "")),
        data=json.dumps(body).encode("utf-8"),
        headers={
            "Content-Type": "application/json",
            "Accept": "text/event-stream",
            "Authorization": f"Bearer {api_key}",
        },
        method="POST",
    )

    try:
        resp = urllib.request.urlopen(req, timeout=config.get("timeout") or DEFAULT_REQUEST_TIMEOUT)
    except urllib.error.HTTPError as err:
        detail = err.read().decode("utf-8", "replace")[:800]
        raise RuntimeError(f"LLM request failed: HTTP {err.code} {err.reason} — {detail}")
    except urllib.error.URLError as err:
        raise RuntimeError(f"LLM request failed: {err.reason}")

    pending: dict[int, dict] = {}
    finish_reason = ""
    try:
        for raw in resp:  # urllib hands us complete lines; no manual buffer needed
            if abort.is_set():
                return
            line = raw.decode("utf-8", "replace").strip()
            if not line.startswith("data:"):
                continue
            payload = line[5:].strip()
            if not payload or payload == "[DONE]":
                continue
            try:
                parsed = json.loads(payload)
            except json.JSONDecodeError:
                continue  # partial frame

            choices = parsed.get("choices") or []
            if not choices:
                continue
            choice = choices[0]
            if choice.get("finish_reason"):
                finish_reason = choice["finish_reason"]
            delta = choice.get("delta") or {}

            if isinstance(delta.get("reasoning_content"), str) and delta["reasoning_content"]:
                yield {"type": "thinking", "text": delta["reasoning_content"]}
            if isinstance(delta.get("content"), str) and delta["content"]:
                yield {"type": "text", "text": delta["content"]}

            for raw_call in delta.get("tool_calls") or []:
                idx = raw_call.get("index", 0) if isinstance(raw_call.get("index"), int) else 0
                slot = pending.setdefault(idx, {"id": "", "name": "", "args": ""})
                if raw_call.get("id"):
                    slot["id"] = raw_call["id"]
                fn = raw_call.get("function") or {}
                if fn.get("name") and not slot["name"]:
                    slot["name"] = fn["name"]
                if fn.get("arguments"):
                    slot["args"] += fn["arguments"]
    finally:
        resp.close()

    if abort.is_set():
        return

    for idx in sorted(pending):
        slot = pending[idx]
        if not slot["name"]:
            continue
        yield {
            "type": "tool_call",
            "tool_call": {
                "id": slot["id"] or f"call_{uuid.uuid4().hex[:8]}",
                "type": "function",
                "function": {"name": slot["name"], "arguments": slot["args"] or "{}"},
            },
        }
    yield {"type": "done", "finish_reason": finish_reason}


def chat_once(
    config: dict,
    messages: list[dict],
    max_tokens: int = 1024,
    abort: threading.Event | None = None,
) -> str:
    """Non-streaming /chat/completions call; returns the assistant text.

    Used by context compression's rolling summary. Raises on failure (the caller
    falls back to deterministic folding); silent empty string on abort.
    """
    api_key = config.get("api_key")
    if not api_key:
        raise RuntimeError("Missing API key. Set OPENAI_API_KEY (or LLM_API_KEY).")
    if abort is not None and abort.is_set():
        return ""

    body: dict = {"model": config.get("model") or "gpt-4o-mini", "messages": messages, "stream": False}
    if isinstance(config.get("temperature"), (int, float)):
        body["temperature"] = config["temperature"]
    if isinstance(max_tokens, int):
        body["max_tokens"] = max_tokens

    req = urllib.request.Request(
        normalize_base_url(config.get("base_url", "")),
        data=json.dumps(body).encode("utf-8"),
        headers={
            "Content-Type": "application/json",
            "Accept": "application/json",
            "Authorization": f"Bearer {api_key}",
        },
        method="POST",
    )
    try:
        resp = urllib.request.urlopen(req, timeout=config.get("timeout") or DEFAULT_REQUEST_TIMEOUT)
    except urllib.error.HTTPError as err:
        detail = err.read().decode("utf-8", "replace")[:800]
        raise RuntimeError(f"LLM request failed: HTTP {err.code} {err.reason} — {detail}")
    except urllib.error.URLError as err:
        raise RuntimeError(f"LLM request failed: {err.reason}")

    try:
        data = json.loads(resp.read().decode("utf-8", "replace"))
    finally:
        resp.close()

    choices = data.get("choices") or []
    if not choices:
        return ""
    message = choices[0].get("message") or {}
    return message.get("content") or ""
