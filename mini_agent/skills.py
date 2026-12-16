"""Skill storage, discovery, injection, the `skill` tool, and zip validation.

Anthropic Agent Skills on top of the stdlib only: each skill is a directory under
``skills_dir`` containing a ``SKILL.md`` with YAML frontmatter. Metadata (name +
description) is injected into the system prompt; the body is loaded on demand by the
`skill` tool. No third-party deps — the frontmatter is parsed by a small hand-written
YAML subset (the stdlib has no yaml parser).
"""
from __future__ import annotations

import io
import json
import logging
import os
import re
import shutil
import tempfile
import uuid
import zipfile

_log = logging.getLogger("mini_agent.skills")

DEFAULT_SKILLS_DIR = os.path.expanduser("~/.mini_agent/skills")
DEFAULT_STATE_PATH = os.path.expanduser("~/.mini_agent/skills-state.json")

NAME_RE = re.compile(r"^[a-z0-9][a-z0-9-]*$")
MAX_NAME_LEN = 64
DESC_LIMIT = 1024

MAX_ZIP_SIZE = 10 * 1024 * 1024
MAX_TOTAL_SIZE = 20 * 1024 * 1024
MAX_FILE_SIZE = 5 * 1024 * 1024
MAX_FILES = 100

INJECTION_HEADER = (
    "# Available skills\n"
    "Load a skill's full instructions with the `skill` tool before acting on a matching task.\n\n"
)


class SkillError(Exception):
    """A skill operation failed with a stable `code` for the page to key off."""

    def __init__(self, message: str, code: str):
        super().__init__(message)
        self.message = message
        self.code = code


# ------------------------------------------------------------------- names
def check_name(name: str) -> str:
    if not name or not NAME_RE.match(name) or len(name) > MAX_NAME_LEN:
        raise SkillError(
            f"非法 skill 名：{name!r}（须小写字母/数字/连字符，1–{MAX_NAME_LEN} 位）", "bad_frontmatter"
        )
    return name


def _clip(text: str, n: int = DESC_LIMIT) -> str:
    return (text or "").strip()[:n]


# ----------------------------------------------------------- YAML frontmatter
def parse_frontmatter(text: str) -> tuple[dict, str]:
    """Split a SKILL.md into (meta, body). Raises SkillError('bad_frontmatter') on syntax."""
    text = text.replace("\r\n", "\n").replace("\r", "\n")
    if not text.startswith("---"):
        raise SkillError("SKILL.md 缺少 frontmatter（必须以 --- 开头）", "bad_frontmatter")
    lines = text.split("\n")
    end = None
    for i in range(1, len(lines)):
        if lines[i].strip() == "---":
            end = i
            break
    if end is None:
        raise SkillError("SKILL.md frontmatter 未闭合（缺少结尾的 ---）", "bad_frontmatter")
    meta = _parse_fm_lines(lines[1:end])
    body = "\n".join(lines[end + 1 :])
    return meta, body


def _parse_fm_lines(fm_lines: list[str]) -> dict:
    meta: dict = {}
    i = 0
    n = len(fm_lines)
    while i < n:
        line = fm_lines[i]
        if not line.strip():
            i += 1
            continue
        m = re.match(r"^([a-z][a-z0-9-]*):\s*(.*)$", line)
        if not m:
            raise SkillError(f"frontmatter 行格式非法：{line!r}", "bad_frontmatter")
        key, val = m.group(1), m.group(2)
        if val.startswith("|"):
            # block scalar: following indented lines, joined by \n
            block: list[str] = []
            indent: int | None = None
            i += 1
            while i < n:
                raw = fm_lines[i]
                if raw.strip() == "":
                    block.append("")
                    i += 1
                    continue
                if raw[0] not in (" ", "\t"):
                    break
                if indent is None:
                    indent = len(raw) - len(raw.lstrip(" \t"))
                block.append(raw[indent:] if len(raw) >= indent else raw.lstrip(" \t"))
                i += 1
            while block and block[-1] == "":
                block.pop()
            meta[key] = "\n".join(block)
            continue
        meta[key] = _parse_scalar(val)
        i += 1
    return meta


