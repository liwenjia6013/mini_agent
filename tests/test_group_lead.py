"""群「主 Agent」(lead) 用例：持久化 / 校验 / 路由 / prompt 注入 / UI 静态。

覆盖：create_group/load_group/save_meta 的 lead 往返；create/update 校验（非成员 400、
清空、踢人自动清、缺省 None 不变）；/api/groups/chat 无 @ 路由到 lead、无 lead 仍 400、
有 @ 不掺 lead；lead 的 system prompt 注入「主 Agent / delegate_work」；前端两个下拉与
sendGroup 放行静态断言。

无 API key：群聊走 fake-SSE（FakeLLM）。

    /Users/liaobuqi/DS Bot/.venv/bin/python tests/test_group_lead.py
"""
from __future__ import annotations

import json
import os
import shutil
import socket
import sys
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request

TESTS = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(TESTS)
sys.path.insert(0, ROOT)
sys.path.insert(0, TESTS)

from mini_agent import groups as groups_mod  # noqa: E402
from mini_agent import web, web_server  # noqa: E402
from test_mini_agent import FakeLLM, _delta  # noqa: E402

APP_JS = os.path.join(ROOT, "mini_agent", "web", "app.js")
INDEX_HTML = os.path.join(ROOT, "mini_agent", "web", "index.html")


def _answer(text: str) -> list[dict]:
    return [_delta({"content": text}), _delta({}, "stop")]


def _post(port: int, path: str, payload: dict, header: bool = True) -> tuple[int, dict]:
    req = urllib.request.Request(
        f"http://127.0.0.1:{port}{path}",
        data=json.dumps(payload).encode(),
        headers={"Content-Type": "application/json", **({"X-Mini-Agent": "1"} if header else {})},
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=15) as resp:
            return resp.status, json.loads(resp.read() or b"{}")
    except urllib.error.HTTPError as err:
        return err.code, json.loads(err.read() or b"{}")


def _get(port: int, path: str) -> tuple[int, dict]:
    try:
        with urllib.request.urlopen(f"http://127.0.0.1:{port}{path}", timeout=15) as resp:
            return resp.status, json.loads(resp.read() or b"{}")
    except urllib.error.HTTPError as err:
        return err.code, json.loads(err.read() or b"{}")


def _free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def _sse_frames(port: int, gid: str, since: int = 0, timeout: float = 30) -> list[dict]:
    url = f"http://127.0.0.1:{port}/api/groups/events?group={gid}&since={since}"
    frames: list[dict] = []
    with urllib.request.urlopen(url, timeout=timeout) as resp:
        for raw in resp:
            line = raw.decode().strip()
            if not line.startswith("data:"):
                continue
            frame = json.loads(line[5:].strip())
            if frame["type"] == "heartbeat":
                continue
            frames.append(frame)
            if frame["type"] == "stream_end":
                break
    return frames


def _wait_group_idle(port: int, gid: str, timeout: float = 30) -> bool:
    deadline = time.time() + timeout
    while time.time() < deadline:
        _, data = _get(port, f"/api/groups/get?id={gid}")
        if not data["group"]["running"]:
            return True
        time.sleep(0.02)
    return False


