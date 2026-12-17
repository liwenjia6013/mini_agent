"""MCP (Model Context Protocol) stdio client, stdlib only.

Reads server configs from `<base_dir>/mcp.json`, spawns each server as a subprocess, and
speaks newline-delimited JSON-RPC 2.0 (initialize → notifications/initialized → tools/list →
tools/call). Each server's tools are bridged into mini_agent tools named
`mcp__<server>__<tool>`, mounted on the main agent and group bots (never in TOOL_NAMES).
"""
from __future__ import annotations

import json
import os
import re
import subprocess
import threading
import time

__all__ = ["MCP_TOOL_NAMES_PREFIX", "build_mcp_tools", "load_servers", "McpError"]

MCP_TOOL_NAMES_PREFIX = "mcp__"

_REQUEST_TIMEOUT = 60
_CALL_TIMEOUT = 120

_clients: dict[str, dict] = {}
_clients_lock = threading.Lock()
_mtimes: dict[str, float] = {}


class McpError(Exception):
    pass


def _evict(client: "_Client") -> None:
    """Drop a dead/closed client from the cache so the next build re-handshakes."""
    with _clients_lock:
        entry = _clients.get(client.key)
        if entry is not None and entry.get("client") is client:
            _clients.pop(client.key, None)


def _invalidate_if_changed(base_dir: str) -> None:
    """Clear cached clients when mcp.json's mtime changes (config edit takes effect)."""
    path = os.path.join(base_dir, "mcp.json")
    try:
        mt = os.path.getmtime(path)
    except OSError:
        mt = -1.0
    if _mtimes.get(base_dir, mt) != mt:
        with _clients_lock:
            for entry in _clients.values():
                try:
                    entry["client"].close()
                except Exception:  # noqa: BLE001
                    pass
            _clients.clear()
        _mtimes[base_dir] = mt


def load_servers(base_dir: str) -> dict:
    """Read {name: config} from <base_dir>/mcp.json; empty dict on missing/bad file."""
    path = os.path.join(base_dir, "mcp.json")
    try:
        with open(path, encoding="utf-8") as fh:
            data = json.load(fh)
    except (OSError, json.JSONDecodeError):
        return {}
    servers = data.get("servers") if isinstance(data, dict) else {}
    return servers if isinstance(servers, dict) else {}


class _Client:
    def __init__(self, name: str, command: str, args: list[str], env: dict, key: str) -> None:
        self.name = name
        self.command = command
        self.args = list(args)
        self.env = env
        self.key = key
        self.proc: subprocess.Popen | None = None
        self._lock = threading.Lock()
        self._next_id = 0
        self._pending: dict[int, dict] = {}
        self._closed = False

    def start(self) -> None:
        full_env = os.environ.copy()
        if self.env:
            full_env.update({str(k): str(v) for k, v in self.env.items()})
        self.proc = subprocess.Popen(
            [self.command, *self.args],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
            env=full_env, text=True, encoding="utf-8", errors="replace", bufsize=1,
        )
        threading.Thread(target=self._reader, daemon=True).start()

    def _send(self, msg: dict) -> None:
        if self.proc is None or self.proc.poll() is not None:
            _evict(self)
            raise McpError(f"MCP server「{self.name}」未在运行")
        try:
            self.proc.stdin.write(json.dumps(msg) + "\n")
            self.proc.stdin.flush()
        except OSError as err:
            _evict(self)
            raise McpError(f"MCP server「{self.name}」died: {err}") from err

    def _reader(self) -> None:
        try:
            assert self.proc is not None
            for line in self.proc.stdout:
                line = line.strip()
                if not line:
                    continue
                try:
                    msg = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if isinstance(msg, dict) and isinstance(msg.get("id"), int):
                    self._resolve(msg.get("id"), msg)
        except Exception:  # noqa: BLE001 - a closed pipe is the normal "server died" path
            pass
        finally:
            self._fail_all("MCP server closed")

    def _resolve(self, rid: int, msg: dict) -> None:
        with self._lock:
            slot = self._pending.get(rid)
            if slot is None:
                return
            slot["result"] = msg
            slot["done"] = True
            slot["cond"].notify_all()

    def _fail_all(self, msg: str) -> None:
        with self._lock:
            for slot in self._pending.values():
                slot["result"] = {"error": {"message": msg}}
                slot["done"] = True
                slot["cond"].notify_all()

    def _request(self, method: str, params: dict | None = None, timeout: float = _REQUEST_TIMEOUT) -> dict:
        with self._lock:
            self._next_id += 1
            rid = self._next_id
            cond = threading.Condition(self._lock)
            slot = {"cond": cond, "result": None, "done": False}
            self._pending[rid] = slot
        self._send({"jsonrpc": "2.0", "id": rid, "method": method, "params": params or {}})
        deadline = time.monotonic() + timeout
        with cond:
            while not slot["done"]:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    break
                cond.wait(min(remaining, 0.5))
        with self._lock:
            self._pending.pop(rid, None)
        if not slot["done"]:
            raise McpError(f"MCP「{self.name}」{method} 超时（{int(timeout)}s）")
        result = slot["result"]
        if result.get("error"):
            err = result["error"]
            raise McpError(f"MCP「{self.name}」{method} 错误：{err.get('message', err)}")
        return result.get("result") or {}

    def handshake(self) -> None:
        self.start()
        self._request("initialize", {
            "protocolVersion": "2024-11-05",
            "capabilities": {},
            "clientInfo": {"name": "mini_agent", "version": "1.0"},
        })
        self._send({"jsonrpc": "2.0", "method": "notifications/initialized"})

    def list_tools(self) -> list[dict]:
        result = self._request("tools/list")
        tools = result.get("tools") or []
        return [t for t in tools if isinstance(t, dict)]

    def call_tool(self, name: str, args: dict) -> dict:
        result = self._request("tools/call", {"name": name, "arguments": args or {}}, _CALL_TIMEOUT)
        parts = []
        for c in result.get("content") or []:
            if isinstance(c, dict) and c.get("type") == "text" and c.get("text"):
                parts.append(str(c["text"]))
        return {"text": "\n".join(parts), "isError": bool(result.get("isError"))}

    def close(self) -> None:
        if self.proc is not None and self.proc.poll() is None:
            try:
                self.proc.terminate()
            except Exception:  # noqa: BLE001
                pass
            try:
                self.proc.wait(timeout=3)
            except Exception:  # noqa: BLE001
                try:
                    self.proc.kill()
                except Exception:  # noqa: BLE001
                    pass
        if self.proc is not None:
            for stream in (self.proc.stdin, self.proc.stdout):
                if stream is not None:
                    try:
                        stream.close()
                    except Exception:  # noqa: BLE001
                        pass