def _parse_scalar(val: str) -> str:
    val = val.strip()
    if len(val) >= 2 and val[0] in "\"'" and val[-1] == val[0]:
        return val[1:-1]
    return val


# -------------------------------------------------------------------- state
def load_state(state_path: str = DEFAULT_STATE_PATH) -> dict:
    try:
        with open(state_path, encoding="utf-8") as fh:
            data = json.load(fh)
    except (OSError, json.JSONDecodeError):
        return {"disabled": []}
    if not isinstance(data, dict):
        return {"disabled": []}
    disabled = data.get("disabled")
    if not isinstance(disabled, list):
        disabled = []
    return {"disabled": [str(x) for x in disabled]}


def save_state(state: dict, state_path: str = DEFAULT_STATE_PATH) -> None:
    os.makedirs(os.path.dirname(state_path), exist_ok=True)
    tmp = state_path + ".tmp"
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as fh:
        json.dump(state, fh, ensure_ascii=False)
    os.replace(tmp, state_path)


# ------------------------------------------------------------ discovery / list
def dir_stats(root: str) -> tuple[int, int]:
    files = 0
    size = 0
    for dirpath, _dirnames, filenames in os.walk(root):
        for fn in filenames:
            fp = os.path.join(dirpath, fn)
            try:
                size += os.path.getsize(fp)
            except OSError:
                pass
            files += 1
    return files, size


def list_skill_files(root: str) -> list[str]:
    out: list[str] = []
    for dirpath, _dirnames, filenames in os.walk(root):
        for fn in filenames:
            rel = os.path.relpath(os.path.join(dirpath, fn), root).replace("\\", "/")
            out.append(rel)
    return sorted(out)


def list_skills(skills_dir: str = DEFAULT_SKILLS_DIR, state_path: str = DEFAULT_STATE_PATH) -> list[dict]:
    state = load_state(state_path)
    disabled = set(state["disabled"])
    out: list[dict] = []
    try:
        names = os.listdir(skills_dir)
    except OSError:
        return out
    for name in sorted(names):
        if not NAME_RE.match(name):
            continue
        root = os.path.join(skills_dir, name)
        if not os.path.isdir(root):
            continue
        md = os.path.join(root, "SKILL.md")
        if not os.path.isfile(md):
            _log.warning("skill %s 缺少 SKILL.md，跳过", name)
            continue
        try:
            with open(md, encoding="utf-8", errors="replace", newline="") as fh:
                text = fh.read()
            meta, _body = parse_frontmatter(text)
        except (OSError, SkillError) as err:
            _log.warning("skill %s 的 SKILL.md 非法，跳过：%s", name, err)
            continue
        if meta.get("name") != name:
            _log.warning("skill %s 的 frontmatter name 与目录名不一致，跳过", name)
            continue
        if not (meta.get("description") or "").strip():
            _log.warning("skill %s 缺少 description，跳过", name)
            continue
        files, size = dir_stats(root)
        out.append(
            {
                "name": name,
                "description": _clip(meta["description"]),
                "enabled": name not in disabled,
                "size": size,
                "files": files,
                "version": str(meta.get("version") or ""),
            }
        )
    return out


# ---------------------------------------------------------------- injection
def skill_block(skills_dir: str = DEFAULT_SKILLS_DIR, state_path: str = DEFAULT_STATE_PATH) -> str:
    skills = [s for s in list_skills(skills_dir, state_path) if s["enabled"]]
    if not skills:
        return ""
    parts = [INJECTION_HEADER]
    for s in skills:
        parts.append(f"## {s['name']}\n{s['description']}\n\n")
    return "".join(parts).rstrip() + "\n"


def skill_block_for(names, skills_dir: str = DEFAULT_SKILLS_DIR, state_path: str = DEFAULT_STATE_PATH) -> str:
    """Injection block for exactly the named skills (name + description), ignoring the global
    enabled state — used by group bots that each select their own skills."""
    if not names:
        return ""
    by_name = {s["name"]: s for s in list_skills(skills_dir, state_path)}
    parts = [INJECTION_HEADER]
    for name in names:
        s = by_name.get(name)
        if s is None:
            continue
        parts.append(f"## {s['name']}\n{s['description']}\n\n")
    if len(parts) == 1:  # header only: none of the requested skills exist
        return ""
    return "".join(parts).rstrip() + "\n"


