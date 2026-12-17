"""Local secrets vault: named keys stored in `<base_dir>/secrets.json` (0600).

Values are injected into bash subprocesses as `MINI_AGENT_SECRET_<NAME>` env vars, never
printed to the model or the UI. The `list_secrets` tool returns only names + descriptions.
"""
from __future__ import annotations

import json
import os
import re
import threading

__all__ = ["SECRET_TOOL_NAMES", "SecretsStore", "build_secret_tools", "validate_name",
           "set_base_dir", "current_store"]

SECRET_TOOL_NAMES = ("list_secrets",)
_NAME_RE = re.compile(r"^[A-Z][A-Z0-9_]*$")
MAX_NAME_LEN = 64

_lock = threading.RLock()

# Module-level base dir, set by web.serve() so bash env injection and the HTTP endpoints
# agree on the same file (test-isolated via SETTINGS_PATH). Defaults to the real home.
_base_dir = os.path.expanduser("~/.mini_agent")


def set_base_dir(base_dir: str) -> None:
    global _base_dir
    _base_dir = base_dir


def current_store() -> "SecretsStore":
    return SecretsStore(_base_dir)


def validate_name(name: str) -> bool:
    return bool(name) and len(name) <= MAX_NAME_LEN and bool(_NAME_RE.match(name))


class SecretsStore:
    def __init__(self, base_dir: str) -> None:
        self.path = os.path.join(base_dir, "secrets.json")

    def _load(self) -> dict:
        try:
            with open(self.path, encoding="utf-8") as fh:
                data = json.load(fh)
        except (OSError, json.JSONDecodeError):
            return {}
        secrets = data.get("secrets") if isinstance(data, dict) else {}
        return secrets if isinstance(secrets, dict) else {}

    def _save(self, secrets: dict) -> None:
        os.makedirs(os.path.dirname(self.path), exist_ok=True)
        tmp = self.path + ".tmp"
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump({"secrets": secrets}, fh, ensure_ascii=False, indent=2)
        os.replace(tmp, self.path)
        try:
            os.chmod(self.path, 0o600)
        except OSError:  # noqa: BLE001 - best effort; Windows may ignore chmod
            pass

    def list_meta(self) -> list[dict]:
        with _lock:
            secrets = self._load()
        out = []
        for name, entry in secrets.items():
            if not isinstance(entry, dict):
                continue
            out.append({"name": name, "description": entry.get("description", ""),
                        "hasValue": bool(entry.get("value"))})
        out.sort(key=lambda x: x["name"])
        return out

    def set(self, name: str, value: str, description: str | None = None) -> tuple[dict | None, str | None]:
        with _lock:
            secrets = self._load()
            entry = secrets.get(name)
            if entry is None:
                if not value:
                    return None, "新密钥必须提供 value"
                entry = {"value": value, "description": description or ""}
            else:
                if value:  # empty value keeps the old one (used to update description only)
                    entry["value"] = value
                if description is not None:
                    entry["description"] = description
            secrets[name] = entry
            self._save(secrets)
        return entry, None

    def delete(self, name: str) -> bool:
        with _lock:
            secrets = self._load()
            if name not in secrets:
                return False
            del secrets[name]
            self._save(secrets)
        return True

    def get_env(self) -> dict:
        with _lock:
            secrets = self._load()
        env = {}
        for name, entry in secrets.items():
            if isinstance(entry, dict) and entry.get("value"):
                env[f"MINI_AGENT_SECRET_{name}"] = entry["value"]
        return env


def build_secret_tools(store: SecretsStore) -> list[dict]:
    def _list(args, ctx):
        meta = store.list_meta()
        out = [{"name": m["name"], "description": m["description"]} for m in meta]
        return {"content": json.dumps(out, ensure_ascii=False)}

    return [
        {
            "name": "list_secrets",
            "description": (
                "列出已保存的密钥名字与说明（不含值）。在 bash 里用环境变量 "
                "$MINI_AGENT_SECRET_<NAME> 引用（Windows cmd 用 %MINI_AGENT_SECRET_<NAME>%）。"
            ),
            "parameters": {"type": "object", "properties": {}},
            "execute": _list,
        },
    ]
