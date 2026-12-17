"""Web access tools: web_fetch / web_search (stdlib urllib + html.parser).

No third-party dependencies. `web_fetch` turns an http(s) page into readable text; `web_search`
hits DuckDuckGo's HTML endpoint and returns title/url/snippet triples. Both are mountable on the
main agent and group bots, never in TOOL_NAMES.
"""
from __future__ import annotations

import json
import os
import re
import urllib.error
import urllib.parse
import urllib.request
from html.parser import HTMLParser

__all__ = ["WEB_TOOL_NAMES", "build_web_tools", "fetch", "search",
           "html_to_text", "MAX_FETCH_BYTES"]

WEB_TOOL_NAMES = ("web_search", "web_fetch")

MAX_FETCH_BYTES = 2 * 1024 * 1024  # 2MB body cap
DEFAULT_MAX_CHARS = 20000
MAX_MAX_CHARS = 100000
FETCH_TIMEOUT = 20
_USER_AGENT = "Mozilla/5.0 (compatible; mini_agent/1.0)"
SEARCH_URL = os.environ.get("MINI_AGENT_SEARCH_URL") or "https://html.duckduckgo.com/html/"


def _err(msg: str) -> dict:
    return {"content": msg, "isError": True}


# ---------------------------------------------------------------- HTML → text
class _TextExtractor(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.parts: list[str] = []
        self._skip = 0

    def handle_starttag(self, tag, attrs):
        if tag in ("script", "style"):
            self._skip += 1
        elif tag in ("p", "br", "div", "li", "h1", "h2", "h3", "h4", "tr", "blockquote", "section", "article"):
            self.parts.append("\n")
        elif tag in ("td", "th"):
            self.parts.append(" ")

    def handle_endtag(self, tag):
        if tag in ("script", "style"):
            self._skip = max(0, self._skip - 1)
        elif tag in ("p", "div", "li", "h1", "h2", "h3", "h4", "tr", "blockquote", "section", "article"):
            self.parts.append("\n")

    def handle_data(self, data):
        if not self._skip:
            self.parts.append(data)

    def text(self) -> str:
        raw = "".join(self.parts)
        raw = re.sub(r"[ \t\r\f\v]+", " ", raw)
        raw = re.sub(r" *\n *", "\n", raw)
        raw = re.sub(r"\n{3,}", "\n\n", raw)
        return raw.strip()


def _detect_charset(body: bytes, hint: str | None) -> str:
    if hint:
        return hint
    head = body[:4096].decode("latin-1", "replace")
    m = re.search(r"<meta[^>]+charset=[\"']?([\w-]+)", head, re.I)
    if m:
        return m.group(1)
    m = re.search(r"charset=[\"']?([\w-]+)", head, re.I)
    if m:
        return m.group(1)
    return "utf-8"


def html_to_text(body: bytes, hint: str | None = None) -> str:
    enc = _detect_charset(body, hint)
    try:
        html = body.decode(enc, "replace")
    except (LookupError, ValueError):
        html = body.decode("utf-8", "replace")
    p = _TextExtractor()
    try:
        p.feed(html)
    except Exception:  # noqa: BLE001 - a malformed page must not crash the tool
        pass
    return p.text()


def _charset_from_header(content_type: str) -> str | None:
    for part in content_type.split(";"):
        part = part.strip()
        if part.lower().startswith("charset="):
            return part.split("=", 1)[1].strip().strip('"').strip("'")
    return None


def _read_limited(resp, limit: int) -> tuple[bytes, bool]:
    chunks: list[bytes] = []
    total = 0
    while total < limit:
        chunk = resp.read(min(65536, limit - total))
        if not chunk:
            break
        chunks.append(chunk)
        total += len(chunk)
    # distinguish "exactly limit" from "over limit": one extra read settles it
    over = False
    if total >= limit:
        try:
            over = bool(resp.read(1))
        except Exception:  # noqa: BLE001 - a stream that can't re-read is conservatively "over"
            over = True
    return b"".join(chunks), over


# ------------------------------------------------------------------- fetch
def fetch(url: str, max_chars: int = DEFAULT_MAX_CHARS) -> dict:
    if not isinstance(url, str) or not url.strip():
        return _err("web_fetch 需要 url")
    url = url.strip()
    scheme = urllib.parse.urlparse(url).scheme.lower()
    if scheme not in ("http", "https"):
        return _err(f"不支持的协议：{scheme or '(空)'}（只支持 http/https）")
    try:
        max_chars = int(max_chars or DEFAULT_MAX_CHARS)
    except (TypeError, ValueError):
        max_chars = DEFAULT_MAX_CHARS
    max_chars = min(max(max_chars, 1), MAX_MAX_CHARS)

    try:
        req = urllib.request.Request(url, headers={"User-Agent": _USER_AGENT, "Accept": "text/html,*/*"})
        resp = urllib.request.urlopen(req, timeout=FETCH_TIMEOUT)
    except urllib.error.HTTPError as err:
        return _err(f"HTTP {err.code} {err.reason}")
    except Exception as err:  # noqa: BLE001 - network errors become readable text, not a traceback
        return _err(f"抓取失败：{err}")

    with resp:
        status = resp.getcode() if hasattr(resp, "getcode") else getattr(resp, "status", 200)
        content_type = resp.headers.get("Content-Type", "") if hasattr(resp, "headers") else ""
        if status >= 400:
            return _err(f"HTTP {status}")
        body, over_limit = _read_limited(resp, MAX_FETCH_BYTES)

    charset = _charset_from_header(content_type)
    if "html" in content_type.lower():
        text = html_to_text(body, charset)
    else:
        text = body.decode(charset or "utf-8", "replace")

    truncated = over_limit or len(text) > max_chars
    if len(text) > max_chars:
        text = text[:max_chars]
    return {
        "content": text + ("\n[…truncated]" if truncated else ""),
        "details": {"url": url, "status": status, "contentType": content_type, "truncated": truncated},
    }


# ------------------------------------------------------------------ search
class _SearchParser(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.links: list[tuple[str, str]] = []
        self.snippets: list[str] = []
        self._mode = None  # "title" | "snippet"
        self._href = ""
        self._buf: list[str] = []

    def handle_starttag(self, tag, attrs):
        if tag != "a":
            return
        cls = dict(attrs).get("class", "")
        if "result__a" in cls:
            self._mode = "title"
            self._href = dict(attrs).get("href", "")
            self._buf = []
        elif "result__snippet" in cls:
            self._mode = "snippet"
            self._buf = []

    def handle_endtag(self, tag):
        if tag != "a":
            return
        if self._mode == "title":
            self.links.append(("".join(self._buf).strip(), self._href))
        elif self._mode == "snippet":
            self.snippets.append("".join(self._buf).strip())
        self._mode = None

    def handle_data(self, data):
        if self._mode:
            self._buf.append(data)

    def results(self) -> list[dict]:
        out: list[dict] = []
        for (title, href), snippet in zip(self.links, self.snippets):
            url = _clean_url(href)
            if not url:
                continue
            out.append({"title": title or url, "url": url, "snippet": snippet})
        return out


def _clean_url(href: str) -> str:
    if "uddg=" in href:
        qs = urllib.parse.parse_qs(urllib.parse.urlparse(href).query)
        uddg = qs.get("uddg", [""])[0]
        if uddg:
            return urllib.parse.unquote(uddg)
    return href


def search(query: str, max_results: int = 5) -> dict:
    if not isinstance(query, str) or not query.strip():
        return _err("web_search 需要 query")
    try:
        max_results = int(max_results or 5)
    except (TypeError, ValueError):
        max_results = 5
    max_results = min(max(max_results, 1), 10)

    url = f"{SEARCH_URL}?{urllib.parse.urlencode({'q': query})}"
    try:
        req = urllib.request.Request(url, headers={"User-Agent": _USER_AGENT})
        resp = urllib.request.urlopen(req, timeout=FETCH_TIMEOUT)
    except Exception as err:  # noqa: BLE001
        return _err(f"搜索失败：{err}")
    with resp:
        body = resp.read(MAX_FETCH_BYTES)
    html = body.decode("utf-8", "replace")
    p = _SearchParser()
    try:
        p.feed(html)
    except Exception:  # noqa: BLE001
        pass
    results = p.results()[:max_results]
    return {"content": json.dumps(results, ensure_ascii=False), "details": {"results": len(results)}}


# ------------------------------------------------------------------- tools
def build_web_tools() -> list[dict]:
    return [
        {
            "name": "web_fetch",
            "description": (
                "抓取一个 http(s) URL 并返回可读正文。HTML 会剥掉 script/style 转成纯文本；"
                "非 HTML 直接返回原文。结果默认截断到 20000 字符（可用 max_chars 调，上限 100000）。"
                "只用于抓取外部公开网页，不要抓 127.0.0.1/localhost 等本机或内网地址。"
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "url": {"type": "string", "description": "要抓取的 http/https URL"},
                    "max_chars": {"type": "number", "description": "返回的最大字符数，默认 20000"},
                },
                "required": ["url"],
            },
            "execute": lambda args, ctx: fetch(args.get("url"), args.get("max_chars")),
        },
        {
            "name": "web_search",
            "description": (
                "搜索网页，返回 [{title, url, snippet}] 列表。max_results 默认 5、上限 10。"
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "query": {"type": "string", "description": "搜索词"},
                    "max_results": {"type": "number", "description": "最多返回几条，默认 5"},
                },
                "required": ["query"],
            },
            "execute": lambda args, ctx: search(args.get("query"), args.get("max_results")),
        },
    ]