def enabled_names(skills_dir: str = DEFAULT_SKILLS_DIR, state_path: str = DEFAULT_STATE_PATH) -> list[str]:
    return [s["name"] for s in list_skills(skills_dir, state_path) if s["enabled"]]


def effective_system_prompt(base: str, skills_dir: str = DEFAULT_SKILLS_DIR, state_path: str = DEFAULT_STATE_PATH) -> str:
    block = skill_block(skills_dir, state_path)
    if not block:
        return base
    return (base or "").rstrip() + "\n\n" + block


def effective_tools(base_tools: list[dict], skills_dir: str = DEFAULT_SKILLS_DIR, state_path: str = DEFAULT_STATE_PATH) -> list[dict]:
    tools = list(base_tools)
    if enabled_names(skills_dir, state_path):
        tools.append(create_skill_tool(skills_dir))
    return tools


# --------------------------------------------------------------------- read
def read_skill(name: str, path: str | None = None, skills_dir: str = DEFAULT_SKILLS_DIR) -> dict:
    name = str(name or "").strip().lower()
    check_name(name)
    root = os.path.join(skills_dir, name)
    root_real = os.path.realpath(root)
    if not os.path.isdir(root_real):
        raise SkillError(f"skill 不存在：{name}", "not_found")

    if path:
        rel = str(path).replace("\\", "/")
        if (
            rel.startswith("/")
            or re.match(r"^[a-zA-Z]:", rel)
            or "\x00" in rel
            or any(p == ".." for p in rel.split("/"))
        ):
            raise SkillError(f"非法路径：{path!r}", "invalid_path")
        target = os.path.realpath(os.path.join(root_real, rel))
        try:
            inside = os.path.commonpath([root_real, target]) == root_real
        except ValueError:
            inside = False
        if not inside:
            raise SkillError(f"非法路径：{path!r}", "invalid_path")
        if not os.path.isfile(target):
            raise SkillError(f"文件不存在：{path!r}", "not_found")
        with open(target, encoding="utf-8", errors="replace", newline="") as fh:
            content = fh.read().replace("\r\n", "\n").replace("\r", "\n")
        return {"name": name, "path": rel, "content": content, "files": list_skill_files(root_real)}

    md = os.path.join(root_real, "SKILL.md")
    with open(md, encoding="utf-8", errors="replace", newline="") as fh:
        text = fh.read()
    _meta, body = parse_frontmatter(text)
    return {"name": name, "path": "SKILL.md", "content": body.strip(), "files": list_skill_files(root_real)}


# ------------------------------------------------------------ install / delete
def _is_symlink(info: zipfile.ZipInfo) -> bool:
    return ((info.external_attr >> 16) & 0o170000) == 0o120000  # S_IFLNK


def _chmod_tree(root: str) -> None:
    """Conservative perms: skills are read-only instructions, not executables.

    Windows has no mode bits, so chmod is a harmless no-op there.
    """
    for dirpath, dirnames, filenames in os.walk(root):
        for d in dirnames:
            os.chmod(os.path.join(dirpath, d), 0o700)
        for f in filenames:
            os.chmod(os.path.join(dirpath, f), 0o600)
    os.chmod(root, 0o700)


