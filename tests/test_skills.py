"""skill 功能（zip 上传 + 渐进式加载）的用例：上传校验、列表、启停、删除、
read 接口 / skill 工具、元数据注入、CSRF、Windows 兼容。无 API key。

    /Users/liaobuqi/DS Bot/.venv/bin/python tests/test_skills.py
"""
from __future__ import annotations

import base64
import io
import json
import os
import socket
import sys
import tempfile
import unittest
import urllib.error
import urllib.request
import zipfile
from unittest import mock

TESTS = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.dirname(TESTS))

from mini_agent import skills as skills_mod  # noqa: E402
from mini_agent import web, web_server  # noqa: E402


# ---------------------------------------------------------------- helpers
def _skill_md(name: str, description: str = "demo desc", version: str = "", body: str = "do the thing\n") -> str:
    parts = [f"---", f"name: {name}", f"description: {description}"]
    if version:
        parts.append(f"version: {version}")
    parts += ["---", body]
    return "\n".join(parts)


def _make_zip(entries: dict[str, str]) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
        for name, data in entries.items():
            zf.writestr(name, data)
    return buf.getvalue()


def _valid_zip(name: str = "demo", description: str = "demo desc", body: str = "do the thing\n", version: str = "", extra: dict | None = None) -> bytes:
    entries = {
        f"{name}/SKILL.md": _skill_md(name, description, version=version, body=body),
        f"{name}/scripts/run.py": "print('hi')\n",
    }
    if extra:
        entries.update(extra)
    return _make_zip(entries)


def _tmp_skill_env():
    """(skills_dir, state_path) 指向同一临时目录，测试间互不污染。"""
    tmp = tempfile.mkdtemp()
    return os.path.join(tmp, "skills"), os.path.join(tmp, "skills-state.json")


def _install(raw: bytes, skills_dir: str, state_path: str, overwrite: bool = False) -> dict:
    return skills_mod.install_zip(raw, overwrite, skills_dir, state_path)


