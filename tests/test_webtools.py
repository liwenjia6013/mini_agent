"""联网工具（web_fetch / web_search）用例。全部 mock urllib，不真联网。

    /Users/liaobuqi/DS Bot/.venv/bin/python tests/test_webtools.py
"""
from __future__ import annotations

import json
import os
import shutil
import sys
import tempfile
import threading
import unittest
import urllib.error
from unittest import mock

TESTS = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(TESTS)
sys.path.insert(0, ROOT)

from mini_agent import groups as groups_mod, web, webtools  # noqa: E402
from mini_agent.tools import TOOL_NAMES  # noqa: E402
from test_mini_agent import FakeLLM, _delta  # noqa: E402


class _FakeResp:
    def __init__(self, body: bytes, content_type="text/html; charset=utf-8", status=200):
        self._body = body
        self.headers = {"Content-Type": content_type}
        self.status = status

    def read(self, n=-1):
        if n == -1:
            data, self._body = self._body, b""
            return data
        data, self._body = self._body[:n], self._body[n:]
        return data

    def getcode(self):
        return self.status

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


def _answer(text):
    return [_delta({"content": text}), _delta({}, "stop")]


# ---------------------------------------------------------------- HTML → text
class HtmlToTextTest(unittest.TestCase):
    def test_strips_script_style_and_blocks(self):
        html = b"<html><body><h1>\xe6\xa0\x87\xe9\xa2\x98</h1><p>\xe6\xae\xb5\xe8\x90\xbd</p>" \
               b"<script>var x=1;</script><style>body{color:red}</style><div>\xe5\x9d\x97</div></body></html>"
        text = webtools.html_to_text(html, "utf-8")
        self.assertIn("标题", text)
        self.assertIn("段落", text)
        self.assertIn("块", text)
        self.assertNotIn("var x=1", text)
        self.assertNotIn("body{color", text)

    def test_charset_from_meta(self):
        body = b'<meta charset="gbk">\xb2\xe2\xca\xd4'  # gbk 编码的「测试」
        text = webtools.html_to_text(body, None)
        self.assertEqual(text, "测试")

    def test_malformed_html_no_crash(self):
        text = webtools.html_to_text(b"<div>unclosed <p>hello", "utf-8")
        self.assertIn("hello", text)


# ---------------------------------------------------------------- fetch
class FetchTest(unittest.TestCase):
    def _mock(self, body, content_type="text/html; charset=utf-8", status=200):
        return mock.patch.object(webtools.urllib.request, "urlopen",
                                 return_value=_FakeResp(body, content_type, status))

    def test_fetch_html(self):
        html = b"<html><body><p>hello world</p></body></html>"
        with self._mock(html):
            res = webtools.fetch("http://example.com")
        self.assertNotIn("isError", res)
        self.assertIn("hello world", res["content"])
        self.assertEqual(res["details"]["status"], 200)

    def test_fetch_non_html(self):
        with self._mock(b"plain text here", content_type="text/plain"):
            res = webtools.fetch("http://example.com/x.txt")
        self.assertNotIn("isError", res)
        self.assertIn("plain text here", res["content"])

    def test_fetch_max_chars_truncation(self):
        html = b"<p>" + b"x" * 5000 + b"</p>"
        with self._mock(html):
            res = webtools.fetch("http://example.com", max_chars=10)
        self.assertNotIn("isError", res)
        self.assertEqual(len(res["content"].replace("\n[…truncated]", "")), 10)
        self.assertIn("[…truncated]", res["content"])
        self.assertTrue(res["details"]["truncated"])

    def test_fetch_scheme_reject(self):
        res = webtools.fetch("file:///etc/passwd")
        self.assertTrue(res["isError"])
        self.assertIn("协议", res["content"])

    def test_fetch_empty_url(self):
        res = webtools.fetch("")
        self.assertTrue(res["isError"])

    def test_fetch_http_error(self):
        err = urllib.error.HTTPError("http://x", 404, "Not Found", None, None)
        with mock.patch.object(webtools.urllib.request, "urlopen", side_effect=err):
            res = webtools.fetch("http://example.com")
        self.assertTrue(res["isError"])
        self.assertIn("404", res["content"])

    def test_fetch_network_error(self):
        with mock.patch.object(webtools.urllib.request, "urlopen", side_effect=Exception("boom")):
            res = webtools.fetch("http://example.com")
        self.assertTrue(res["isError"])
        self.assertIn("抓取失败", res["content"])

    def test_fetch_status_400_path(self):
        with self._mock(b"", status=404):
            res = webtools.fetch("http://example.com")
        self.assertTrue(res["isError"])
        self.assertIn("404", res["content"])