def _safe_extract(zf: zipfile.ZipFile, dest: str) -> None:
    dest_real = os.path.realpath(dest)
    total_written = 0
    for info in zf.infolist():
        # Windows zip tools write `\` as the separator; normalise before the name ever
        # touches a filesystem path, so POSIX and Windows agree on the layout.
        name = info.filename.replace("\\", "/")
        target = os.path.realpath(os.path.join(dest, name))
        try:
            inside = os.path.commonpath([dest_real, target]) == dest_real
        except ValueError:  # different drives on Windows
            inside = False
        if not inside:
            raise SkillError("zip 含路径穿越", "zip_slip")
        if info.is_dir():
            os.makedirs(target, exist_ok=True)
        else:
            os.makedirs(os.path.dirname(target), exist_ok=True)
            written = 0
            with zf.open(info) as src, open(target, "wb") as out:
                # Bound the actual decompressed bytes, not just the header-declared
                # file_size (a forged header could lie about it).
                while True:
                    chunk = src.read(65536)
                    if not chunk:
                        break
                    written += len(chunk)
                    total_written += len(chunk)
                    if written > MAX_FILE_SIZE:
                        raise SkillError(f"单个文件超过 {MAX_FILE_SIZE // (1024 * 1024)}MB 上限", "too_large")
                    if total_written > MAX_TOTAL_SIZE:
                        raise SkillError(f"解压后总大小超过 {MAX_TOTAL_SIZE // (1024 * 1024)}MB 上限", "too_large")
                    out.write(chunk)


def install_zip(
    zip_bytes: bytes,
    overwrite: bool = False,
    skills_dir: str = DEFAULT_SKILLS_DIR,
    state_path: str = DEFAULT_STATE_PATH,
) -> dict:
    if not zip_bytes:
        raise SkillError("缺少 zip 内容", "not_zip")
    if len(zip_bytes) > MAX_ZIP_SIZE:
        raise SkillError(f"zip 超过 {MAX_ZIP_SIZE // (1024 * 1024)}MB 上限", "too_large")
    try:
        zf = zipfile.ZipFile(io.BytesIO(zip_bytes))
    except (zipfile.BadZipFile, OSError, ValueError):
        raise SkillError("不是有效的 zip 文件", "not_zip")

    with zf:
        infos = zf.infolist()
        files_info = [i for i in infos if not i.is_dir()]
        if len(files_info) > MAX_FILES:
            raise SkillError(f"文件数超过 {MAX_FILES} 上限", "too_large")
        total = sum(i.file_size for i in files_info)
        if total > MAX_TOTAL_SIZE:
            raise SkillError(f"解压后总大小超过 {MAX_TOTAL_SIZE // (1024 * 1024)}MB 上限", "too_large")
        if any(i.file_size > MAX_FILE_SIZE for i in files_info):
            raise SkillError(f"单个文件超过 {MAX_FILE_SIZE // (1024 * 1024)}MB 上限", "too_large")

        tops: set[str] = set()
        name_map: dict[str, str] = {}  # normalised name -> original entry name (for zf.read)
        for info in infos:
            raw = info.filename
            if "\x00" in raw:
                raise SkillError("zip 条目名含非法字符", "zip_slip")
            if info.flag_bits & 0x1:
                raise SkillError("不支持加密 zip", "not_zip")
            if _is_symlink(info):
                raise SkillError("不支持符号链接条目", "zip_slip")
            norm = raw.replace("\\", "/")
            if norm.startswith("/"):
                raise SkillError("zip 含绝对路径条目", "zip_slip")
            if re.match(r"^[a-zA-Z]:", norm) or ":" in raw:
                raise SkillError("zip 条目名含盘符或非法字符（:）", "zip_slip")
            parts = [p for p in norm.split("/") if p not in ("", ".")]
            if any(p == ".." for p in parts):
                raise SkillError("zip 含路径穿越（..）", "zip_slip")
            if norm in name_map:
                raise SkillError("zip 条目名归一后冲突", "zip_slip")
            name_map[norm] = raw
            if parts:
                tops.add(parts[0])

        if len(tops) != 1:
            raise SkillError("zip 必须恰好包含一个顶层目录", "bad_frontmatter")
        name = tops.pop()
        check_name(name)
        root_md = f"{name}/SKILL.md"
        if root_md not in name_map:
            raise SkillError("zip 根目录缺少 SKILL.md", "missing_skill_md")

        md_text = zf.read(name_map[root_md]).decode("utf-8", "replace")
        meta, _body = parse_frontmatter(md_text)
        if not meta.get("name"):
            raise SkillError("SKILL.md frontmatter 缺少 name", "missing_name")
        if meta["name"] != name:
            raise SkillError(f"frontmatter name（{meta['name']!r}）与目录名（{name!r}）不一致", "bad_frontmatter")
        if not (meta.get("description") or "").strip():
            raise SkillError("SKILL.md frontmatter 缺少 description", "bad_frontmatter")

        target = os.path.join(skills_dir, name)
        if os.path.exists(target) and not overwrite:
            raise SkillError(f"同名 skill「{name}」已存在", "duplicate")

        os.makedirs(skills_dir, exist_ok=True)
        stage = tempfile.mkdtemp(prefix=".mini_agent_skill_", dir=skills_dir)
        stage_root = os.path.join(stage, name)
        try:
            _safe_extract(zf, stage)
            if not os.path.isfile(os.path.join(stage_root, "SKILL.md")):
                raise SkillError("zip 根目录缺少 SKILL.md", "missing_skill_md")
            _chmod_tree(stage_root)
            if os.path.exists(target):
                backup = target + ".bak-" + uuid.uuid4().hex[:8]
                os.replace(target, backup)
                try:
                    os.replace(stage_root, target)
                except OSError:
                    os.replace(backup, target)  # roll back on failure
                    raise
                shutil.rmtree(backup, ignore_errors=True)
            else:
                os.replace(stage_root, target)
        finally:
            shutil.rmtree(stage, ignore_errors=True)

    return _skill_info(name, skills_dir, state_path)