# ---------------------------------------------------------------- 上传校验
class UploadValidationTest(unittest.TestCase):
    def setUp(self):
        self.skills_dir, self.state_path = _tmp_skill_env()

    def tearDown(self):
        import shutil
        shutil.rmtree(os.path.dirname(self.skills_dir), ignore_errors=True)

    def test_valid_zip_installs(self):
        info = _install(_valid_zip("demo"), self.skills_dir, self.state_path)
        self.assertEqual(info["name"], "demo")
        self.assertTrue(info["enabled"])
        self.assertTrue(os.path.isfile(os.path.join(self.skills_dir, "demo", "SKILL.md")))

    # ---- zip-slip 路径穿越（各种形态）
    def test_zip_slip_absolute_path(self):
        for bad in ("/etc/passwd", "/demo/x"):
            raw = _make_zip({bad: "x", "demo/SKILL.md": _skill_md("demo")})
            with self.assertRaises(skills_mod.SkillError) as cm:
                _install(raw, self.skills_dir, self.state_path)
            self.assertEqual(cm.exception.code, "zip_slip", bad)

    def test_zip_slip_leading_slash_and_backslash(self):
        for bad in (r"\demo\x", r"\x"):
            raw = _make_zip({bad: "x", "demo/SKILL.md": _skill_md("demo")})
            with self.assertRaises(skills_mod.SkillError) as cm:
                _install(raw, self.skills_dir, self.state_path)
            self.assertEqual(cm.exception.code, "zip_slip", bad)

    def test_zip_slip_dotdot(self):
        for bad in ("demo/../../evil", "demo/../evil"):
            raw = _make_zip({bad: "x", "demo/SKILL.md": _skill_md("demo")})
            with self.assertRaises(skills_mod.SkillError) as cm:
                _install(raw, self.skills_dir, self.state_path)
            self.assertEqual(cm.exception.code, "zip_slip", bad)

    def test_zip_slip_dotdot_backslash(self):
        raw = _make_zip({r"demo\..\evil": "x", "demo/SKILL.md": _skill_md("demo")})
        with self.assertRaises(skills_mod.SkillError) as cm:
            _install(raw, self.skills_dir, self.state_path)
        self.assertEqual(cm.exception.code, "zip_slip")

    def test_zip_slip_drive_letter_and_colon(self):
        for bad in ("C:\\evil", "C:/evil", "demo/:x", "demo/a:b"):
            raw = _make_zip({bad: "x", "demo/SKILL.md": _skill_md("demo")})
            with self.assertRaises(skills_mod.SkillError) as cm:
                _install(raw, self.skills_dir, self.state_path)
            self.assertEqual(cm.exception.code, "zip_slip", bad)

    def test_zip_slip_null_byte_guard_is_defensive(self):
        # stdlib zipfile 写文件时会在 null 处截断文件名，所以 \x00 无法经合法 round-trip 进入
        # install_zip 的校验；该检查是纵深防御，真正的穿越防护靠 realpath+commonpath 双保险。
        # 这里验证 read_skill 的 path 侧 \x00 校验是可触发的：
        _install(_valid_zip("demo"), self.skills_dir, self.state_path)
        with self.assertRaises(skills_mod.SkillError) as cm:
            skills_mod.read_skill("demo", "a\x00b", self.skills_dir)
        self.assertEqual(cm.exception.code, "invalid_path")

    # ---- 大小 / 数量上限
    def test_zip_too_large(self):
        with mock.patch.object(skills_mod, "MAX_ZIP_SIZE", 100):
            with self.assertRaises(skills_mod.SkillError) as cm:
                _install(_valid_zip("demo"), self.skills_dir, self.state_path)
            self.assertEqual(cm.exception.code, "too_large")

    def test_unzip_total_too_large(self):
        with mock.patch.object(skills_mod, "MAX_TOTAL_SIZE", 10):
            with self.assertRaises(skills_mod.SkillError) as cm:
                _install(_valid_zip("demo"), self.skills_dir, self.state_path)
            self.assertEqual(cm.exception.code, "too_large")

    def test_single_file_too_large(self):
        with mock.patch.object(skills_mod, "MAX_FILE_SIZE", 5):
            with self.assertRaises(skills_mod.SkillError) as cm:
                _install(_valid_zip("demo"), self.skills_dir, self.state_path)
            self.assertEqual(cm.exception.code, "too_large")

    def test_too_many_files(self):
        # _valid_zip 含 2 个文件（SKILL.md + scripts/run.py），上限设 1 即可触发
        with mock.patch.object(skills_mod, "MAX_FILES", 1):
            with self.assertRaises(skills_mod.SkillError) as cm:
                _install(_valid_zip("demo"), self.skills_dir, self.state_path)
            self.assertEqual(cm.exception.code, "too_large")

    # ---- 非 zip / 加密 / symlink
    def test_not_a_zip(self):
        for garbage in (b"", b"this is not a zip", b"PK\x03\x04garbage"):
            with self.assertRaises(skills_mod.SkillError) as cm:
                _install(garbage, self.skills_dir, self.state_path)
            self.assertEqual(cm.exception.code, "not_zip", garbage[:12])

    def test_encrypted_zip_rejected(self):
        # stdlib zipfile 写不出真加密 zip，这里把中央目录的加密位(bit0)置位——校验只认 flag。
        raw = bytearray(_valid_zip("demo"))
        pos = raw.find(b"PK\x01\x02")
        self.assertGreaterEqual(pos, 0, "central directory not found")
        raw[pos + 8] |= 0x1  # general purpose flag bit 0 = encrypted
        with self.assertRaises(skills_mod.SkillError) as cm:
            _install(bytes(raw), self.skills_dir, self.state_path)
        self.assertEqual(cm.exception.code, "not_zip")

    def test_symlink_entry_rejected(self):
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w") as zf:
            zf.writestr("demo/SKILL.md", _skill_md("demo"))
            zi = zipfile.ZipInfo("demo/link")
            zi.external_attr = 0o120000 << 16  # S_IFLNK
            zf.writestr(zi, "target")
        with self.assertRaises(skills_mod.SkillError) as cm:
            _install(buf.getvalue(), self.skills_dir, self.state_path)
        self.assertEqual(cm.exception.code, "zip_slip")

    # ---- 结构 / frontmatter
    def test_missing_skill_md(self):
        raw = _make_zip({"demo/a.txt": "x"})
        with self.assertRaises(skills_mod.SkillError) as cm:
            _install(raw, self.skills_dir, self.state_path)
        self.assertEqual(cm.exception.code, "missing_skill_md")

    def test_missing_name(self):
        raw = _make_zip({"demo/SKILL.md": "---\ndescription: d\n---\nbody\n"})
        with self.assertRaises(skills_mod.SkillError) as cm:
            _install(raw, self.skills_dir, self.state_path)
        self.assertEqual(cm.exception.code, "missing_name")

    def test_bad_frontmatter(self):
        for md in ("no dashes at all\n", "---\nname: demo\ndescription: d\n"):
            raw = _make_zip({"demo/SKILL.md": md})
            with self.assertRaises(skills_mod.SkillError) as cm:
                _install(raw, self.skills_dir, self.state_path)
            self.assertEqual(cm.exception.code, "bad_frontmatter", md)

    def test_name_mismatch(self):
        raw = _make_zip({"demo/SKILL.md": _skill_md("other-name")})
        with self.assertRaises(skills_mod.SkillError) as cm:
            _install(raw, self.skills_dir, self.state_path)
        self.assertEqual(cm.exception.code, "bad_frontmatter")

    def test_multiple_top_level_dirs(self):
        raw = _make_zip({"demo/SKILL.md": _skill_md("demo"), "other/x.txt": "x"})
        with self.assertRaises(skills_mod.SkillError) as cm:
            _install(raw, self.skills_dir, self.state_path)
        self.assertEqual(cm.exception.code, "bad_frontmatter")

    def test_invalid_top_level_name(self):
        for bad in ("Demo", "demo_name", "-demo", "demo x"):
            raw = _make_zip({f"{bad}/SKILL.md": _skill_md(bad)})
            with self.assertRaises(skills_mod.SkillError) as cm:
                _install(raw, self.skills_dir, self.state_path)
            self.assertIn(cm.exception.code, ("bad_frontmatter",), bad)

    # ---- 同名 / overwrite
    def test_duplicate_and_error_contains_name(self):
        _install(_valid_zip("demo"), self.skills_dir, self.state_path)
        with self.assertRaises(skills_mod.SkillError) as cm:
            _install(_valid_zip("demo"), self.skills_dir, self.state_path)
        self.assertEqual(cm.exception.code, "duplicate")
        self.assertIn("demo", cm.exception.message, "duplicate error 必须带 skill 名")

    def test_overwrite_replaces_atomically(self):
        _install(_valid_zip("demo", body="v1\n"), self.skills_dir, self.state_path)
        info = _install(_valid_zip("demo", body="v2\n", extra={"demo/new.txt": "n"}), self.skills_dir, self.state_path, overwrite=True)
        self.assertEqual(info["name"], "demo")
        with open(os.path.join(self.skills_dir, "demo", "SKILL.md"), encoding="utf-8") as fh:
            self.assertIn("v2", fh.read())
        self.assertTrue(os.path.isfile(os.path.join(self.skills_dir, "demo", "new.txt")))


