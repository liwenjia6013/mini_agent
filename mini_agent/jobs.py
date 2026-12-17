"""Background bash jobs: start / list / output / kill.

Process-level registry (not persisted across restarts). A daemon reader thread drains the
child's merged stdout so a full pipe can't block it; output is capped at MAX_JOB_OUTPUT.
The caller (tools.py) passes the shell argv and the kill helper, so this module stays free of
an import cycle with tools.py.
"""
from __future__ import annotations

import json
import locale
import os
import subprocess
import threading
import time
import uuid

__all__ = ["JOB_TOOL_NAMES", "MAX_JOB_OUTPUT", "start", "list_jobs", "get_job",
           "job_output", "kill_job", "build_job_tools"]

JOB_TOOL_NAMES = ("job_list", "job_output", "job_kill")
MAX_JOB_OUTPUT = 256 * 1024  # 256KB

_jobs: dict[str, dict] = {}
_jobs_lock = threading.Lock()


def _decode(b: bytes) -> str:
    for enc in ("utf-8", locale.getpreferredencoding(False), "cp936"):
        try:
            return b.decode(enc)
        except (UnicodeDecodeError, LookupError):
            continue
    return b.decode("utf-8", "replace")


def start(command: str, cwd: str, argv: list[str], kill_fn, extra_env: dict | None = None) -> dict:
    """Spawn a background job and return its registry entry (status "running")."""
    jid = "j_" + uuid.uuid4().hex[:6]
    extra = {} if os.name == "nt" else {"start_new_session": True}
    env = os.environ.copy()
    if extra_env:
        env.update(extra_env)
    proc = subprocess.Popen(argv, cwd=cwd, env=env, stdin=subprocess.DEVNULL,
                            stdout=subprocess.PIPE, stderr=subprocess.STDOUT, **extra)
    job = {"id": jid, "command": command, "cwd": cwd, "status": "running", "exit_code": None,
           "output": bytearray(), "truncated": False, "started": time.time(), "ended": None,
           "proc": proc, "kill_fn": kill_fn, "killed": False}
    with _jobs_lock:
        _jobs[jid] = job
    threading.Thread(target=_reader, args=(job,), daemon=True).start()
    return job


def _read_chunk(stream, n: int) -> bytes:
    # read1() returns whatever is available (not "fill n or EOF"), so progress shows up live.
    if hasattr(stream, "read1"):
        return stream.read1(n)
    return os.read(stream.fileno(), n)


def _reader(job: dict) -> None:
    proc = job["proc"]
    buf = job["output"]
    try:
        while True:
            chunk = _read_chunk(proc.stdout, 8192)
            if not chunk:
                break
            buf.extend(chunk)
            if len(buf) > MAX_JOB_OUTPUT:
                del buf[MAX_JOB_OUTPUT:]
                job["truncated"] = True
    except Exception:  # noqa: BLE001 - reading a killed child can raise; the wait() below settles it
        pass
    finally:
        try:
            proc.stdout.close()
        except Exception:  # noqa: BLE001
            pass
    code = proc.wait()
    with _jobs_lock:
        if job.get("killed"):
            job["status"] = "killed"
        else:
            job["status"] = "done" if code == 0 else "failed"
        job["exit_code"] = code
        job["ended"] = time.time()


def list_jobs() -> list[dict]:
    with _jobs_lock:
        jobs = list(_jobs.values())
    out = [{"id": j["id"], "status": j["status"], "command": j["command"],
            "exit_code": j["exit_code"], "started": j["started"]} for j in jobs]
    out.sort(key=lambda x: x["started"])
    return out


def get_job(jid: str) -> dict | None:
    with _jobs_lock:
        return _jobs.get(jid)


def job_output(jid: str, wait: float = 0) -> dict | None:
    job = get_job(jid)
    if job is None:
        return None
    deadline = time.monotonic() + wait
    while job["status"] == "running" and time.monotonic() < deadline:
        time.sleep(0.05)
    return {
        "id": job["id"], "status": job["status"], "exit_code": job["exit_code"],
        "command": job["command"], "output": _decode(bytes(job["output"])),
        "truncated": job.get("truncated", False),
    }


def kill_job(jid: str) -> dict | None:
    job = get_job(jid)
    if job is None:
        return None
    if job["status"] == "running":
        job["killed"] = True
        try:
            job["kill_fn"](job["proc"])
        except Exception:  # noqa: BLE001
            pass
        job["status"] = "killed"
    return {"id": job["id"], "status": job["status"]}


def build_job_tools() -> list[dict]:
    def _err(msg):
        return {"content": msg, "isError": True}

    def _list(args, ctx):
        return {"content": json.dumps(list_jobs(), ensure_ascii=False)}

    def _output(args, ctx):
        jid = str(args.get("id") or "").strip()
        if not jid:
            return _err("job_output 需要 id")
        try:
            wait = float(args.get("wait") or 0)
        except (TypeError, ValueError):
            wait = 0.0
        wait = min(max(wait, 0.0), 60.0)  # never let the model block for more than a minute
        out = job_output(jid, wait)
        if out is None:
            return _err(f"找不到任务：{jid}")
        text = out["output"]
        if out.get("truncated"):
            text += f"\n[output truncated at {MAX_JOB_OUTPUT // 1024}KB]"
        summary = f"status: {out['status']} · exit code: {out['exit_code']}\n\n{text.rstrip()}"
        return {"content": summary,
                "details": {"jobId": jid, "status": out["status"], "exitCode": out["exit_code"]}}

    def _kill(args, ctx):
        jid = str(args.get("id") or "").strip()
        if not jid:
            return _err("job_kill 需要 id")
        out = kill_job(jid)
        if out is None:
            return _err(f"找不到任务：{jid}")
        if out["status"] not in ("running", "killed"):
            return _err(f"任务 {jid} 已结束（{out['status']}）")
        return {"content": f"已停止任务 {jid}"}

    return [
        {
            "name": "job_list",
            "description": "列出所有后台 bash 任务：id、状态、命令、退出码、开始时间。",
            "parameters": {"type": "object", "properties": {}},
            "execute": _list,
        },
        {
            "name": "job_output",
            "description": "读取一个后台任务的状态与输出。id 是任务 id；wait 可选，最多等 N 秒。",
            "parameters": {
                "type": "object",
                "properties": {
                    "id": {"type": "string", "description": "任务 id（j_xxxxxx）"},
                    "wait": {"type": "number", "description": "最多等待 N 秒"},
                },
                "required": ["id"],
            },
            "execute": _output,
        },
        {
            "name": "job_kill",
            "description": "停止一个正在运行的后台任务（杀进程树）。id 是任务 id。",
            "parameters": {
                "type": "object",
                "properties": {"id": {"type": "string", "description": "任务 id（j_xxxxxx）"}},
                "required": ["id"],
            },
            "execute": _kill,
        },
    ]