def _skill_info(name: str, skills_dir: str, state_path: str) -> dict:
    for s in list_skills(skills_dir, state_path):
        if s["name"] == name:
            return s
    raise SkillError(f"skill 不存在：{name}", "not_found")


def delete_skill(name: str, skills_dir: str = DEFAULT_SKILLS_DIR, state_path: str = DEFAULT_STATE_PATH) -> None:
    name = str(name or "").strip().lower()
    check_name(name)
    root = os.path.join(skills_dir, name)
    if not os.path.isdir(root):
        raise SkillError(f"skill 不存在：{name}", "not_found")
    shutil.rmtree(root)
    state = load_state(state_path)
    if name in state["disabled"]:
        state["disabled"] = [x for x in state["disabled"] if x != name]
        save_state(state, state_path)


def set_enabled(
    name: str,
    enabled: bool,
    skills_dir: str = DEFAULT_SKILLS_DIR,
    state_path: str = DEFAULT_STATE_PATH,
) -> list[dict]:
    name = str(name or "").strip().lower()
    check_name(name)
    if not os.path.isdir(os.path.join(skills_dir, name)):
        raise SkillError(f"skill 不存在：{name}", "not_found")
    state = load_state(state_path)
    disabled = set(state["disabled"])
    if enabled:
        disabled.discard(name)
    else:
        disabled.add(name)
    save_state({"disabled": sorted(disabled)}, state_path)
    return list_skills(skills_dir, state_path)


# --------------------------------------------------------------------- tool
def create_skill_tool(skills_dir: str = DEFAULT_SKILLS_DIR, allowed=None) -> dict:
    allowed_set = None if allowed is None else {str(n).strip().lower() for n in allowed}

    def execute(args: dict, ctx) -> dict:
        name = str(args.get("name") or "").strip().lower()
        path = str(args.get("path") or "").strip() or None
        if allowed_set is not None and name not in allowed_set:
            return {"content": f"skill: 「{name}」不在你的可用 skill 里", "isError": True}
        try:
            result = read_skill(name, path, skills_dir)
        except SkillError as err:
            return {"content": f"skill: {err.message}", "isError": True}
        content = result["content"]
        files = result.get("files") or []
        if files:
            content = content.rstrip() + "\n\n[skill files]\n" + "\n".join(files)
        return {"content": content, "details": {"name": result["name"], "path": result["path"], "files": files}}

    return {
        "name": "skill",
        "description": (
            "Load a skill's full instructions by name, or a bundled file by relative path. "
            "Returns the SKILL.md body (frontmatter removed) and the list of files under the skill. "
            "Pass `path` (relative to the skill) to read a specific bundled file or script."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "name": {"type": "string", "description": "The skill name to load"},
                "path": {"type": "string", "description": "Relative path to a bundled file; omit for the SKILL.md body"},
            },
            "required": ["name"],
        },
        "execute": execute,
    }