# ---------------------------------------------------------------- 列表 / 启停 / 删除
class ListEnableDeleteTest(unittest.TestCase):
    def setUp(self):
        self.skills_dir, self.state_path = _tmp_skill_env()

    def tearDown(self):
        import shutil
        shutil.rmtree(os.path.dirname(self.skills_dir), ignore_errors=True)

    def test_list_fields_and_types(self):
        _install(_valid_zip("demo", version="1.2.3"), self.skills_dir, self.state_path)
        skills = skills_mod.list_skills(self.skills_dir, self.state_path)
        self.assertEqual(len(skills), 1)
        s = skills[0]
        for key in ("name", "description", "enabled", "size", "files", "version"):
            self.assertIn(key, s, key)
        self.assertEqual(s["name"], "demo")
        self.assertEqual(s["description"], "demo desc")
        self.assertIs(s["enabled"], True)
        self.assertIsInstance(s["size"], int)
        self.assertIsInstance(s["files"], int)
        self.assertEqual(s["version"], "1.2.3")

    def test_size_is_bytes(self):
        _install(_valid_zip("demo"), self.skills_dir, self.state_path)
        s = skills_mod.list_skills(self.skills_dir, self.state_path)[0]
        # 实际磁盘字节数 = SKILL.md + scripts/run.py 的大小
        md = os.path.getsize(os.path.join(self.skills_dir, "demo", "SKILL.md"))
        py = os.path.getsize(os.path.join(self.skills_dir, "demo", "scripts", "run.py"))
        self.assertEqual(s["size"], md + py)

    def test_default_enabled_and_disable_persists(self):
        _install(_valid_zip("demo"), self.skills_dir, self.state_path)
        self.assertTrue(skills_mod.list_skills(self.skills_dir, self.state_path)[0]["enabled"])

        out = skills_mod.set_enabled("demo", False, self.skills_dir, self.state_path)
        self.assertFalse(out[0]["enabled"])
        # 状态落到磁盘文件，独立于 skills 目录
        self.assertTrue(os.path.isfile(self.state_path))
        self.assertEqual(skills_mod.load_state(self.state_path)["disabled"], ["demo"])
        # 重新 list（等价重启后）仍是 disabled
        self.assertFalse(skills_mod.list_skills(self.skills_dir, self.state_path)[0]["enabled"])

    def test_enable_turns_back_on(self):
        _install(_valid_zip("demo"), self.skills_dir, self.state_path)
        skills_mod.set_enabled("demo", False, self.skills_dir, self.state_path)
        out = skills_mod.set_enabled("demo", True, self.skills_dir, self.state_path)
        self.assertTrue(out[0]["enabled"])
        self.assertEqual(skills_mod.load_state(self.state_path)["disabled"], [])

    def test_enable_unknown_name_not_found(self):
        with self.assertRaises(skills_mod.SkillError) as cm:
            skills_mod.set_enabled("nope", True, self.skills_dir, self.state_path)
        self.assertEqual(cm.exception.code, "not_found")

    def test_delete_removes_dir_and_syncs_state(self):
        _install(_valid_zip("demo"), self.skills_dir, self.state_path)
        skills_mod.set_enabled("demo", False, self.skills_dir, self.state_path)
        skills_mod.delete_skill("demo", self.skills_dir, self.state_path)
        self.assertFalse(os.path.exists(os.path.join(self.skills_dir, "demo")))
        self.assertEqual(skills_mod.load_state(self.state_path)["disabled"], [])

    def test_delete_unknown_name_not_found(self):
        with self.assertRaises(skills_mod.SkillError) as cm:
            skills_mod.delete_skill("nope", self.skills_dir, self.state_path)
        self.assertEqual(cm.exception.code, "not_found")


