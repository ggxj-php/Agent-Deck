"""最小后台任务：照 DSH tool-jobs 的 job_output/job_list/job_kill 语义。

不做新 UI；模型启动任务后拿 job_id，自己用 job_output 轮询。任务归属当前
workspace 的 owner + 会话，拿不到别的用户、别的会话的 job。这里只提供最小
可用的运行、读取、列举和取消；隔离执行的后台任务取消时会强杀整个 systemd
单元 cgroup，宿主执行的旧路径尽量杀进程树并记录取消原因。
"""
import json
import os
import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor

from .. import sandbox
from ..config import PROJECT_ROOT

_POOL = ThreadPoolExecutor(max_workers=4, thread_name_prefix="taffy-job")
_LOCK = threading.Lock()
_JOBS = {}
_CURRENT_JOB = threading.local()
_PROCESSES = {}
_MAX_JOBS = 64
_RESULT_DIR = os.path.join(PROJECT_ROOT, ".cache", "job_results")
_WAIT_DEFAULT_MS = 30_000
_WAIT_MAX_MS = 600_000


def _owner_key():
    owner = sandbox.current_owner()
    return str(owner) if owner is not None else "shared"


def _session_key():
    session = sandbox.current_session()
    return str(session) if session not in (None, "") else ""


def _scope_key():
    """任务作用域：同一个用户的不同会话也互不可见。"""
    return (_owner_key(), _session_key())


def _result_path(job):
    os.makedirs(_RESULT_DIR, exist_ok=True)
    return os.path.join(_RESULT_DIR, job.id + ".txt")


def _write_result(job, text):
    path = _result_path(job)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8", errors="replace") as fh:
        fh.write(str(text))
    os.replace(tmp, path)
    job.result_path = path


def _read_result(job):
    if job.result_path and os.path.isfile(job.result_path):
        try:
            with open(job.result_path, encoding="utf-8", errors="replace") as fh:
                return fh.read()
        except OSError:
            return ""
    return ""


def _drop_result(job):
    if job.result_path:
        try:
            os.remove(job.result_path)
        except OSError:
            pass
        job.result_path = None


def _cleanup_old_results(max_age=7 * 86400):
    try:
        os.makedirs(_RESULT_DIR, exist_ok=True)
        cutoff = time.time() - max_age
        for name in os.listdir(_RESULT_DIR):
            path = os.path.join(_RESULT_DIR, name)
            try:
                if os.path.isfile(path) and os.path.getmtime(path) < cutoff:
                    os.remove(path)
            except OSError:
                pass
    except OSError:
        pass


class _Job:
    def __init__(self, label, fn, kind="run_code"):
        self.id = "job_" + uuid.uuid4().hex[:10]
        self.label = label
        self.kind = str(kind or "run_code")
        self.owner = _owner_key()
        self.session = _session_key()
        self.status = "running"
        self.detail = ""
        self.started = time.time()
        self.ended = None
        self.result_path = None
        self.error = None
        self.cancelled = False
        self.killed = False
        self.event = threading.Event()
        self.fn = fn
        self.process = None
        self.kill_fn = None


def start_job(label, fn, kind="run_code"):
    """启动一个后台任务，返回模型可读的 JSON 回执。"""
    _cleanup_old_results()
    job = _Job(str(label or "background task")[:120], fn, kind=kind)
    owner = sandbox.current_owner()
    # 会话也要跟着后台线程走：todo / goal / 记忆按 session 隔离，丢了会串号。
    session = sandbox.current_session()
    with _LOCK:
        _JOBS[job.id] = job
        # 超出上限时清掉最早的已结束任务，不碰运行中的
        if len(_JOBS) > _MAX_JOBS:
            for old_id, old in sorted(_JOBS.items(), key=lambda kv: kv[1].started):
                if old.status != "running":
                    _drop_result(old)
                    _JOBS.pop(old_id, None)
                    break

    def _run():
        sandbox.set_owner(owner)
        sandbox.set_session(session)
        _CURRENT_JOB.value = job.id
        try:
            _write_result(job, job.fn())
            job.status = "killed" if job.killed else "completed"
        except Exception as exc:  # noqa: BLE001
            job.error = f"{type(exc).__name__}: {exc}"
            job.status = "failed"
        finally:
            job.ended = time.time()
            _PROCESSES.pop(job.id, None)
            _CURRENT_JOB.value = None
            job.event.set()
            sandbox.set_owner(None)
            sandbox.set_session(None)

    _POOL.submit(_run)
    return json.dumps({
        "job_id": job.id,
        "status": "running",
        "label": job.label,
        "note": "任务在后台运行；用 job_output(job_id, wait=true) 取结果，"
                "不要重复启动同一个任务。",
    }, ensure_ascii=False)