# ---------------------------------------------------------------- search
class SearchTest(unittest.TestCase):
    DDG_HTML = (
        b'<a class="result__a" href="//duckduckgo.com/l/?uddg=https%3A%2F%2Fexample.com">Example</a>'
        b'<a class="result__snippet" href="//duckduckgo.com/l/?uddg=https%3A%2F%2Fexample.com">snippet one</a>'
        b'<a class="result__a" href="//duckduckgo.com/l/?uddg=https%3A%2F%2Ffoo.com">Foo</a>'
        b'<a class="result__snippet" href="//duckduckgo.com/l/?uddg=https%3A%2F%2Ffoo.com">snippet two</a>'
    )

    def test_search_parses_ddg(self):
        with mock.patch.object(webtools.urllib.request, "urlopen", return_value=_FakeResp(self.DDG_HTML)):
            res = webtools.search("test")
        self.assertNotIn("isError", res)
        results = json.loads(res["content"])
        self.assertEqual(len(results), 2)
        self.assertEqual(results[0]["title"], "Example")
        self.assertEqual(results[0]["url"], "https://example.com")  # uddg 解包
        self.assertEqual(results[0]["snippet"], "snippet one")

    def test_search_empty_query(self):
        res = webtools.search("")
        self.assertTrue(res["isError"])

    def test_search_network_error(self):
        with mock.patch.object(webtools.urllib.request, "urlopen", side_effect=Exception("boom")):
            res = webtools.search("test")
        self.assertTrue(res["isError"])
        self.assertIn("搜索失败", res["content"])

    def test_search_no_results_returns_empty(self):
        with mock.patch.object(webtools.urllib.request, "urlopen", return_value=_FakeResp(b"<html>nothing</html>")):
            res = webtools.search("test")
        self.assertNotIn("isError", res)
        self.assertEqual(json.loads(res["content"]), [])

    def test_search_max_results_clamped(self):
        with mock.patch.object(webtools.urllib.request, "urlopen", return_value=_FakeResp(self.DDG_HTML)):
            res = webtools.search("test", max_results=99)
        self.assertNotIn("isError", res)
        self.assertLessEqual(json.loads(res["content"]).__len__(), 10)


# ---------------------------------------------------------------- 工具 / 挂载
class WebToolsMountingTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self._orig_settings = web.SETTINGS_PATH
        self._orig_sessions_dir = web.SESSIONS_DIR
        web.SETTINGS_PATH = os.path.join(self.tmp, "settings.json")
        web.SESSIONS_DIR = os.path.join(self.tmp, "sessions")
        web._disk_meta.clear()
        with web._sessions_lock:
            web._sessions.clear()
        with web._groups_lock:
            web._groups.clear()

    def tearDown(self):
        with web._sessions_lock:
            web._sessions.clear()
        with web._groups_lock:
            web._groups.clear()
        web._disk_meta.clear()
        web.SETTINGS_PATH = self._orig_settings
        web.SESSIONS_DIR = self._orig_sessions_dir
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_web_tool_names_and_schema(self):
        self.assertEqual(webtools.WEB_TOOL_NAMES, ("web_search", "web_fetch"))
        tools = {t["name"]: t for t in webtools.build_web_tools()}
        self.assertEqual(set(tools), {"web_search", "web_fetch"})
        self.assertEqual(tools["web_fetch"]["parameters"]["required"], ["url"])
        self.assertEqual(tools["web_search"]["parameters"]["required"], ["query"])

    def test_main_session_has_web_tools(self):
        session = web._new_session(self.tmp)
        names = [t["name"] for t in session.agent.tools]
        for n in ("web_search", "web_fetch"):
            self.assertIn(n, names)
        self.assertEqual(len(names), len(set(names)))

    def test_group_run_bot_has_web_tools(self):
        gs = groups_mod.GroupSession(self.tmp, "g_12345678", "g", "/w", ["b_aaaaaaaa"], created=1.0)
        bot = {"id": "b_aaaaaaaa", "name": "甲", "role": "", "system_prompt": "", "skills": []}
        fake = FakeLLM([_answer("ok")])
        run_context = {
            "model": {"base_url": fake.base_url, "api_key": "k", "model": "m"},
            "tools": [{"name": "read", "description": "", "parameters": {}, "execute": lambda a, c: {}}],
            "max_turns": 5, "context_window": 65536, "summarize": False,
        }
        try:
            gs._run_bot(bot, {"b_aaaaaaaa": "甲"}, [], "hi", run_context, [])
            names = [t["name"] for t in gs._current_agent.tools]
        finally:
            fake.close()
        for n in ("web_search", "web_fetch"):
            self.assertIn(n, names)

    def test_tool_names_still_seven(self):
        self.assertEqual(len(TOOL_NAMES), 7)
        for n in ("web_search", "web_fetch"):
            self.assertNotIn(n, TOOL_NAMES)


if __name__ == "__main__":
    unittest.main(verbosity=2)