# ---------------------------------------------------------------- read / skill 工具
class ReadSkillTest(unittest.TestCase):
    def setUp(self):
        self.skills_dir, self.state_path = _tmp_skill_env()
        _install(_valid_zip("demo", body="## body\ndo the thing\n"), self.skills_dir, self.state_path)

    def tearDown(self):
        import shutil
        shutil.rmtree(os.path.dirname(self.skills_dir), ignore_errors=True)

    def test_read_by_name_strips_frontmatter(self):
        r = skills_mod.read_skill("demo", None, self.skills_dir)
        self.assertEqual(r["name"], "demo")
        self.assertEqual(r["path"], "SKILL.md")
        self.assertNotIn("---", r["content"], "frontmatter 必须剥掉")
        self.assertIn("do the thing", r["content"])

    def test_read_by_path(self):
        r = skills_mod.read_skill("demo", "scripts/run.py", self.skills_dir)
        self.assertEqual(r["content"], "print('hi')\n")
        self.assertIn("scripts/run.py", r["files"])

    def test_read_traversal_refused(self):
        for bad in ("../x", "..\\x", "/etc/passwd", "C:\\Windows\\win.ini", "a/../../x"):
            with self.assertRaises(skills_mod.SkillError) as cm:
                skills_mod.read_skill("demo", bad, self.skills_dir)
            self.assertEqual(cm.exception.code, "invalid_path", bad)

    def test_read_unknown_skill_not_found(self):
        with self.assertRaises(skills_mod.SkillError) as cm:
            skills_mod.read_skill("nope", None, self.skills_dir)
        self.assertEqual(cm.exception.code, "not_found")

    def test_skill_tool_reads_body_and_files(self):
        tool = skills_mod.create_skill_tool(self.skills_dir)
        out = tool["execute"]({"name": "demo"}, None)
        self.assertNotIn("isError", out)
        self.assertIn("do the thing", out["content"])
        self.assertIn("[skill files]", out["content"])
        self.assertIn("scripts/run.py", out["content"])

    def test_skill_tool_reports_error(self):
        tool = skills_mod.create_skill_tool(self.skills_dir)
        out = tool["execute"]({"name": "demo", "path": "../evil"}, None)
        self.assertTrue(out["isError"])

    def test_crlf_frontmatter_and_body_folded(self):
        raw = _make_zip({"crlf/SKILL.md": "---\r\nname: crlf\r\ndescription: d\r\n---\r\nline1\r\nline2\r\n"})
        _install(raw, self.skills_dir, self.state_path)
        r = skills_mod.read_skill("crlf", None, self.skills_dir)
        self.assertEqual(r["content"], "line1\nline2")
        self.assertNotIn("\r", r["content"])