def _get(job_id):
    job = _JOBS.get(str(job_id or ""))
    if job is None or (job.owner, job.session) != _scope_key():
        return None
    return job


def current_job():
    return getattr(_CURRENT_JOB, "value", None)


def is_cancelled():
    """当前后台任务是否已经被取消；隔离执行在步骤之间检查它。"""
    job_id = current_job()
    if not job_id:
        return False
    job = _JOBS.get(job_id)
    return bool(job is not None and job.cancelled)


def register_process(proc, kill_fn):
    """run_code 启动子进程 / 隔离单元客户端后注册，job_kill 可强杀整组。"""
    job_id = current_job()
    if not job_id:
        return
    job = _JOBS.get(job_id)
    if job is None:
        return
    job.process = proc
    job.kill_fn = kill_fn
    _PROCESSES[job_id] = proc


def _status_line(job):
    if job.status == "running":
        return "[status: running]"
    return f"[status: {job.status}]"


def job_output(job_id, wait=False, timeout_ms=None):
    """读后台任务结果；wait=true 最多等 timeout_ms。"""
    job = _get(job_id)
    if job is None:
        return json.dumps({"error": f"找不到后台任务：{job_id}"}, ensure_ascii=False)
    if wait is True:
        try:
            ms = int(timeout_ms if timeout_ms is not None else _WAIT_DEFAULT_MS)
        except (TypeError, ValueError):
            ms = _WAIT_DEFAULT_MS
        ms = max(1, min(ms, _WAIT_MAX_MS))
        job.event.wait(ms / 1000.0)
    if job.status == "running":
        return f"（还在运行）\n{_status_line(job)}"
    if job.error:
        return f"任务失败：{job.error}\n{_status_line(job)}"
    result = _read_result(job)
    return f"{result}\n{_status_line(job)}"


def job_list():
    """列出当前用户 + 当前会话的后台任务。"""
    with _LOCK:
        jobs = [j for j in _JOBS.values() if (j.owner, j.session) == _scope_key()]
    if not jobs:
        return "（没有后台任务）"
    jobs.sort(key=lambda j: j.started)
    return "\n".join(f"{j.id} [{j.kind}] {j.status} — {j.label}" for j in jobs)


def job_kill(job_id, reason=""):
    """请求取消：隔离任务 kill 整个 systemd 单元 cgroup（含子进程），
    宿主执行的旧路径尽量杀进程树；取消标记同时供执行步骤之间查询。"""
    job = _get(job_id)
    if job is None:
        return json.dumps({"error": f"找不到后台任务：{job_id}"}, ensure_ascii=False)
    if job.status != "running":
        return f"job {job.id} 已经结束：{job.status}"
    job.cancelled = True
    job.killed = True
    job.detail = str(reason or "")[:200]
    proc = job.process
    if proc is not None and job.kill_fn is not None:
        try:
            job.kill_fn(proc)
        except Exception:  # noqa: BLE001
            pass
    return f"已请求取消 job {job.id}（已发送强杀，结果以 job_output 为准）\n{_status_line(job)}"


SPECS = [
    {
        "type": "function",
        "function": {
            "name": "job_output",
            "description": "读取后台任务：运行中的任务返回当前输出/状态，结束后返回最终结果。"
                           "wait=true 时最多等待 timeout_ms；不要靠 sleep 忙等。",
            "parameters": {
                "type": "object",
                "properties": {
                    "job_id": {"type": "string", "description": "后台任务 id"},
                    "wait": {"type": "boolean", "description": "是否阻塞等待结束，默认 false"},
                    "timeout_ms": {"type": "integer",
                                   "description": "wait=true 时最长等待毫秒，默认 30000，上限 600000"},
                },
                "required": ["job_id"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "job_list",
            "description": "列出当前用户的后台任务及 id、状态。",
            "parameters": {"type": "object", "properties": {}},
        },
    },
    {
        "type": "function",
        "function": {
            "name": "job_kill",
            "description": "请求取消一个运行中的后台任务。",
            "parameters": {
                "type": "object",
                "properties": {
                    "job_id": {"type": "string", "description": "后台任务 id"},
                    "reason": {"type": "string", "description": "可选原因"},
                },
                "required": ["job_id"],
            },
        },
    },
]