def _key(name: str, config: dict) -> str:
    return json.dumps({"name": name, "command": config.get("command"),
                       "args": config.get("args") or [], "env": config.get("env") or {}}, sort_keys=True)


def _sanitize(name: str) -> str:
    out = re.sub(r"[^a-zA-Z0-9_-]", "_", name)
    if not out or not re.match(r"[a-zA-Z]", out[0]):
        out = "t_" + out
    return out[:64]


def _get_entry(key: str, name: str, config: dict) -> dict | None:
    with _clients_lock:
        entry = _clients.get(key)
    if entry is not None:
        return entry
    client = _Client(name, config["command"], config.get("args") or [], config.get("env") or {}, key)
    try:
        client.handshake()
        tools = client.list_tools()
    except Exception:  # noqa: BLE001 - a server that won't start must not break the tool table
        client.close()
        return None
    entry = {"client": client, "tools": tools}
    with _clients_lock:
        _clients[key] = entry
    return entry


def _bridge(server_name: str, client: _Client, mcp_tool: dict) -> dict:
    raw_name = mcp_tool.get("name") or "tool"
    tool_name = _sanitize(f"{MCP_TOOL_NAMES_PREFIX}{server_name}__{raw_name}")
    desc = mcp_tool.get("description") or f"MCP tool {raw_name} from {server_name}"
    schema = mcp_tool.get("inputSchema")
    if not isinstance(schema, dict):
        schema = {"type": "object", "properties": {}}

    def execute(args, ctx):
        try:
            res = client.call_tool(raw_name, args or {})
        except Exception as err:  # noqa: BLE001
            return {"content": f"MCP 调用失败：{err}", "isError": True}
        out = res["text"]
        if res["isError"]:
            return {"content": out, "isError": True}
        return {"content": out}

    return {"name": tool_name, "description": desc, "parameters": schema, "execute": execute}


def build_mcp_tools(base_dir: str) -> list[dict]:
    """Bridge every enabled MCP server's tools. Never raises: a bad server is skipped."""
    _invalidate_if_changed(base_dir)
    servers = load_servers(base_dir)
    tools: list[dict] = []
    seen: set[str] = set()
    for name, config in servers.items():
        if not isinstance(config, dict):
            continue
        if config.get("enabled") is False:
            continue
        if not config.get("command"):
            continue
        entry = _get_entry(_key(name, config), name, config)
        if entry is None:
            continue
        for t in entry["tools"]:
            bridge = _bridge(name, entry["client"], t)
            base = bridge["name"]
            candidate = base
            n = 2
            while candidate in seen:
                candidate = f"{base}_{n}"
                n += 1
            seen.add(candidate)
            bridge["name"] = candidate
            tools.append(bridge)
    return tools