# ---------------------------------------------------------------- 元数据注入
class InjectionTest(unittest.TestCase):
    def setUp(self):
        self.skills_dir, self.state_path = _tmp_skill_env()

    def tearDown(self):
        import shutil
        shutil.rmtree(os.path.dirname(self.skills_dir), ignore_errors=True)

    def test_enabled_skill_injects_block_and_tool(self):
        _install(_valid_zip("demo", description="从 PDF 提取文本"), self.skills_dir, self.state_path)
        block = skills_mod.skill_block(self.skills_dir, self.state_path)
        self.assertIn("Available skills", block)
        self.assertIn("## demo", block)
        self.assertIn("从 PDF 提取文本", block)

        prompt = skills_mod.effective_system_prompt("BASE", self.skills_dir, self.state_path)
        self.assertTrue(prompt.startswith("BASE"))
        self.assertIn("## demo", prompt)

        tools = skills_mod.effective_tools([], self.skills_dir, self.state_path)
        self.assertEqual([t["name"] for t in tools], ["skill"])

    def test_disabled_skill_not_injected(self):
        _install(_valid_zip("demo"), self.skills_dir, self.state_path)
        skills_mod.set_enabled("demo", False, self.skills_dir, self.state_path)
        self.assertEqual(skills_mod.skill_block(self.skills_dir, self.state_path), "")
        self.assertEqual(skills_mod.effective_system_prompt("BASE", self.skills_dir, self.state_path), "BASE")
        self.assertEqual(skills_mod.effective_tools([], self.skills_dir, self.state_path), [])

    def test_no_enabled_skill_means_no_tool(self):
        self.assertEqual(skills_mod.effective_tools([], self.skills_dir, self.state_path), [])
        self.assertEqual(skills_mod.skill_block(self.skills_dir, self.state_path), "")


# ---------------------------------------------------------------- Windows 兼容（缺陷固化）
class WindowsCompatSkillTest(unittest.TestCase):
    def setUp(self):
        self.skills_dir, self.state_path = _tmp_skill_env()

    def tearDown(self):
        import shutil
        shutil.rmtree(os.path.dirname(self.skills_dir), ignore_errors=True)

    def test_windows_backslash_entries_should_install(self):
        """Windows zip 工具常用 `\\` 作分隔符；归一化后应正常安装并可读。"""
        raw = _make_zip({
            "demo\\SKILL.md": _skill_md("demo"),
            "demo\\scripts\\run.py": "print('hi')\n",
        })
        info = _install(raw, self.skills_dir, self.state_path)
        self.assertEqual(info["name"], "demo")
        self.assertIn("scripts/run.py", skills_mod.list_skill_files(os.path.join(self.skills_dir, "demo")))

    def test_backslash_interior_path_should_be_readable(self):
        """条目名内层反斜杠归一为 `/` 落盘，read 用归一化路径应能找到。"""
        raw = _valid_zip("demo", extra={"demo/sub\\dir/f.py": "print(1)\n"})
        _install(raw, self.skills_dir, self.state_path)
        r = skills_mod.read_skill("demo", "sub/dir/f.py", self.skills_dir)
        self.assertEqual(r["content"], "print(1)\n")

    @unittest.skipIf(os.name == "nt", "Windows 无 mode 位，chmod 是 no-op")
    def test_extract_sets_conservative_perms(self):
        """契约 §7：文件 0600、目录（含中间目录）0700。"""
        _install(_valid_zip("demo"), self.skills_dir, self.state_path)
        root = os.path.join(self.skills_dir, "demo")
        self.assertEqual(os.stat(root).st_mode & 0o777, 0o700)
        self.assertEqual(os.stat(os.path.join(root, "scripts")).st_mode & 0o777, 0o700)
        self.assertEqual(os.stat(os.path.join(root, "SKILL.md")).st_mode & 0o777, 0o600)
        self.assertEqual(os.stat(os.path.join(root, "scripts", "run.py")).st_mode & 0o777, 0o600)


