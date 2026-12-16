"""Checks the model-list feature: {base}/models derivation, the tolerant parser, and
GET /api/models never turning a bad gateway into a 500.  No API key, no real endpoint.

    python tests/test_models.py
"""
from __future__ import annotations

import json
import os
import socket
import sys
import tempfile
import threading
import unittest
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

TESTS = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.dirname(TESTS))
sys.path.insert(0, TESTS)

from mini_agent import llm, web, web_server  # noqa: E402


class FakeModels:
    """A /v1/models endpoint with switchable failure modes."""

    def __init__(self, mode: str = "ok"):
        self.mode = mode
        self.seen_auth: str | None = None
        outer = self

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self):  # noqa: N802
                outer.seen_auth = self.headers.get("Authorization")
                if outer.mode == "http_error":
                    body = b"upstream exploded"
                    self.send_response(500)
                elif outer.mode == "not_json":
                    body = b"<html>not a gateway</html>"
                    self.send_response(200)
                elif outer.mode == "missing":
                    body = b"not found"
                    self.send_response(404)
                else:
                    body = json.dumps(
                        {"data": [{"id": "fake-a"}, {"id": "fake-b"}]}
                    ).encode()
                    self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *args):  # keep the test output clean
                pass

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.port = self.server.server_port
        self.base_url = f"http://127.0.0.1:{self.port}/v1"

    def close(self):
        self.server.shutdown()
        self.server.server_close()


def _free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


class UrlAndParseTest(unittest.TestCase):
    """Pure pieces: where we point, and how we read the answer."""

    def test_models_url_from_every_base_url_shape(self):
        cases = {
            "https://api.openai.com/v1": "https://api.openai.com/v1/models",
            "https://api.openai.com/v1/": "https://api.openai.com/v1/models",
            "api.openai.com/v1": "https://api.openai.com/v1/models",
            # A complete chat URL still resolves: strip that suffix, then append /models.
            "https://x.test/v1/chat/completions": "https://x.test/v1/models",
            # A base with no /v1 attaches /models to exactly what the user typed — we do
            # not invent a /v1 segment they never wrote (DeepSeek serves /models this way).
            "https://api.deepseek.com": "https://api.deepseek.com/models",
        }
        for given, want in cases.items():
            self.assertEqual(llm.models_url(given), want, given)

    def test_model_ids_reads_three_shapes(self):
        self.assertEqual(llm._model_ids({"data": [{"id": "a"}, {"id": "b"}]}), ["a", "b"])
        self.assertEqual(llm._model_ids({"models": [{"id": "a"}, {"name": "b"}]}), ["a", "b"])
        self.assertEqual(llm._model_ids(["a", "b"]), ["a", "b"])

    def test_model_ids_dedupes_and_drops_junk(self):
        payload = {"data": [{"id": "a"}, {"id": "a"}, {"nope": 1}, {"id": ""}, "b", 7]}
        self.assertEqual(llm._model_ids(payload), ["a", "b"])

    def test_model_ids_rejects_unknown_shape(self):
        with self.assertRaises(RuntimeError):
            llm._model_ids({"what": "is this"})
        with self.assertRaises(RuntimeError):
            llm._model_ids("just a string")

    def test_list_models_requires_a_key(self):
        with self.assertRaises(RuntimeError):
            llm.list_models({"base_url": "https://x.test/v1", "api_key": ""})

    def test_timeout_is_capped_at_ten_seconds(self):
        """The settings drawer waits on this call; a 600s default would freeze it."""
        captured: dict = {}

        class Response:
            def read(self):
                return b'{"data": []}'

            def close(self):
                pass

        original = llm.urllib.request.urlopen

        def fake_urlopen(req, timeout=None):
            captured["timeout"] = timeout
            captured["url"] = req.full_url
            return Response()

        llm.urllib.request.urlopen = fake_urlopen
        try:
            llm.list_models({"base_url": "https://x.test/v1", "api_key": "k", "timeout": 600})
        finally:
            llm.urllib.request.urlopen = original

        self.assertLessEqual(captured["timeout"], 10)
        self.assertEqual(captured["url"], "https://x.test/v1/models")


