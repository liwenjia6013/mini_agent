"""Bot 模式（多 agent 群聊）用例：bot/群 CRUD、@mention 路由、每 bot 上下文、
事件 actor/顺序/seq、SSE 重连、持久化、并发/abort、审批、CSRF、Windows 路径安全。

无 API key：群聊走 fake-SSE（FakeLLM），无 key 也能跑。

    /Users/liaobuqi/DS Bot/.venv/bin/python tests/test_groups.py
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
from unittest import mock

TESTS = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.dirname(TESTS))
sys.path.insert(0, TESTS)

from mini_agent import groups as groups_mod  # noqa: E402
from mini_agent import web, web_server  # noqa: E402
from test_mini_agent import FakeLLM, _delta  # noqa: E402


def _answer(text: str) -> list[dict]:
    return [_delta({"content": text}), _delta({}, "stop")]


def _bash_scripts(command: str, answer: str) -> list[list[dict]]:
    """Two turns: ask bash, then a plain answer."""
    return [
        [_delta({"tool_calls": [{"index": 0, "id": "c1",
                                 "function": {"name": "bash", "arguments": json.dumps({"command": command})}}]}),
         _delta({}, "tool_calls")],
        [_delta({"content": answer}), _delta({}, "stop")],
    ]


def _bot(name, role="", system_prompt="", i=0):
    return {"id": f"b_{i:08x}", "name": name, "role": role, "system_prompt": system_prompt}


# ---------------------------------------------------------------- 领域层纯函数
class GroupDomainTest(unittest.TestCase):
    def setUp(self):
        self.base = tempfile.mkdtemp()

    def tearDown(self):
        shutil.rmtree(self.base, ignore_errors=True)

    def test_build_member_messages_own_vs_others(self):
        bot_a = _bot("Alice", role="设计师", system_prompt="你是 Alice 的人设", i=0)
        member_names = {"b_00000000": "Alice", "b_00000001": "Bob"}
        events = [
            {"type": "user", "actor": "user", "text": "hi"},
            {"type": "speaker_start", "actor": "b_00000001", "name": "Bob"},
            {"type": "text_delta", "text": "hello from bob", "actor": "b_00000001"},
            {"type": "speaker_end", "actor": "b_00000001"},
            {"type": "speaker_start", "actor": "b_00000000", "name": "Alice"},
            {"type": "text_delta", "text": "hello from alice", "actor": "b_00000000"},
            {"type": "speaker_end", "actor": "b_00000000"},
        ]
        msgs = groups_mod.build_member_messages(bot_a, member_names, events)
        self.assertEqual(msgs[0]["role"], "system")
        self.assertIn("你是 Alice 的人设", msgs[0]["content"])      # persona
        self.assertIn("成员有：Alice、Bob", msgs[0]["content"])     # 成员名
        self.assertIn("设计师", msgs[0]["content"])                 # role
        self.assertEqual(msgs[1], {"role": "user", "content": "hi"})            # user → user
        self.assertEqual(msgs[2], {"role": "user", "content": "[Bob] hello from bob"})  # 别人 → 前缀
        self.assertEqual(msgs[3], {"role": "assistant", "content": "hello from alice"})  # 自己 → assistant

    def test_build_member_messages_trailing_speaker(self):
        bot_a = _bot("Alice", i=0)
        member_names = {"b_00000000": "Alice", "b_00000001": "Bob"}
        events = [
            {"type": "user", "actor": "user", "text": "hi"},
            {"type": "speaker_start", "actor": "b_00000001", "name": "Bob"},
            {"type": "text_delta", "text": "unfinished", "actor": "b_00000001"},
        ]
        msgs = groups_mod.build_member_messages(bot_a, member_names, events)
        # 半截日志：没有 speaker_end 也按别人说的话收尾
        self.assertEqual(msgs[-1], {"role": "user", "content": "[Bob] unfinished"})

    def test_bot_crud_and_validation(self):
        bot, bots = groups_mod.upsert_bot(self.base, {"name": "Alice"})
        self.assertTrue(bot["id"].startswith("b_"))
        self.assertEqual(len(bot["id"]), 10)  # b_ + 8 hex
        self.assertIn(bot["color"], groups_mod.BOT_COLORS)

        # 空名 / 含空白 / 超 24 字 / 重名
        for bad in ("", "   ", "a b", "x" * 25):
            with self.assertRaises(groups_mod.GroupError) as cm:
                groups_mod.upsert_bot(self.base, {"name": bad})
            self.assertEqual(cm.exception.code, "bad_name", bad)
        with self.assertRaises(groups_mod.GroupError) as cm:
            groups_mod.upsert_bot(self.base, {"name": "Alice"})
        self.assertEqual(cm.exception.code, "duplicate_name")

        # 更新
        bot2, bots2 = groups_mod.upsert_bot(self.base, {"id": bot["id"], "name": "Alicia"})
        self.assertEqual(bot2["name"], "Alicia")
        self.assertEqual([b["name"] for b in bots2], ["Alicia"])

        # 删除
        self.assertEqual(groups_mod.delete_bot(self.base, bot["id"]), [])
        with self.assertRaises(groups_mod.GroupError) as cm:
            groups_mod.delete_bot(self.base, bot["id"])
        self.assertEqual((cm.exception.code, cm.exception.status), ("not_found", 404))
        with self.assertRaises(groups_mod.GroupError) as cm:
            groups_mod.delete_bot(self.base, "../evil")
        self.assertEqual(cm.exception.code, "bad_id")

    def test_bot_persists_to_disk(self):
        bot, _ = groups_mod.upsert_bot(self.base, {"name": "Alice", "role": "设计师"})
        self.assertTrue(os.path.isfile(os.path.join(self.base, "bots.json")))
        loaded = groups_mod.load_bots(self.base)
        self.assertEqual(loaded[0]["id"], bot["id"])
        self.assertEqual(loaded[0]["name"], "Alice")

    def test_group_crud_and_validation(self):
        a, _ = groups_mod.upsert_bot(self.base, {"name": "Alice"})
        b, _ = groups_mod.upsert_bot(self.base, {"name": "Bob"})

        # 空名
        with self.assertRaises(groups_mod.GroupError) as cm:
            groups_mod.create_group(self.base, "  ", [a["id"]], "/w")
        self.assertEqual(cm.exception.code, "empty_name")
        # members 非数组 / 空
        for bad in ("notalist", [], None):
            with self.assertRaises(groups_mod.GroupError) as cm:
                groups_mod.create_group(self.base, "g", bad, "/w")
            self.assertEqual(cm.exception.code, "bad_members", bad)
        # >4（在存在性检查之前就拒绝）
        five = [f"b_{i:08x}" for i in range(5)]
        with self.assertRaises(groups_mod.GroupError) as cm:
            groups_mod.create_group(self.base, "g", five, "/w")
        self.assertEqual(cm.exception.code, "too_many_members")
        # 成员不存在
        with self.assertRaises(groups_mod.GroupError) as cm:
            groups_mod.create_group(self.base, "g", [a["id"], "b_deadbeef"], "/w")
        self.assertEqual(cm.exception.code, "bad_members")
        # 去重保序
        g = groups_mod.create_group(self.base, "g", [b["id"], a["id"], b["id"]], "/w")
        self.assertEqual(g.members, [b["id"], a["id"]])
        self.assertTrue(g.id.startswith("g_"))

        # 更新
        g2 = groups_mod.update_group(self.base, g.id, name="改名", member_ids=[a["id"]])
        self.assertEqual(g2.name, "改名")
        self.assertEqual(g2.members, [a["id"]])

    def test_group_path_safety(self):
        for bad in ("g_../evil", "../x", "g_ZZZZZZZZ", "g_1234567", "g_123456789", "a/b", "C:\\x", ""):
            self.assertIsNone(groups_mod.load_group(self.base, bad), bad)
            self.assertFalse(groups_mod.delete_group(self.base, bad), bad)

    def test_group_persistence_domain(self):
        a, _ = groups_mod.upsert_bot(self.base, {"name": "Alice"})
        g = groups_mod.create_group(self.base, "g1", [a["id"]], "/w")
        gid = g.id
        g.record({"type": "user", "actor": "user", "text": "hi", "mentions": [a["id"]]})

        g2 = groups_mod.load_group(self.base, gid)
        self.assertEqual(g2.name, "g1")
        self.assertEqual(g2.members, [a["id"]])
        self.assertEqual([e["type"] for e in g2.events], ["user"])

        meta = groups_mod.scan_groups(self.base)
        self.assertIn(gid, meta)
        self.assertEqual(meta[gid]["name"], "g1")

    def test_preamble_mentions_relay(self):
        bot = _bot("Alice", i=0)
        names = {"b_00000000": "Alice", "b_00000001": "Bob"}
        p = groups_mod._group_preamble(bot, names)
        self.assertIn("@", p)
        self.assertIn("接着回答", p)
        msgs = groups_mod.build_member_messages(bot, names, [])
        self.assertIn("接着回答", msgs[0]["content"])


class MentionTargetsTest(unittest.TestCase):
    def test_chinese_names(self):
        names = {"b_1": "小明", "b_2": "阿强"}
        self.assertEqual(groups_mod.mention_targets("@小明 你来", names), ["b_1"])
        self.assertEqual(groups_mod.mention_targets("@阿强", names), ["b_2"])

    def test_longest_first(self):
        names = {"b_1": "小", "b_2": "小明"}
        self.assertEqual(groups_mod.mention_targets("@小明", names), ["b_2"], "@小明 不能被 @小 吞")
        self.assertEqual(groups_mod.mention_targets("@小 你好", names), ["b_1"])

    def test_boundary(self):
        names = {"b_1": "Alice", "b_2": "Bob"}
        self.assertEqual(groups_mod.mention_targets("@Alice 说句话", names), ["b_1"])  # 空白
        self.assertEqual(groups_mod.mention_targets("@Alice。继续", names), ["b_1"])    # 中文标点
        self.assertEqual(groups_mod.mention_targets("你好@Alice", names), ["b_1"])       # 前面无需边界
        self.assertEqual(groups_mod.mention_targets("@Alicex", names), [], "@Alicex 不应匹配 Alice")

    def test_dedup_order(self):
        names = {"b_1": "Alice", "b_2": "Bob", "b_3": "Carol"}
        self.assertEqual(groups_mod.mention_targets("@Bob 再 @Alice 又 @Bob", names), ["b_2", "b_1"])

    def test_ignores_non_member_and_empty(self):
        names = {"b_1": "Alice"}
        self.assertEqual(groups_mod.mention_targets("@Nobody", names), [])
        self.assertEqual(groups_mod.mention_targets("", names), [])
        self.assertEqual(groups_mod.mention_targets("没有 @", names), [])


# ---------------------------------------------------------------- HTTP 工具
def _free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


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


class GroupWebTest(unittest.TestCase):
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

    # ---- helpers
    def _create_bot(self, name: str, **kw) -> dict:
        status, body = _post(self.port, "/api/bots", {"name": name, **kw})
        self.assertEqual(status, 200, body)
        return body["bot"]

    def _create_group(self, name: str, members: list[str]) -> str:
        status, body = _post(self.port, "/api/groups", {"name": name, "members": members})
        self.assertEqual(status, 201, body)
        return body["group"]["id"]

    # ---- CSRF
    def test_csrf_guards_group_posts(self):
        cases = [
            ("/api/bots", {"name": "x"}),
            ("/api/bots/delete", {"id": "b_00000000"}),
            ("/api/groups", {"name": "g", "members": []}),
            ("/api/groups/update", {"id": "g_00000000"}),
            ("/api/groups/delete", {"id": "g_00000000"}),
            ("/api/groups/chat", {"group": "g_00000000", "prompt": "x", "mentions": []}),
            ("/api/groups/approve", {"group": "g_00000000", "rid": "r", "allow": True}),
            ("/api/groups/abort", {"group": "g_00000000"}),
        ]
        for path, payload in cases:
            self.assertEqual(_post(self.port, path, payload, header=False)[0], 403, path)

    # ---- bots CRUD over HTTP
    def test_bots_crud_over_http(self):
        bot = self._create_bot("米设", role="设计师")
        self.assertTrue(bot["id"].startswith("b_"))

        status, body = _get(self.port, "/api/bots")
        self.assertEqual(status, 200)
        self.assertEqual([b["name"] for b in body["bots"]], ["米设"])

        # 更新
        status, body = _post(self.port, "/api/bots", {"id": bot["id"], "name": "米开"})
        self.assertEqual(status, 200)
        self.assertEqual(body["bot"]["name"], "米开")

        # 删除
        status, body = _post(self.port, "/api/bots/delete", {"id": bot["id"]})
        self.assertEqual(status, 200)
        self.assertEqual(body["bots"], [])
        _, body = _get(self.port, "/api/bots")
        self.assertEqual(body["bots"], [])

        # 落盘 bots.json
        self.assertTrue(os.path.isfile(os.path.join(self.tmp.name, "bots.json")))

    def test_bots_validation_over_http(self):
        self._create_bot("米设")
        for bad, code in [("", "bad_name"), ("a b", "bad_name"), ("x" * 25, "bad_name")]:
            status, body = _post(self.port, "/api/bots", {"name": bad})
            self.assertEqual(status, 400, bad)
            self.assertEqual(body["code"], code, bad)
        status, body = _post(self.port, "/api/bots", {"name": "米设"})
        self.assertEqual((status, body["code"]), (400, "duplicate_name"))

    # ---- groups CRUD over HTTP
    def test_groups_crud_over_http(self):
        a = self._create_bot("Alice")
        b = self._create_bot("Bob")
        gid = self._create_group("设计评审", [a["id"], b["id"]])

        _, body = _get(self.port, "/api/groups")
        self.assertEqual([g["id"] for g in body["groups"]], [gid])  # created 倒序 + cwd 过滤

        status, body = _post(self.port, "/api/groups/update", {"id": gid, "name": "改名"})
        self.assertEqual(status, 200)
        self.assertEqual(body["group"]["name"], "改名")

        status, body = _post(self.port, "/api/groups/delete", {"id": gid})
        self.assertEqual(status, 200)
        _, body = _get(self.port, "/api/groups")
        self.assertEqual(body["groups"], [])

    def test_groups_validation_over_http(self):
        a = self._create_bot("Alice")
        cases = [
            ({"name": "  ", "members": [a["id"]]}, 400, "empty_name"),
            ({"name": "g", "members": []}, 400, "bad_members"),
            ({"name": "g", "members": "x"}, 400, "bad_members"),
            ({"name": "g", "members": [a["id"], "b_deadbeef"]}, 400, "bad_members"),
            ({"name": "g", "members": [f"b_{i:08x}" for i in range(5)]}, 400, "too_many_members"),
        ]
        for payload, status, code in cases:
            got_status, body = _post(self.port, "/api/groups", payload)
            self.assertEqual((got_status, body.get("code")), (status, code), payload)

    # ---- @mention 路由
    def test_mention_routing_validation(self):
        a = self._create_bot("Alice")
        b = self._create_bot("Bob")
        gid = self._create_group("g", [a["id"]])

        # 空 prompt
        status, body = _post(self.port, "/api/groups/chat", {"group": gid, "prompt": "  ", "mentions": [a["id"]]})
        self.assertEqual((status, body["code"]), (400, "empty_prompt"))
        # 无 mention
        status, body = _post(self.port, "/api/groups/chat", {"group": gid, "prompt": "hi", "mentions": []})
        self.assertEqual((status, body["code"]), (400, "no_mentions"))
        # 非法 id
        status, body = _post(self.port, "/api/groups/chat", {"group": gid, "prompt": "hi", "mentions": ["../x"]})
        self.assertEqual((status, body["code"]), (400, "bad_mention"))
        # 非成员（b 不在群里）
        status, body = _post(self.port, "/api/groups/chat", {"group": gid, "prompt": "hi", "mentions": [b["id"]]})
        self.assertEqual((status, body["code"]), (400, "bad_mention"))

    # ---- 串行 + 事件 + seq
    def test_group_chat_serial_speakers_events_seq(self):
        a = self._create_bot("Alice")
        b = self._create_bot("Bob")
        gid = self._create_group("g", [a["id"], b["id"]])
        self.fake.scripts = [_answer("alice says hi"), _answer("bob says bye")]

        status, body = _post(self.port, "/api/groups/chat",
                             {"group": gid, "prompt": "hello", "mentions": [a["id"], b["id"]]})
        self.assertEqual(status, 202, body)
        self.assertTrue(body["group"]["running"])

        frames = _sse_frames(self.port, gid)
        types = [f["type"] for f in frames]
        self.assertEqual(types[0], "user")
        self.assertEqual(frames[0]["actor"], "user")
        self.assertEqual(frames[0]["mentions"], [a["id"], b["id"]])

        # speaker 顺序：Alice 先、Bob 后，各一次 speaker_start/end
        starts = [f for f in frames if f["type"] == "speaker_start"]
        self.assertEqual([f["actor"] for f in starts], [a["id"], b["id"]])
        self.assertEqual(starts[0]["name"], "Alice")
        self.assertEqual(sum(1 for f in frames if f["type"] == "speaker_end"), 2)

        # 所有 agent 事件都带 actor，且 actor 属于两个 bot
        for f in frames:
            if f["type"] not in ("user", "stream_end", "speaker_start", "speaker_end"):
                self.assertIn("actor", f, f["type"])
                self.assertIn(f["actor"], (a["id"], b["id"]), f["type"])

        # 文本按顺序：alice 先、bob 后
        texts = [f["text"] for f in frames if f["type"] == "text_delta"]
        self.assertEqual(texts, ["alice says hi", "bob says bye"])

        # seq 连续（stream_end 除外）
        seqs = [f["seq"] for f in frames if f["type"] != "stream_end"]
        self.assertEqual(seqs, list(range(len(seqs))))

        # 跑完后 running 复位
        self.assertFalse(_get(self.port, f"/api/groups/get?id={gid}")[1]["group"]["running"])

    def test_sse_since_reconnect(self):
        a = self._create_bot("Alice")
        gid = self._create_group("g", [a["id"]])
        self.fake.scripts = [_answer("hi")]
        _post(self.port, "/api/groups/chat", {"group": gid, "prompt": "hi", "mentions": [a["id"]]})
        full = _sse_frames(self.port, gid)
        total = len([f for f in full if f["type"] != "stream_end"])

        # since=2 重连：从 seq 2 开始
        tail = _sse_frames(self.port, gid, since=2)
        self.assertEqual(tail[0]["seq"], 2)
        # 已结束的流：立即 stream_end
        again = _sse_frames(self.port, gid, since=total)
        self.assertEqual(again[-1]["type"], "stream_end")

    # ---- 持久化重启
    def test_group_persistence_restart(self):
        a = self._create_bot("Alice")
        gid = self._create_group("g", [a["id"]])
        self.fake.scripts = [_answer("persisted")]
        _post(self.port, "/api/groups/chat", {"group": gid, "prompt": "hi", "mentions": [a["id"]]})
        _sse_frames(self.port, gid)

        # 模拟重启：清内存、重扫
        with web._groups_lock:
            web._groups.clear()
        web._groups_meta.clear()
        web._scan_groups()

        _, body = _get(self.port, "/api/groups")
        self.assertEqual([g["id"] for g in body["groups"]], [gid])
        _, data = _get(self.port, f"/api/groups/get?id={gid}")
        self.assertEqual(data["total"], len(data["events"]))
        self.assertTrue(any(e["type"] == "text_delta" for e in data["events"]))
        _, bots = _get(self.port, "/api/bots")
        self.assertEqual([b["id"] for b in bots["bots"]], [a["id"]])

    # ---- 并发 / abort
    def test_group_running_409(self):
        a = self._create_bot("Alice")
        gid = self._create_group("g", [a["id"]])
        self.fake.scripts = _bash_scripts("sleep 1", "done")
        chat = {"group": gid, "prompt": "hi", "mentions": [a["id"]], "approveShell": False}
        self.assertEqual(_post(self.port, "/api/groups/chat", chat)[0], 202)
        # 正在跑，再发 → 409
        self.assertEqual(_post(self.port, "/api/groups/chat", chat)[0], 409)
        _sse_frames(self.port, gid)  # 等它跑完，避免 tearDown 与后台线程竞争

    def test_group_abort(self):
        a = self._create_bot("Alice")
        gid = self._create_group("g", [a["id"]])
        self.fake.scripts = _bash_scripts("sleep 30", "done")
        _post(self.port, "/api/groups/chat", {"group": gid, "prompt": "hi", "mentions": [a["id"]], "approveShell": False})
        time.sleep(0.3)  # 让它真正开跑
        status, body = _post(self.port, "/api/groups/abort", {"group": gid})
        self.assertEqual(status, 200)
        self.assertTrue(body["ok"])
        self.assertTrue(_wait_group_idle(self.port, gid, timeout=10), "abort 后应在数秒内停止")
        frames = _sse_frames(self.port, gid)
        self.assertTrue(any("aborted" in json.dumps(f, ensure_ascii=False) for f in frames))

    # ---- 审批
    def test_group_approval_allow_and_stale(self):
        a = self._create_bot("Alice")
        gid = self._create_group("g", [a["id"]])
        self.fake.scripts = _bash_scripts("echo approved", "done")
        _post(self.port, "/api/groups/chat", {"group": gid, "prompt": "hi", "mentions": [a["id"]]})

        # 轮询等审批出现
        approval = None
        deadline = time.time() + 10
        while time.time() < deadline:
            _, data = _get(self.port, f"/api/groups/approval?group={gid}")
            approval = data.get("approval")
            if approval:
                break
            time.sleep(0.02)
        self.assertIsNotNone(approval, "bash 没等审批就跑了")
        self.assertEqual(approval["command"], "echo approved")

        # stale rid → 409
        status, body = _post(self.port, "/api/groups/approve", {"group": gid, "rid": "wrong", "allow": True})
        self.assertEqual(status, 409)

        # allow → 放行
        status, body = _post(self.port, "/api/groups/approve", {"group": gid, "rid": approval["rid"], "allow": True})
        self.assertEqual(status, 200)
        self.assertTrue(body["ok"])

        frames = _sse_frames(self.port, gid)
        tool_ends = [f for f in frames if f["type"] == "tool_end"]
        self.assertTrue(any("approved" in (f.get("content") or "") for f in tool_ends))

    def test_group_approval_deny(self):
        a = self._create_bot("Alice")
        gid = self._create_group("g", [a["id"]])
        self.fake.scripts = _bash_scripts("echo hi", "done")
        _post(self.port, "/api/groups/chat", {"group": gid, "prompt": "hi", "mentions": [a["id"]]})

        approval = None
        deadline = time.time() + 10
        while time.time() < deadline:
            _, data = _get(self.port, f"/api/groups/approval?group={gid}")
            approval = data.get("approval")
            if approval:
                break
            time.sleep(0.02)
        self.assertIsNotNone(approval)

        _post(self.port, "/api/groups/approve", {"group": gid, "rid": approval["rid"], "allow": False})
        frames = _sse_frames(self.port, gid)
        tool_ends = [f for f in frames if f["type"] == "tool_end"]
        self.assertTrue(any(f.get("isError") and "declined" in (f.get("content") or "") for f in tool_ends))

    # ---- 每 bot 上下文（端到端，检查 fake LLM 收到的 request body）
    def test_end_to_end_bot_context(self):
        a = self._create_bot("Alice")
        b = self._create_bot("Bob")
        gid = self._create_group("g", [a["id"], b["id"]])
        self.fake.scripts = [_answer("alice says hi"), _answer("bob says bye"), _answer("bob again")]

        # turn 1：两个 bot 都答
        _post(self.port, "/api/groups/chat", {"group": gid, "prompt": "hello", "mentions": [a["id"], b["id"]]})
        _sse_frames(self.port, gid)
        # turn 2：只让 Bob 答
        _post(self.port, "/api/groups/chat", {"group": gid, "prompt": "again", "mentions": [b["id"]]})
        _sse_frames(self.port, gid)

        reqs = self.fake.requests  # [Alice t1, Bob t1, Bob t2]
        self.assertEqual(len(reqs), 3)
        msgs = reqs[2]["body"]["messages"]
        self.assertEqual([m["role"] for m in msgs], ["system", "user", "user", "assistant", "user"])
        self.assertEqual(msgs[1]["content"], "hello")
        self.assertTrue(msgs[2]["content"].startswith("[Alice] alice says hi"))  # 别人 → 前缀
        self.assertEqual(msgs[3]["content"], "bob says bye")                    # 自己 → assistant
        self.assertEqual(msgs[4]["content"], "again")
        self.assertIn("Bob", msgs[0]["content"])   # system 前言含自己的名字与成员
        self.assertIn("Alice", msgs[0]["content"])

    # ---- Windows / 路径安全（HTTP 侧）
    def test_invalid_gid_http_treated_as_missing(self):
        for bad in ("g_../evil", "g_ZZZZZZZZ", "g_123456789"):
            self.assertEqual(_get(self.port, f"/api/groups/get?id={bad}")[0], 404, bad)
            self.assertEqual(_post(self.port, "/api/groups/delete", {"id": bad})[0], 404, bad)

    # ---- 群内互相 @（接力）
    def test_relay_end_to_end(self):
        a = self._create_bot("Alice")
        b = self._create_bot("Bob")
        gid = self._create_group("g", [a["id"], b["id"]])
        self.fake.scripts = [_answer("@Bob 你来回答"), _answer("bob replies")]
        _post(self.port, "/api/groups/chat", {"group": gid, "prompt": "开始吧", "mentions": [a["id"]]})
        frames = _sse_frames(self.port, gid)

        # speaker 顺序 Alice→Bob
        starts = [f for f in frames if f["type"] == "speaker_start"]
        self.assertEqual([f["actor"] for f in starts], [a["id"], b["id"]])
        # speaker_end.mentions：Alice @ 了 Bob，Bob 没 @ 人
        ends = [f for f in frames if f["type"] == "speaker_end"]
        self.assertEqual(ends[0]["mentions"], [b["id"]])
        self.assertEqual(ends[1]["mentions"], [])

        # 初始被 @ 的 Alice 上下文 = 冻结 history（空）+ 用户原话
        reqs = self.fake.requests
        self.assertEqual(len(reqs), 2)
        alice_msgs = reqs[0]["body"]["messages"]
        self.assertEqual([m["role"] for m in alice_msgs], ["system", "user"])
        self.assertEqual(alice_msgs[1]["content"], "开始吧")
        # 接力 Bob 的上下文 = 用户原话 + [Alice] 回复 + 接力提示
        bob_msgs = reqs[1]["body"]["messages"]
        self.assertEqual([m["role"] for m in bob_msgs], ["system", "user", "user", "user"])
        self.assertEqual(bob_msgs[1]["content"], "开始吧")
        self.assertEqual(bob_msgs[2]["content"], "[Alice] @Bob 你来回答")
        self.assertIn("Alice 在回复里 @ 了你", bob_msgs[3]["content"])

    def test_self_mention_ignored(self):
        a = self._create_bot("Alice")
        gid = self._create_group("g", [a["id"]])
        self.fake.scripts = [_answer("@Alice 补充一下")]
        _post(self.port, "/api/groups/chat", {"group": gid, "prompt": "hi", "mentions": [a["id"]]})
        frames = _sse_frames(self.port, gid)
        self.assertEqual(sum(1 for f in frames if f["type"] == "speaker_start"), 1, "自 @ 不应重复排队")
        ends = [f for f in frames if f["type"] == "speaker_end"]
        self.assertEqual(ends[0]["mentions"], [])

    def test_relay_chain_caps(self):
        a = self._create_bot("Alice")
        b = self._create_bot("Bob")
        gid = self._create_group("g", [a["id"], b["id"]])
        self.fake.scripts = [_answer("@Bob 你来"), _answer("@Alice 你来")]
        with mock.patch.object(groups_mod, "MAX_CHAIN_TURNS", 2):
            _post(self.port, "/api/groups/chat", {"group": gid, "prompt": "hi", "mentions": [a["id"]]})
            frames = _sse_frames(self.port, gid)
        notice = [f for f in frames if f["type"] == "group_notice"]
        self.assertTrue(notice, "跑满上限应产生 group_notice")
        self.assertIn("上限", notice[0]["text"])
        self.assertEqual(sum(1 for f in frames if f["type"] == "speaker_start"), 2, "上限处应恰好跑了 2 个 bot")

    def test_abort_stops_relay_chain(self):
        a = self._create_bot("Alice")
        b = self._create_bot("Bob")
        gid = self._create_group("g", [a["id"], b["id"]])
        self.fake.scripts = [_answer("@Bob 你来")] + _bash_scripts("sleep 30", "done")
        _post(self.port, "/api/groups/chat", {"group": gid, "prompt": "hi", "mentions": [a["id"]], "approveShell": False})
        # 等 Bob 被接力并开始跑 bash
        deadline = time.time() + 10
        while time.time() < deadline:
            _, data = _get(self.port, f"/api/groups/get?id={gid}")
            if any(e.get("type") == "tool_start" and e.get("actor") == b["id"] for e in data["events"]):
                break
            time.sleep(0.02)
        status, body = _post(self.port, "/api/groups/abort", {"group": gid})
        self.assertEqual(status, 200)
        self.assertTrue(_wait_group_idle(self.port, gid, timeout=10), "abort 后接力链应停止")
        frames = _sse_frames(self.port, gid)
        self.assertTrue(any("aborted" in json.dumps(f, ensure_ascii=False) for f in frames))


if __name__ == "__main__":
    unittest.main(verbosity=2)