# ---------------------------------------------------------------- Web API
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


def _get(port: int, path: str) -> dict:
    with urllib.request.urlopen(f"http://127.0.0.1:{port}{path}", timeout=15) as resp:
        return json.loads(resp.read())


def _get_status(port: int, path: str) -> int:
    try:
        with urllib.request.urlopen(f"http://127.0.0.1:{port}{path}", timeout=15) as resp:
            return resp.status
    except urllib.error.HTTPError as err:
        return err.code


def _get_full(port: int, path: str) -> tuple[int, dict]:
    try:
        with urllib.request.urlopen(f"http://127.0.0.1:{port}{path}", timeout=15) as resp:
            return resp.status, json.loads(resp.read() or b"{}")
    except urllib.error.HTTPError as err:
        return err.code, json.loads(err.read() or b"{}")


class SkillWebTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.settings_path = os.path.join(self.tmp.name, "settings.json")
        self.sessions_dir = os.path.join(self.tmp.name, "sessions")
        web.SETTINGS_PATH = self.settings_path
        web.SESSIONS_DIR = self.sessions_dir
        web._disk_meta.clear()
        with web._sessions_lock:
            web._sessions.clear()
        self.port = _free_port()
        self.server = web_server.serve("127.0.0.1", self.port, self.tmp.name)
        import threading
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()
        with web._sessions_lock:
            web._sessions.clear()
        web._disk_meta.clear()
        web.SETTINGS_PATH = os.path.expanduser("~/.mini_agent/settings.json")
        web.SESSIONS_DIR = os.path.join(os.path.dirname(web.SETTINGS_PATH), "sessions")
        self.tmp.cleanup()

    def _upload(self, raw: bytes, overwrite: bool = False, header: bool = True) -> tuple[int, dict]:
        return _post(self.port, "/api/skills/upload", {"zip": base64.b64encode(raw).decode(), "overwrite": overwrite}, header)

    # ---- CSRF
    def test_csrf_guards_write_endpoints(self):
        self.assertEqual(_post(self.port, "/api/skills/upload", {"zip": "AAA"}, header=False)[0], 403)
        self.assertEqual(_post(self.port, "/api/skills/enable", {"name": "demo", "enabled": True}, header=False)[0], 403)
        self.assertEqual(_post(self.port, "/api/skills/delete", {"name": "demo"}, header=False)[0], 403)

    # ---- 上传 / 列表 / 读取全链路
    def test_upload_list_read_roundtrip(self):
        status, body = self._upload(_valid_zip("demo", version="1.0.0"))
        self.assertEqual(status, 201, body)
        self.assertTrue(body["ok"])
        self.assertEqual(body["skill"]["name"], "demo")

        listed = _get(self.port, "/api/skills")
        self.assertEqual(len(listed["skills"]), 1)
        s = listed["skills"][0]
        self.assertEqual(s["name"], "demo")
        self.assertTrue(s["enabled"])
        self.assertIsInstance(s["size"], int)  # 字节数，不是 sizeBytes
        self.assertNotIn("sizeBytes", s)
        self.assertNotIn("installedAt", s)
        self.assertEqual(s["version"], "1.0.0")

        read = _get(self.port, "/api/skills/read?name=demo")
        self.assertTrue(read["ok"])
        self.assertIn("do the thing", read["content"])

    def test_upload_duplicate_409_with_name(self):
        self.assertEqual(self._upload(_valid_zip("demo"))[0], 201)
        status, body = self._upload(_valid_zip("demo"))
        self.assertEqual(status, 409, body)
        self.assertEqual(body["code"], "duplicate")
        self.assertIn("demo", body["error"], "409 error 文案必须带 skill 名")

    def test_upload_overwrite_201(self):
        self.assertEqual(self._upload(_valid_zip("demo", body="v1\n"))[0], 201)
        status, body = self._upload(_valid_zip("demo", body="v2\n"), overwrite=True)
        self.assertEqual(status, 201, body)
        read = _get(self.port, "/api/skills/read?name=demo")
        self.assertIn("v2", read["content"])

    def test_upload_errors_map_to_codes_and_status(self):
        # not_zip → 400
        status, body = self._upload(b"garbage")
        self.assertEqual((status, body["code"]), (400, "not_zip"))
        # missing_skill_md → 422
        status, body = self._upload(_make_zip({"demo/a.txt": "x"}))
        self.assertEqual((status, body["code"]), (422, "missing_skill_md"))
        # zip_slip → 422
        status, body = self._upload(_make_zip({"demo/SKILL.md": _skill_md("demo"), "demo/../../x": "x"}))
        self.assertEqual((status, body["code"]), (422, "zip_slip"))
        # bad_frontmatter → 422
        status, body = self._upload(_make_zip({"demo/SKILL.md": "no frontmatter\n"}))
        self.assertEqual((status, body["code"]), (422, "bad_frontmatter"))
        # missing_name → 422
        status, body = self._upload(_make_zip({"demo/SKILL.md": "---\ndescription: d\n---\nbody\n"}))
        self.assertEqual((status, body["code"]), (422, "missing_name"))

    def test_upload_too_large_413(self):
        with mock.patch.object(skills_mod, "MAX_ZIP_SIZE", 100):
            status, body = self._upload(_valid_zip("demo"))
            self.assertEqual(status, 413, body)
            self.assertEqual(body["code"], "too_large")

    def test_enable_disable_endpoint(self):
        self.assertEqual(self._upload(_valid_zip("demo"))[0], 201)
        status, body = _post(self.port, "/api/skills/enable", {"name": "demo", "enabled": False})
        self.assertEqual(status, 200, body)
        self.assertTrue(body["ok"])
        self.assertEqual([s["enabled"] for s in body["skills"]], [False])
        # 落盘到状态文件
        state = json.load(open(os.path.join(self.tmp.name, "skills-state.json"), encoding="utf-8"))
        self.assertEqual(state["disabled"], ["demo"])
        # 列表反映停用
        self.assertFalse(_get(self.port, "/api/skills")["skills"][0]["enabled"])

    def test_enable_unknown_404(self):
        status, body = _post(self.port, "/api/skills/enable", {"name": "nope", "enabled": True})
        self.assertEqual(status, 404, body)
        self.assertEqual(body["code"], "not_found")

    def test_delete_endpoint(self):
        self.assertEqual(self._upload(_valid_zip("demo"))[0], 201)
        status, body = _post(self.port, "/api/skills/delete", {"name": "demo"})
        self.assertEqual(status, 200, body)
        self.assertTrue(body["ok"])
        self.assertEqual(_get(self.port, "/api/skills")["skills"], [])
        self.assertFalse(os.path.exists(os.path.join(self.tmp.name, "skills", "demo")))

    def test_read_traversal_rejected(self):
        """非法 path 返回 400 + code=invalid_path（契约 §5.6），error 信封齐全。"""
        self.assertEqual(self._upload(_valid_zip("demo"))[0], 201)
        for path in ("../x", "/etc/passwd"):
            status, body = _get_full(self.port, f"/api/skills/read?name=demo&path={path}")
            self.assertEqual(status, 400, path)
            self.assertEqual(body["code"], "invalid_path", path)
            self.assertIn("error", body, path)
        self.assertEqual(_get_status(self.port, "/api/skills/read?name=nope"), 404)


if __name__ == "__main__":
    unittest.main(verbosity=2)