# ---------------------------------------------------------------- 领域层：持久化 / 校验 / prompt
class GroupLeadDomainTest(unittest.TestCase):
    def setUp(self):
        self.base = tempfile.mkdtemp()

    def tearDown(self):
        shutil.rmtree(self.base, ignore_errors=True)

    def _bots(self, *names):
        return [groups_mod.upsert_bot(self.base, {"name": n})[0] for n in names]

    def test_lead_persists_roundtrip(self):
        a, b = self._bots("Alice", "Bob")
        g = groups_mod.create_group(self.base, "g", [a["id"], b["id"]], "/w", lead=b["id"])
        self.assertEqual(g.lead, b["id"])
        self.assertEqual(g.info()["lead"], b["id"])

        g2 = groups_mod.load_group(self.base, g.id)   # 从磁盘读回（save_meta 已写）
        self.assertEqual(g2.lead, b["id"])
        self.assertEqual(g2.info()["lead"], b["id"])

        scan = groups_mod.scan_groups(self.base)
        self.assertEqual(scan[g.id]["lead"], b["id"])

    def test_create_lead_not_member_rejected(self):
        a, b = self._bots("Alice", "Bob")
        with self.assertRaises(groups_mod.GroupError) as cm:
            groups_mod.create_group(self.base, "g", [a["id"]], "/w", lead=b["id"])
        self.assertEqual(cm.exception.code, "bad_lead")
        self.assertEqual(cm.exception.status, 400)

    def test_create_lead_defaults_empty(self):
        a = self._bots("Alice")[0]
        g = groups_mod.create_group(self.base, "g", [a["id"]], "/w")
        self.assertEqual(g.lead, "")

    def test_update_lead_validation_clear_and_absent(self):
        a, b = self._bots("Alice", "Bob")
        g = groups_mod.create_group(self.base, "g", [a["id"], b["id"]], "/w", lead=a["id"])

        # 非成员 → bad_lead
        with self.assertRaises(groups_mod.GroupError) as cm:
            groups_mod.update_group(self.base, g.id, lead="b_deadbeef")
        self.assertEqual(cm.exception.code, "bad_lead")

        # 清空
        self.assertEqual(groups_mod.update_group(self.base, g.id, lead="").lead, "")
        # 改设为 b
        self.assertEqual(groups_mod.update_group(self.base, g.id, lead=b["id"]).lead, b["id"])

        # lead=None（缺省）→ 不变
        g2 = groups_mod.update_group(self.base, g.id, name="改名")
        self.assertEqual(g2.lead, b["id"])

        # 更新 members 把 lead 踢掉 → 自动清 ""
        g3 = groups_mod.update_group(self.base, g.id, member_ids=[a["id"]])
        self.assertEqual(g3.lead, "")

    def test_prompt_lead_injection(self):
        a, b = self._bots("Alice", "Bob")
        mn = {a["id"]: "Alice", b["id"]: "Bob"}

        lead_msgs = groups_mod.build_member_messages(a, mn, [], lead=a["id"])
        self.assertIn("主 Agent", lead_msgs[0]["content"])
        self.assertIn("delegate_work", lead_msgs[0]["content"])

        other_msgs = groups_mod.build_member_messages(b, mn, [], lead=a["id"])
        self.assertNotIn("主 Agent", other_msgs[0]["content"])
        self.assertNotIn("delegate_work", other_msgs[0]["content"])

        no_lead = groups_mod.build_member_messages(a, mn, [], lead="")
        self.assertNotIn("主 Agent", no_lead[0]["content"])

    def test_preamble_lead_branch(self):
        a, b = self._bots("Alice", "Bob")
        mn = {a["id"]: "Alice", b["id"]: "Bob"}
        self.assertIn("delegate_work", groups_mod._group_preamble(a, mn, lead=a["id"]))
        self.assertNotIn("主 Agent", groups_mod._group_preamble(b, mn, lead=a["id"]))
        self.assertNotIn("主 Agent", groups_mod._group_preamble(a, mn, lead=""))