class ApiModelsTest(unittest.TestCase):
    """End to end over HTTP: the real server answers /api/models for every failure mode."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.port = _free_port()
        self.settings_path = os.path.join(self.tmp.name, "settings.json")
        web.SETTINGS_PATH = self.settings_path
        web.SESSIONS_DIR = os.path.join(self.tmp.name, "sessions")
        web._disk_meta.clear()
        self.fake = FakeModels()
        self._write_settings(self.fake.base_url, "test-key")
        self.server = web_server.serve("127.0.0.1", self.port, self.tmp.name)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()
        self.fake.close()
        with web._sessions_lock:
            web._sessions.clear()
        web.SETTINGS_PATH = os.path.expanduser("~/.mini_agent/settings.json")
        web.SESSIONS_DIR = os.path.join(os.path.dirname(web.SETTINGS_PATH), "sessions")
        web._disk_meta.clear()
        self.tmp.cleanup()

    def _write_settings(self, base_url: str, api_key: str, model: str = "fake-a"):
        with open(self.settings_path, "w", encoding="utf-8") as fh:
            json.dump({"base_url": base_url, "api_key": api_key, "model": model}, fh)

    def _get(self) -> tuple[int, dict]:
        with urllib.request.urlopen(f"http://127.0.0.1:{self.port}/api/models", timeout=20) as resp:
            return resp.status, json.loads(resp.read())

    def test_lists_models_and_sends_the_bearer_token(self):
        status, data = self._get()
        self.assertEqual(status, 200)
        self.assertTrue(data["ok"])
        self.assertEqual(data["models"], ["fake-a", "fake-b"])
        self.assertEqual(data["current"], "fake-a")
        self.assertEqual(self.fake.seen_auth, "Bearer test-key")

    def test_never_leaks_the_key(self):
        _, data = self._get()
        self.assertNotIn("test-key", json.dumps(data))

    def test_without_a_key_it_says_so_instead_of_failing(self):
        self._write_settings(self.fake.base_url, "")
        status, data = self._get()
        self.assertEqual(status, 200)
        self.assertFalse(data["ok"])
        self.assertEqual(data["code"], "no_key")
        self.assertIsNone(self.fake.seen_auth)

    def test_http_error_is_a_message_not_a_500(self):
        self.fake.mode = "http_error"
        status, data = self._get()
        self.assertEqual(status, 200)
        self.assertFalse(data["ok"])
        self.assertEqual(data["code"], "request_failed")
        self.assertIn("500", data["error"])

    def test_a_gateway_that_answers_html_is_bad_response(self):
        self.fake.mode = "not_json"
        status, data = self._get()
        self.assertEqual(status, 200)
        self.assertFalse(data["ok"])
        self.assertEqual(data["code"], "bad_response")

    def test_missing_models_route_stays_a_message(self):
        self.fake.mode = "missing"
        status, data = self._get()
        self.assertEqual(status, 200)
        self.assertFalse(data["ok"])
        self.assertEqual(data["code"], "request_failed")

    def test_unreachable_endpoint_stays_a_message(self):
        self._write_settings("http://127.0.0.1:1/v1", "k")
        status, data = self._get()
        self.assertEqual(status, 200)
        self.assertFalse(data["ok"])
        self.assertEqual(data["code"], "request_failed")

    def test_the_saved_model_is_always_reported_even_when_the_list_differs(self):
        self._write_settings(self.fake.base_url, "test-key", model="not-served-here")
        _, data = self._get()
        self.assertTrue(data["ok"])
        self.assertEqual(data["current"], "not-served-here")
        self.assertNotIn("not-served-here", data["models"])


if __name__ == "__main__":
    unittest.main(verbosity=2)