# ---------------------------------------------------------------- web：路由 / create / update
class GroupLeadWebTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.settings_path = os.path.join(self.tmp.name, "settings.json")
        self.sessions_dir = os.path.join(self.tmp.name, "sessions")
        web.SETTINGS_PATH = self.settings_path
        web.SESSIONS_DIR = self.sessions_dir
        web._disk_meta.clear()
        with web._sessions_lock:
            web._sessions.clear()
        with web._groups_lock:
            web._groups.clear()
        web._groups_meta.clear()
        self.fake = FakeLLM([_answer("default")])
        with open(self.settings_path, "w", encoding="utf-8") as fh:
            json.dump({"base_url": self.fake.base_url, "api_key": "test", "model": "fake"}, fh)
        self.port = _free_port()
        self.server = web_server.serve("127.0.0.1", self.port, self.tmp.name)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()
        self.fake.close()
        with web._sessions_lock:
            web._sessions.clear()
        with web._groups_lock:
            web._groups.clear()
        web._groups_meta.clear()
        web._disk_meta.clear()
        web.SETTINGS_PATH = os.path.expanduser("~/.mini_agent/settings.json")
        web.SESSIONS_DIR = os.path.join(os.path.dirname(web.SETTINGS_PATH), "sessions")
        self.tmp.cleanup()

    def _create_bot(self, name: str, **kw) -> dict:
        status, body = _post(self.port, "/api/bots", {"name": name, **kw})
        self.assertEqual(status, 200, body)
        return body["bot"]

    def _mk_group(self, name: str, members: list[str], lead=None) -> dict:
        payload = {"name": name, "members": members}
        if lead is not None:
            payload["lead"] = lead
        status, body = _post(self.port, "/api/groups", payload)
        self.assertEqual(status, 201, body)
        return body["group"]

    def test_no_mentions_with_lead_routes_to_lead(self):
        a = self._create_bot("Alice")
        b = self._create_bot("Bob")
        grp = self._mk_group("g", [a["id"], b["id"]], lead=b["id"])
        self.assertEqual(grp["lead"], b["id"])

        self.fake.scripts = [_answer("lead answered")]
        status, body = _post(self.port, "/api/groups/chat", {"group": grp["id"], "prompt": "hi", "mentions": []})
        self.assertEqual(status, 202, body)

        frames = _sse_frames(self.port, grp["id"])
        user = next(f for f in frames if f["type"] == "user")
        self.assertEqual(user["mentions"], [b["id"]], "无 @ 时 user 事件应记录路由后的 [lead]")
        speaker = next(f for f in frames if f["type"] == "speaker_start")
        self.assertEqual(speaker["actor"], b["id"], "实际发言的应是 lead")
        # lead 的 system prompt 注入主 Agent 提示
        self.assertIn("主 Agent", self.fake.requests[-1]["body"]["messages"][0]["content"])

    def test_no_mentions_without_lead_400(self):
        a = self._create_bot("Alice")
        grp = self._mk_group("g", [a["id"]])   # 未设 lead
        status, body = _post(self.port, "/api/groups/chat", {"group": grp["id"], "prompt": "hi", "mentions": []})
        self.assertEqual(status, 400)
        self.assertEqual(body.get("code"), "no_mentions")

    def test_mentions_do_not_inject_lead(self):
        a = self._create_bot("Alice")
        b = self._create_bot("Bob")
        grp = self._mk_group("g", [a["id"], b["id"]], lead=b["id"])

        self.fake.scripts = [_answer("alice speaks")]
        status, body = _post(self.port, "/api/groups/chat", {"group": grp["id"], "prompt": "hi", "mentions": [a["id"]]})
        self.assertEqual(status, 202, body)

        frames = _sse_frames(self.port, grp["id"])
        user = next(f for f in frames if f["type"] == "user")
        self.assertEqual(user["mentions"], [a["id"]], "有 @ 时不掺 lead")
        speaker = next(f for f in frames if f["type"] == "speaker_start")
        self.assertEqual(speaker["actor"], a["id"])
        # 被 @ 的不是 lead，其 prompt 不含主 Agent 提示
        self.assertNotIn("主 Agent", self.fake.requests[-1]["body"]["messages"][0]["content"])

    def test_create_lead_validation_http(self):
        a = self._create_bot("Alice")
        b = self._create_bot("Bob")
        status, body = _post(self.port, "/api/groups", {"name": "g", "members": [a["id"]], "lead": b["id"]})
        self.assertEqual(status, 400)
        self.assertEqual(body.get("code"), "bad_lead")

    def test_update_lead_http(self):
        a = self._create_bot("Alice")
        b = self._create_bot("Bob")
        grp = self._mk_group("g", [a["id"], b["id"]])
        gid = grp["id"]

        status, body = _post(self.port, "/api/groups/update", {"id": gid, "lead": b["id"]})
        self.assertEqual(status, 200, body)
        self.assertEqual(body["group"]["lead"], b["id"])

        _, body2 = _post(self.port, "/api/groups/update", {"id": gid, "lead": ""})
        self.assertEqual(body2["group"]["lead"], "")

        status, body3 = _post(self.port, "/api/groups/update", {"id": gid, "lead": "b_deadbeef"})
        self.assertEqual(status, 400)
        self.assertEqual(body3.get("code"), "bad_lead")

        # body 缺 lead key → 不变（先设回 b，再只改 name）
        _post(self.port, "/api/groups/update", {"id": gid, "lead": b["id"]})
        _, body4 = _post(self.port, "/api/groups/update", {"id": gid, "name": "renamed"})
        self.assertEqual(body4["group"]["lead"], b["id"])


# ---------------------------------------------------------------- 前端静态
class FrontendStaticTest(unittest.TestCase):
    def test_index_html_lead_pickers(self):
        with open(INDEX_HTML, encoding="utf-8") as fh:
            src = fh.read()
        self.assertIn('id="groupLeadPick"', src)   # 建群表单
        self.assertIn('id="groupLeadSel"', src)    # 群聊顶部

    def test_app_js_lead_wiring(self):
        with open(APP_JS, encoding="utf-8") as fh:
            src = fh.read()
        self.assertIn("groupLead: \"\"", src)                 # state 初值
        self.assertIn("function changeGroupLead", src)         # 改 lead 处理器
        self.assertIn("member-lead", src)                      # 「主」徽标
        self.assertIn('id === state.groupLead ? \'<span class="member-lead">主</span>\'', src)
        self.assertIn("if (!mentions.length && !state.groupLead)", src)  # 有 lead 时放行空 mentions
        self.assertIn("不 @ 时由主 Agent 接", src)             # 占位符
        self.assertIn("function renderLeadSel", src)


if __name__ == "__main__":
    unittest.main(verbosity=2)
