"""隔离执行：所有编译 / 脚本执行都走独立的 systemd 临时单元。

设计边界（受控联网 + 隔离执行）：

- 显式部署开关 ``TAFFY_EXEC_MODE=systemd``。systemd 服务进程（存在 ``INVOCATION_ID``）
  强制隔离：模式变量缺失 / 笔误也不回退宿主；只有非服务进程（开发）才按开关决定，
  未显式开启时保留旧的非生产开发行为（宿主直跑，见 ``deck/tools/runner.py``）。
- 身份只来自服务端（``sandbox.current_owner()``，线上正整数用户 id）。缺身份、身份
  不是正整数、带路径成分，一律拒绝。模型侧不能传角色 / uid / 运行目录。
- 每个任务在 ``TAFFY_EXEC_BASE`` 下先挂一个 **任务独立 tmpfs**
  （size=192M、nr_inodes=30000、nodev、nosuid、mode=0700），临时根 ``root`` 与
  ``work``（用户工作区副本，上限 128 MiB）/ ``scratch`` / ``tmp`` 都在这块任务盘上；
  任务结束可靠 umount 后再清理，卸载失败保留现场、绝不 rm 仍挂载的树。
- 单元用 ``RootDirectory=`` 指向真实空临时目录（不直接覆盖宿主 /），只读 bind
  ``/usr`` 和技能目录到 ``/opt/taffy-skills``，``/tmp`` 是独立限量 tmpfs；进程用
  ``setpriv`` 降到每用户固定的无特权数值 UID（不建系统账号、不改宿主用户目录属主、
  不 chmod 777、不递归 chown 宿主）。
- 资源限额：1 核、512 MiB 内存、64 进程、60 秒、输出 256 KiB；单用户并发 1、
  全局并发 2。取消 / 超时 kill 整个 unit cgroup。
- 身份 / 策略：``sandbox.current_owner()`` 必须是服务端正整数；执行前、拿到并发锁后、
  写回前都实时 ``resolve_policy`` 查库，``run_code`` 被撤销 / 封禁 / 降级即拒绝，
  绝不回退宿主执行。
- 可信侧回写：逐文件 sha256 与复制时基线比对，拒绝符号链接、特殊文件、越界路径，
  检测宿主侧并发修改，临时文件 + ``os.replace`` 原子写入；只回写当前用户工作区。
- 受控联网（仅 Python / Node 脚本运行步）：默认按脚本是否使用网络库自动判断；
  联网时只复制当前脚本所在父目录作为项目副本，排除 .git / 密钥 / 凭据 / 链接，
  任务专属 0600 socket 只读挂进 ``/run/taffy-egress.sock``，``PrivateNetwork=yes``
  始终不关，脚本只能经 ``127.0.0.1:18080`` 回环桥走宿主出口；网络关闭或未授权时
  明确拒绝，不偷偷直连。

部署前提（缺任何一条 ``probe()`` 返回不就绪，执行被拒绝）：

- 主进程 root，systemd 255 作为 init（``/run/systemd/system`` 存在）。
- 安装 ``systemd-run``、``systemctl``、``setpriv``、``mount``、``umount``；``/usr`` 内
  提供 python3 / node / gcc / g++ / javac / java 等运行入口。
- ``TAFFY_EXEC_BASE`` 目录存在、root 所有、组/其他不可写、位于可执行的 tmpfs 上
  （base 只放任务盘挂载点，可以较小；每任务盘自身限 192M）。
- ``TAFFY_EXEC_UID_REGISTRY`` 指到持久文件（默认项目 ``.cache/exec_uids.json``），
  保证每个用户拿到的临时 UID 固定且不撞车；注册表损坏 / 重复 / 越界一律 fail closed，
  不清空重建。

环境变量（服务端部署配置，不是模型参数）：

- ``TAFFY_EXEC_MODE``：非 systemd 进程（开发）用 ``systemd`` 显式开启；空 / ``off`` 关闭。
  systemd 服务进程（存在 ``INVOCATION_ID``）强制隔离。
- ``TAFFY_EXEC_BASE``：任务盘挂载区，默认 ``/var/lib/taffy-exec``。
- ``TAFFY_EXEC_UID_MIN`` / ``TAFFY_EXEC_UID_MAX``：临时 UID 区间，默认 200000–299999。
- ``TAFFY_EXEC_UID_REGISTRY``：owner → UID 持久映射文件。
- ``TAFFY_EXEC_COPY_MIB``：副本上限，默认 128。
- ``TAFFY_EXEC_QUEUE_SECONDS``：并发忙时最长排队秒数，默认 20。
- ``TAFFY_EXEC_PYTHON`` / ``TAFFY_EXEC_NODE``：显式指定解释器（可选）。
"""
import contextlib
import dataclasses
import glob
import hashlib
import json
import locale
import os
import re
import shutil
import stat
import subprocess
import sys
import tempfile
import threading
import time
import uuid
from typing import Optional

from . import execution_access, sandbox
from .config import CXX, PROJECT_ROOT

# ---------------- 限额常量 ----------------

COPY_LIMIT_BYTES = 128 * 1024 * 1024
WRITE_BACK_LIMIT_BYTES = COPY_LIMIT_BYTES
OUTPUT_LIMIT_BYTES = 256 * 1024
MAX_TIMEOUT = 60
MAX_ENTRIES = 20000
MAX_ARGS = 64
MAX_ARG_BYTES = 4096
MAX_STDIN_BYTES = 1024 * 1024
MEMORY_MAX = "512M"
TASKS_MAX = "64"
CPU_QUOTA = "100%"
TASK_TMPFS_OPTIONS = "size=192M,nr_inodes=30000,nodev,nosuid,mode=0700"
SKILLS_MOUNT = "/opt/taffy-skills"
WORK = "/work"
SCRATCH_MOUNT = "/scratch"
HOME = "/tmp"
MANAGED_SKILLS_LINK = "skills"

# 只有 Python / Node 适配了受控联网；编译语言和技能默认离线。
NETWORK_LANGUAGES = frozenset({"python", "node"})

# 判断脚本是否主动使用网络库（用于 network=None 时的默认自动启用）。
_PY_NETWORK_RE = re.compile(
    r"(?m)^[ \t]*(?:import|from)[ \t]+"
    r"(?:socket|ssl|urllib(?:\.\w+)*|http\.client|http\.server|ftplib|smtplib|"
    r"telnetlib|requests|httpx|aiohttp|urllib3|websockets|xmlrpc(?:\.\w+)*)\b"
)
_NODE_NETWORK_RE = re.compile(
    r"""(?:require\s*\(\s*|from\s+|import\s*\(\s*)["'`](?:node:)?(?:https?|tls|net|"""
    r"""http2|dgram)["'`]|\bfetch\s*\("""
)
_NETWORK_PATTERNS = {"python": _PY_NETWORK_RE, "node": _NODE_NETWORK_RE}

# 联网项目副本要排除的密钥 / 凭据 / 版本库控制目录（任何深度）。
_SENSITIVE_NAMES = frozenset({
    ".git", ".hg", ".svn", ".ssh", ".env", ".netrc", ".npmrc", ".pypirc",
    ".git-credentials", "node_modules", "__pycache__", "credentials",
    "id_rsa", "id_dsa", "id_ecdsa", "id_ed25519",
})
_SENSITIVE_SUFFIXES = (".pem", ".key", ".p12", ".pfx", ".keystore", ".jks")

LANGUAGE_BY_EXT = {
    ".py": "python",
    ".js": "node",
    ".mjs": "node",
    ".cjs": "node",
    ".c": "c",
    ".cc": "cpp",
    ".cpp": "cpp",
    ".cxx": "cpp",
    ".java": "java",
}
SUPPORTED_LANGUAGES = frozenset(LANGUAGE_BY_EXT.values())

_SETPRIV = "/usr/bin/setpriv"
_SYSTEMD_RUN = "/usr/bin/systemd-run"
_SYSTEMCTL = "/usr/bin/systemctl"
_ENV = "/usr/bin/env"
_ABS_PATH = re.compile(r"^(?:[A-Za-z]:[\\/]|\\\\|/)")


class ExecutionDenied(RuntimeError):
    """请求不合法或身份缺失：拒绝执行，不回退宿主。"""


class ExecutionUnavailable(RuntimeError):
    """隔离环境未就绪 / 配置不完整：fail closed，不回退宿主。"""


class ExecutionBusy(RuntimeError):
    """并发额度用满且排队超时。"""


@dataclasses.dataclass(frozen=True)
class TaskSpec:
    """服务端构造的执行请求。

    owner / language / path 都由服务端填：owner 来自登录态，path 已经过
    ``sandbox.safe_path`` 语义校验。模型侧只能控制 args / stdin / timeout。
    on_start、is_cancelled 是服务端内部回调（后台任务强杀登记、取消查询）。
    """

    owner: object
    language: str
    path: str
    args: tuple = ()
    stdin: str = ""
    timeout: int = 20
    skill_script: bool = False
    network: object = None          # None = 自动按脚本是否使用网络库决定；True / False 显式
    on_start: object = None
    is_cancelled: object = None
    label: str = ""

    def __post_init__(self):
        if self.args is None:
            object.__setattr__(self, "args", ())
        elif isinstance(self.args, (list, tuple)):
            object.__setattr__(self, "args", tuple(self.args))
        if self.network is not None and not isinstance(self.network, bool):
            raise ExecutionDenied("network 只能是布尔值或省略（自动判断）")


@dataclasses.dataclass
class TaskResult:
    exit_code: Optional[int]
    output: str = ""
    timed_out: bool = False
    output_limited: bool = False
    cancelled: bool = False
    compile_failed: bool = False
    warnings: list = dataclasses.field(default_factory=list)


# ---------------- 部署配置 / 就绪检查 ----------------

def running_under_systemd() -> bool:
    """当前进程是不是 systemd 服务（生产主服务一定有 INVOCATION_ID）。"""
    return bool(os.environ.get("INVOCATION_ID", "").strip())


def isolation_enabled() -> bool:
    """systemd 服务进程强制隔离；非服务进程（开发）才看显式开关。

    生产服务里宁可拒绝执行也不回退宿主：模式变量缺失、写错、被改掉都不影响这里。
    """
    if running_under_systemd():
        return True
    mode = os.environ.get("TAFFY_EXEC_MODE", "").strip().lower()
    return mode in {"1", "on", "true", "yes", "systemd", "isolated"}


def _euid() -> int:
    getter = getattr(os, "geteuid", None)
    return getter() if getter else -1


def _env_int(name: str, default: int, low: int, high: int) -> int:
    try:
        value = int(os.environ.get(name, "").strip() or default)
    except (TypeError, ValueError):
        value = default
    return max(low, min(value, high))


def _base() -> str:
    raw = os.environ.get("TAFFY_EXEC_BASE", "").strip() or "/var/lib/taffy-exec"
    return os.path.realpath(raw)


def _uid_range():
    return (
        _env_int("TAFFY_EXEC_UID_MIN", 200000, 1000, 2**31 - 2),
        _env_int("TAFFY_EXEC_UID_MAX", 299999, 1000, 2**31 - 2),
    )


def _registry_path() -> str:
    raw = os.environ.get("TAFFY_EXEC_UID_REGISTRY", "").strip()
    if raw:
        return os.path.realpath(raw)
    return os.path.join(PROJECT_ROOT, ".cache", "exec_uids.json")


def _copy_limit() -> int:
    return _env_int("TAFFY_EXEC_COPY_MIB", 128, 1, 4096) * 1024 * 1024


def _queue_wait() -> int:
    return _env_int("TAFFY_EXEC_QUEUE_SECONDS", 20, 0, 300)


def _unescape_mount_info(text: str) -> str:
    return (text.replace("\\040", " ").replace("\\011", "\t")
            .replace("\\012", "\n").replace("\\134", "\\"))


def _parse_mountinfo(line: str):
    """解析 /proc/self/mountinfo 的一行，返回 dict 或 None。

    格式：``id parent major:minor root mountpoint options [optional...] - fstype source superopts``。
    可选的 ``[optional...]`` 字段数量和内容都不固定（shared:X / master:Y / 0 等），
    不能按固定下标取 fstype —— 必须用独立的分隔符 ``-`` 定位，fstype 在它后面 +1，
    source 在 +2，superopts 在 +3（superopts 里才是 size= / noexec 这些真选项）。
    """
    parts = line.split()
    if len(parts) < 7:
        return None
    separator = None
    for index, token in enumerate(parts):
        if token == "-":
            separator = index
            break
    if separator is None or len(parts) <= separator + 3:
        return None
    return {
        "point": _unescape_mount_info(parts[4]).rstrip("/") or "/",
        "options": parts[5],
        "fstype": parts[separator + 1],
        "source": parts[separator + 2],
        "super": " ".join(parts[separator + 3:]),
    }


def _mount_entry(path: str):
    """找覆盖 path 的挂载点（最长前缀），返回 dict 或 None。"""
    target = os.path.realpath(path).rstrip("/") or "/"
    best = None
    try:
        with open("/proc/self/mountinfo", encoding="utf-8", errors="replace") as fh:
            for line in fh:
                entry = _parse_mountinfo(line)
                if entry is None:
                    continue
                point = entry["point"]
                if point == target or target.startswith(point.rstrip("/") + "/"):
                    if best is None or len(point) > len(best["point"]):
                        best = entry
    except OSError:
        return None
    return best


def _check_base() -> str:
    """部署前提：root 所有、组/其他不可写、可执行 tmpfs 的副本区。返回问题或空串。"""
    base = _base()
    if base == "/":
        return "TAFFY_EXEC_BASE 不能是 /"
    try:
        info = os.lstat(base)
    except FileNotFoundError:
        return f"副本区不存在：{base}（部署时请挂限额 tmpfs）"
    except OSError as exc:
        return f"副本区不可访问：{exc}"
    if not stat.S_ISDIR(info.st_mode):
        return f"副本区不是目录：{base}"
    if info.st_uid != 0:
        return f"副本区必须 root 所有：{base}"
    if info.st_mode & 0o022:
        return f"副本区不能对组/其他可写：{base}"
    mount = _mount_entry(base)
    if mount is None:
        return "读不到 /proc/self/mountinfo，无法确认副本区文件系统"
    if mount["fstype"] != "tmpfs":
        return f"副本区必须是限量 tmpfs（现在是 {mount['fstype']}）：{base}"
    flags = (mount["options"] + "," + mount["super"]).split(",")
    if "noexec" in flags:
        return f"副本区所在 tmpfs 不能带 noexec（编译产物要在里面执行）：{base}"
    return ""


def probe():
    """返回 (是否就绪, 原因)。不就绪时 run_task 直接拒绝，不回退宿主。"""
    if not isolation_enabled():
        return False, "TAFFY_EXEC_MODE 未显式开启（部署开关）"
    if _euid() != 0:
        return False, "主进程不是 root，无法建立隔离单元"
    for tool in (_SYSTEMD_RUN, _SYSTEMCTL, _SETPRIV):
        if not os.path.isfile(tool):
            return False, f"缺少 {tool}"
    for tool in ("mount", "umount"):
        if not shutil.which(tool):
            return False, f"缺少 {tool}（每任务独立 tmpfs 需要）"
    if not os.path.isdir("/run/systemd/system"):
        return False, "systemd 未作为 init 运行"
    problem = _check_base()
    if problem:
        return False, problem
    low, high = _uid_range()
    if not (1000 <= low < high):
        return False, f"临时 UID 区间不合法：{low}-{high}"
    return True, ""


# ---------------- 每任务独立 tmpfs 任务盘 ----------------

@dataclasses.dataclass(frozen=True)
class TaskStaging:
    """一次任务的独立临时盘（mount 已就绪时由 task_staging 产出）。"""

    base: str
    path: str
    root: str
    work: str
    scratch: str
    tmp: str
    uid: int


def _mount_binary() -> str:
    path = shutil.which("mount") or "/usr/bin/mount"
    if not os.path.isfile(path):
        raise ExecutionUnavailable("缺少 mount，无法建立每任务独立 tmpfs")
    return path


def _umount_binary() -> str:
    path = shutil.which("umount") or "/usr/bin/umount"
    if not os.path.isfile(path):
        raise ExecutionUnavailable("缺少 umount，无法回收每任务独立 tmpfs")
    return path


def _mount_task_tmpfs(path: str) -> None:
    """在 path 上挂任务专属 tmpfs；挂不上 / 校验失败就拒绝执行。"""
    mount = _mount_binary()
    try:
        result = subprocess.run(
            [mount, "-t", "tmpfs", "-o", TASK_TMPFS_OPTIONS, "tmpfs", path],
            env=_client_env(), stdin=subprocess.DEVNULL,
            capture_output=True, text=True, timeout=20,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        raise ExecutionUnavailable(f"任务临时盘挂载失败：{exc}")
    if result.returncode != 0:
        detail = (result.stderr or result.stdout or "").strip()[:300]
        raise ExecutionUnavailable(f"任务临时盘挂载失败：{detail}")
    entry = _mount_entry(path)
    target = os.path.realpath(path)
    if entry is None or entry["point"] != target or entry["fstype"] != "tmpfs":
        _unmount_task_tmpfs(path)
        raise ExecutionUnavailable("任务临时盘挂载校验失败（不是预期的独立 tmpfs）")


def _unmount_task_tmpfs(path: str) -> bool:
    """卸载任务盘；返回是否已确认卸载。失败时保留现场，绝不返回“可清理”。"""
    target = os.path.realpath(path)
    try:
        umount = _umount_binary()
    except ExecutionUnavailable:
        return False
    for args in ([umount, target], [umount, "-l", target]):
        try:
            subprocess.run(
                args, env=_client_env(), stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=20,
            )
        except (OSError, subprocess.SubprocessError):
            continue
        entry = _mount_entry(target)
        if entry is None or entry["point"] != target:
            return True
    return False


@contextlib.contextmanager
def task_staging(owner_key, uid=None):
    """每任务独立 tmpfs 的上下文管理器（隔离执行器与绘图/校验复用）。

    - 在受控 ``TAFFY_EXEC_BASE`` 下建任务目录，并挂独立 tmpfs：
      size=192M、nr_inodes=30000、nodev、nosuid、mode=0700。
    - 产出 ``TaskStaging``：临时根 ``root`` 与 ``work`` / ``scratch`` / ``tmp`` 都在
      这块任务盘上（绝对路径）；``work/scratch/tmp`` 已 chown 给任务 UID（0700），
      ``root`` 已预建（0755 root 所有），``_build_rootdir`` 对已存在的 root 幂等。
    - 退出时先可靠 umount 再删目录；卸载确认失败则保留现场、抛
      ``ExecutionUnavailable``（绝不 rm 仍挂载的树）。
    """
    owner_key = _validate_owner(owner_key)
    if uid is None:
        uid = _assign_uid(owner_key)
    else:
        try:
            uid = int(uid)
        except (TypeError, ValueError):
            raise ExecutionDenied("任务 UID 必须是正整数")
        if uid <= 0:
            raise ExecutionDenied("任务 UID 必须是非 root 正整数")
    base = _base()
    if not os.path.isdir(base):
        raise ExecutionUnavailable(f"任务盘挂载区不存在：{base}")
    path = tempfile.mkdtemp(prefix="task-", dir=base)
    os.chmod(path, 0o700)
    mounted = False
    try:
        _mount_task_tmpfs(path)
        mounted = True
        root = os.path.join(path, "root")
        work = os.path.join(path, "work")
        scratch = os.path.join(path, "scratch")
        tmp = os.path.join(path, "tmp")
        os.mkdir(root, 0o755)
        for directory in (work, scratch, tmp):
            os.mkdir(directory, 0o700)
            _chown(directory, uid, uid)
            os.chmod(directory, 0o700)
        yield TaskStaging(
            base=base, path=path, root=root, work=work,
            scratch=scratch, tmp=tmp, uid=uid,
        )
    finally:
        unmounted = _unmount_task_tmpfs(path)
        if unmounted:
            shutil.rmtree(path, ignore_errors=True)
        elif mounted:
            # 绝不删仍挂载的树：保留现场，让部署侧能看到并处理。
            if sys.exc_info()[0] is None:
                raise ExecutionUnavailable(f"任务临时盘卸载失败，已保留现场：{path}")
            print(f"警告：任务临时盘卸载失败，已保留现场：{path}", file=sys.stderr)


# ---------------- 并发额度 ----------------

_GLOBAL = threading.BoundedSemaphore(2)
_OWNER_GUARD = threading.Lock()
_OWNER_LOCKS = {}


def _acquire_slot(owner: str):
    with _OWNER_GUARD:
        lock = _OWNER_LOCKS.setdefault(owner, threading.Lock())
    wait = _queue_wait()
    if not _GLOBAL.acquire(timeout=wait):
        raise ExecutionBusy("执行环境已达到全局并发上限（2），稍后再试")
    try:
        if not lock.acquire(timeout=wait):
            raise ExecutionBusy("同一用户已有执行任务在跑，稍后再试")
    except BaseException:
        _GLOBAL.release()
        raise
    return lock


def _release_slot(lock):
    try:
        lock.release()
    finally:
        _GLOBAL.release()


# ---------------- 身份 / 参数校验 ----------------

def _validate_owner(owner) -> str:
    if owner is None:
        raise ExecutionDenied("缺少可信用户身份（owner），隔离执行拒绝运行")
    if isinstance(owner, bool):
        raise ExecutionDenied("用户身份不合法（owner），隔离执行拒绝运行")
    if isinstance(owner, int):
        uid = owner
    elif isinstance(owner, str):
        text = owner.strip()
        if not text.isdigit():
            raise ExecutionDenied("用户身份必须是服务端登录态里的正整数 id，拒绝执行")
        uid = int(text)
    else:
        raise ExecutionDenied("用户身份类型不合法，隔离执行拒绝运行")
    if uid <= 0 or uid > 2**31 - 1:
        raise ExecutionDenied("用户身份超出合法范围，隔离执行拒绝运行")
    return str(uid)


def _validate_language(language) -> str:
    text = str(language or "").strip().lower()
    if text not in SUPPORTED_LANGUAGES:
        raise ExecutionDenied(f"不支持的语言：{language}")
    return text


def _validate_args(args) -> tuple:
    if args is None:
        return ()
    if isinstance(args, str):
        raise ExecutionDenied("args 必须是字符串数组，不能是单个字符串")
    try:
        items = list(args)
    except TypeError:
        raise ExecutionDenied("args 必须是字符串数组")
    if len(items) > MAX_ARGS:
        raise ExecutionDenied(f"参数太多（上限 {MAX_ARGS} 个）")
    out = []
    for item in items:
        text = str(item)
        if len(text.encode("utf-8", "replace")) > MAX_ARG_BYTES:
            raise ExecutionDenied("单个参数过长，拒绝执行")
        if "\x00" in text:
            raise ExecutionDenied("参数里不能含 NUL")
        segs = text.replace("\\", "/").split("/")
        if _ABS_PATH.match(text) or ".." in segs:
            raise ExecutionDenied(
                f"参数 {text!r} 看着是绝对路径或越界路径；参数只能传普通值"
            )
        out.append(text)
    return tuple(out)


def _validate_stdin(stdin) -> str:
    text = "" if stdin is None else str(stdin)
    if len(text.encode("utf-8", "replace")) > MAX_STDIN_BYTES:
        raise ExecutionDenied(f"标准输入过长（上限 {MAX_STDIN_BYTES // 1024} KiB）")
    return text


def _clamp_timeout(timeout) -> int:
    try:
        value = int(timeout)
    except (TypeError, ValueError):
        value = 20
    return max(1, min(value, MAX_TIMEOUT))


def _inside(path: str, root: str) -> bool:
    try:
        path = os.path.realpath(path)
        root = os.path.realpath(root)
    except OSError:
        return False
    return path == root or path.startswith(root.rstrip(os.sep) + os.sep)


def _skills_root() -> str:
    return os.path.realpath(os.path.join(sandbox.WORKSPACE, "skills"))


def _resolve_source(spec, owner_key: str, language: str):
    """校验路径并返回 (宿主绝对路径, 相对路径, 是否技能脚本)。"""
    session_id = sandbox.current_session()
    raw = str(spec.path or "")
    if not raw or "\x00" in raw or len(raw) > 1024:
        raise ExecutionDenied("文件路径不合法")
    try:
        full = sandbox.safe_path(raw, owner=owner_key)
    except ValueError as exc:
        raise ExecutionDenied(str(exc))
    try:
        info = os.lstat(full)
    except OSError:
        raise ExecutionDenied(f"文件不存在：{raw}")
    if not stat.S_ISREG(info.st_mode):
        raise ExecutionDenied("只能运行普通文件（不接受符号链接 / 目录 / 设备）")
    ext = os.path.splitext(full)[1].lower()
    if LANGUAGE_BY_EXT.get(ext) != language:
        raise ExecutionDenied(f"语言与文件扩展名不匹配：{language} / {ext or '无扩展名'}")
    skills_root = _skills_root()
    # 源文件归属和后续副本 / 回写必须使用同一会话根；显式固定当前线程
    # 的服务端会话身份，避免默认根回退到账号级目录或另一个会话。
    user_root = os.path.realpath(
        sandbox.user_workspace(owner_key, session_id=session_id)
    )
    in_skill = _inside(full, skills_root)
    in_user = _inside(full, user_root)
    if spec.skill_script and not in_skill:
        raise ExecutionDenied("技能脚本标记与路径不符，拒绝执行")
    if not spec.skill_script and not in_user:
        raise ExecutionDenied("执行路径不在本人工作区，拒绝执行")
    if in_skill:
        rel = os.path.relpath(full, skills_root)
    else:
        rel = os.path.relpath(full, user_root)
    if rel.startswith("..") or os.path.isabs(rel):
        raise ExecutionDenied("执行路径越界，拒绝执行")
    return full, rel.replace(os.sep, "/"), in_skill


# ---------------- 身份策略 / 联网范围 ----------------

def _authorized_policy(owner_key: str):
    """实时查库确认执行身份；任何异常都拒绝，绝不回退宿主执行。"""
    try:
        return execution_access.require_run_code(int(owner_key))
    except execution_access.AccessDenied as exc:
        raise ExecutionDenied(str(exc))


def _require_network_allowed(policy, requested: bool):
    """申请联网时网络必须已授权（basic / extended）；off 直接拒绝，不偷偷直连。"""
    if requested and policy.network == "off":
        raise ExecutionDenied("联网未授权（网络已关闭），拒绝执行")


def _script_uses_network(full: str, language: str) -> bool:
    """读脚本源码判断是否用了网络库；读不到就按不联网处理（失败即离线）。"""
    pattern = _NETWORK_PATTERNS.get(language)
    if pattern is None:
        return False
    try:
        fd = os.open(full, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
        with os.fdopen(fd, "r", encoding="utf-8", errors="replace") as fh:
            text = fh.read(256 * 1024)
    except OSError:
        return False
    return bool(pattern.search(text))


def effective_network(full: str, language: str, skill_script: bool, requested):
    """把模型/服务端的 network 请求归一成是否联网运行。

    - ``True``：只在本人 Python / Node 普通脚本上允许；技能和编译语言拒绝；
    - ``False``：显式离线（运行时由审计钩子拒绝网络动作，不偷偷直连）；
    - ``None``：默认自动——脚本里 import / require 了网络库才申请联网。
    """
    if requested is not None and not isinstance(requested, bool):
        raise ExecutionDenied("network 只能是布尔值或省略（自动判断）")
    if requested is True:
        if skill_script:
            raise ExecutionDenied("技能脚本默认离线，不能申请联网")
        if language not in NETWORK_LANGUAGES:
            raise ExecutionDenied("只有 Python / Node 脚本支持受控联网")
        return True
    if requested is False:
        return False
    if skill_script or language not in NETWORK_LANGUAGES:
        return False
    return _script_uses_network(full, language)


def authorize_owner(owner):
    """公开入口：owner 必须是服务端正整数且 ``run_code`` 允许；返回实时 Policy。"""
    return _authorized_policy(_validate_owner(owner))


def _is_sensitive_name(name: str) -> bool:
    """联网项目副本要排除的 .git / 密钥 / 凭据名字（任何深度）。"""
    if not isinstance(name, str) or not name:
        return False
    lowered = name.casefold()
    if lowered in _SENSITIVE_NAMES:
        return True
    if lowered.endswith(_SENSITIVE_SUFFIXES):
        return True
    if lowered.startswith(("id_rsa", "id_dsa", "id_ecdsa", "id_ed25519", ".env")):
        return True
    return "credential" in lowered or "secret" in lowered


def _protected_rel(key: str, protected) -> bool:
    """``key``（或它的某个祖先）是脚本自身路径：副本不能把要跑的脚本排除掉。"""
    for item in protected:
        if key == item or item.startswith(key.rstrip("/") + "/"):
            return True
    return False


# ---------------- UID 分配 ----------------

_UID_LOCK = threading.Lock()


def _load_uid_registry(path: str):
    """读取并校验 owner → UID 注册表；损坏 / 重复 / 越界一律 fail closed。"""
    if not os.path.exists(path):
        return {"owners": {}}
    try:
        with open(path, encoding="utf-8") as fh:
            loaded = json.load(fh)
    except (OSError, ValueError) as exc:
        raise ExecutionUnavailable(f"UID 注册表不可读或损坏，拒绝重建：{exc}")
    if not isinstance(loaded, dict) or not isinstance(loaded.get("owners"), dict):
        raise ExecutionUnavailable("UID 注册表结构损坏，拒绝重建")
    low, high = _uid_range()
    seen = set()
    for key, value in loaded["owners"].items():
        try:
            key_int = int(str(key).strip())
            uid = int(value)
        except (TypeError, ValueError):
            raise ExecutionUnavailable("UID 注册表含非法条目，拒绝重建")
        if key_int <= 0:
            raise ExecutionUnavailable("UID 注册表含非法 owner，拒绝重建")
        if not (low <= uid <= high):
            raise ExecutionUnavailable(f"UID 注册表条目越界（{key}->{value}），拒绝重建")
        if uid in seen:
            raise ExecutionUnavailable(f"UID 注册表重复分配 {uid}，拒绝重建")
        seen.add(uid)
    return loaded


def _assign_uid(owner_key: str) -> int:
    low, high = _uid_range()
    path = _registry_path()
    with _UID_LOCK:
        data = _load_uid_registry(path)
        owners = data["owners"]
        existing = owners.get(owner_key)
        if existing is not None:
            return int(existing)
        used = {int(value) for value in owners.values()}
        uid = None
        for candidate in range(low, high + 1):
            if candidate not in used:
                uid = candidate
                break
        if uid is None:
            raise ExecutionUnavailable(f"临时 UID 区间已用尽：{low}-{high}")
        owners[owner_key] = uid
        os.makedirs(os.path.dirname(path), exist_ok=True)
        tmp = path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump(data, fh)
        os.chmod(tmp, 0o600)
        os.replace(tmp, path)
        return uid


# ---------------- 副本与可信回写 ----------------

def _chown(path: str, uid: int, gid: int):
    try:
        os.chown(path, uid, gid)
    except OSError as exc:
        raise ExecutionUnavailable(f"无法设置任务副本属主：{exc}")


def _rel_key(rel: str) -> str:
    return rel.replace(os.sep, "/")


def _digest_with_mode(digest, owner_exec: bool) -> str:
    """摘要域：所有者执行位为真时加 ``x:`` 前缀，纯 mode 变化也能被基线识别。

    非执行文件保持原来的裸 sha256 hex，不改变已有基线的语义。
    """
    text = digest.hexdigest() if hasattr(digest, "hexdigest") else digest
    return ("x:" + text) if owner_exec else text


def _hash_fd(fd) -> str:
    info = os.fstat(fd)
    digest = hashlib.sha256()
    while True:
        chunk = os.read(fd, 65536)
        if not chunk:
            break
        digest.update(chunk)
    return _digest_with_mode(digest, bool(stat.S_IMODE(info.st_mode) & stat.S_IXUSR))


def _hash_file(path: str) -> str:
    fd = os.open(path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
    try:
        return _hash_fd(fd)
    finally:
        os.close(fd)


def _write_all(fd, data: bytes) -> None:
    """os.write 可能短写；必须循环写满，否则回写/复制会悄悄截断文件。"""
    view = memoryview(data)
    while view:
        written = os.write(fd, view)
        if written <= 0:
            raise OSError("write 返回 0，写入失败")
        view = view[written:]


def _copy_file(src: str, dst: str, uid: int, gid: int) -> str:
    """复制一个普通文件到任务副本：只保留所有者执行位（0600 / 0700）。

    - 不传 group/other 位、setuid / setgid / sticky（副本里没有提权位）；
    - 摘要与 ``_hash_fd`` 同域：owner 可执行位为真时加 ``x:`` 前缀；
    - 该函数也被 Git 运行时复用（保留可执行位与同一摘要域）。
    """
    digest = hashlib.sha256()
    fd_in = os.open(src, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
    owner_exec = False
    try:
        owner_exec = bool(
            stat.S_IMODE(os.fstat(fd_in).st_mode) & stat.S_IXUSR
        )
        mode = 0o700 if owner_exec else 0o600
        fd_out = os.open(dst, os.O_WRONLY | os.O_CREAT | os.O_EXCL, mode)
        try:
            written = 0
            while True:
                chunk = os.read(fd_in, 65536)
                if not chunk:
                    break
                written += len(chunk)
                if written > COPY_LIMIT_BYTES:
                    raise ExecutionDenied("单个文件超过隔离副本上限，拒绝执行")
                digest.update(chunk)
                _write_all(fd_out, chunk)
            os.fchmod(fd_out, mode)
            os.fchown(fd_out, uid, gid)
        finally:
            os.close(fd_out)
    finally:
        os.close(fd_in)
    return _digest_with_mode(digest, owner_exec)


def _copy_workspace(src_root: str, work: str, uid: int, gid: int, excludes, *,
                    base_parts=(), deep_excludes=False, protected=()):
    """把目录复制进任务副本，返回 ({相对路径: sha256}, 统计)。

    - ``base_parts``：这份子树在工作区里的相对前缀（联网项目副本保持相对路径）；
    - ``deep_excludes``：任何深度都跳过 .git / 密钥 / 凭据（联网模式）；
    - ``protected``：脚本自身路径，任何排除规则都不能把要跑的文件排除掉。
    """
    baseline = {}
    stats = {"links": 0, "special": 0, "entries": 0}
    total = 0
    limit = _copy_limit()
    base_parts = tuple(base_parts)
    protected = {_rel_key(item) for item in protected}
    stack = [((), src_root)]
    while stack:
        rel_parts, src_dir = stack.pop()
        try:
            iterator = os.scandir(src_dir)
        except OSError as exc:
            # 复制阶段的 IO 错误不能跳过：跳过一个文件会让副本与基线不一致。
            raise ExecutionUnavailable(f"复制工作区失败（{src_dir}）：{exc}")
        with iterator:
            for entry in iterator:
                rel_parts_next = rel_parts + (entry.name, )
                rel_key = _rel_key(os.path.join(*(base_parts + rel_parts_next)))
                if not rel_parts and entry.name in excludes:
                    continue
                if (deep_excludes and _is_sensitive_name(entry.name)
                        and not _protected_rel(rel_key, protected)):
                    continue
                try:
                    info = entry.stat(follow_symlinks=False)
                except OSError as exc:
                    raise ExecutionUnavailable(f"读取工作区条目失败（{entry.path}）：{exc}")
                if stat.S_ISLNK(info.st_mode):
                    stats["links"] += 1
                    continue
                if stat.S_ISDIR(info.st_mode):
                    stats["entries"] += 1
                    if stats["entries"] > MAX_ENTRIES:
                        raise ExecutionDenied(f"工作区条目太多（上限 {MAX_ENTRIES}），拒绝执行")
                    dst = os.path.join(work, *(base_parts + rel_parts_next))
                    os.makedirs(dst, 0o700, exist_ok=True)
                    _chown(dst, uid, gid)
                    stack.append((rel_parts_next, entry.path))
                    continue
                if stat.S_ISREG(info.st_mode):
                    stats["entries"] += 1
                    if stats["entries"] > MAX_ENTRIES:
                        raise ExecutionDenied(f"工作区条目太多（上限 {MAX_ENTRIES}），拒绝执行")
                    total += info.st_size
                    if total > limit:
                        raise ExecutionDenied(
                            f"本人工作区超过隔离副本上限（{limit // (1024 * 1024)} MiB），本次不执行"
                        )
                    dst = os.path.join(work, *(base_parts + rel_parts_next))
                    baseline[rel_key] = _copy_file(entry.path, dst, uid, gid)
                    continue
                stats["special"] += 1
    return baseline, stats


def _copy_network_project(user_root: str, full: str, rel: str, work: str,
                          uid: int, gid: int):
    """联网项目副本：只复制当前脚本所在父目录（根脚本只复制脚本本身）。

    - 子目录脚本：父目录作为项目根复制到 ``work``，保持项目内相对路径；
      排除 .git / 密钥 / 凭据 / 链接（脚本自身路径受保护）；
    - 工作区根脚本：只复制脚本本身，基线为空 —— 回写时只允许新增输出，不能读 /
      覆盖工作区里的其他已有文件（其余文件不在副本里，也不在基线里）。

    回写目标：子目录脚本写回它的父目录（项目根），根脚本写回本人工作区根。
    """
    parts = rel.split("/")
    if len(parts) == 1:
        dst = os.path.join(work, parts[0])
        _copy_file(full, dst, uid, gid)
        return {}, {"links": 0, "special": 0, "entries": 1}
    return _copy_workspace(
        os.path.join(user_root, *parts[:-1]), work, uid, gid, set(),
        deep_excludes=True, protected=(parts[-1],),
    )


def _network_writeback_root(user_root: str, rel: str):
    """联网脚本回写目标：子目录脚本写回父目录（项目根），根脚本写回工作区根。"""
    parts = rel.split("/")
    if len(parts) <= 1:
        return user_root
    return os.path.join(user_root, *parts[:-1])


def _scan_results(work: str, excludes, deep_excludes=False):
    """扫描副本执行结果，返回 (results, stats, complete)。

    - 不跟随链接；链接 / 特殊文件直接让扫描标记为不完整（不据此推断用户删除）。
    - 条目数和累计 st_size 在 **hash 之前** 限额，避免稀疏文件 / 无限目录把主进程拖垮。
    - 任何 stat / hash / scandir 失败都标记不完整；不完整的扫描不能用于推断删除。
    """
    results = {}
    stats = {"links": 0, "special": 0, "entries": 0, "bytes": 0, "truncated": False}
    complete = True
    stack = [((), work)]
    while stack:
        rel_parts, src_dir = stack.pop()
        try:
            iterator = os.scandir(src_dir)
        except OSError:
            complete = False
            continue
        with iterator:
            for entry in iterator:
                rel_parts_next = rel_parts + (entry.name, )
                if not rel_parts and entry.name in excludes:
                    continue
                if deep_excludes and _is_sensitive_name(entry.name):
                    # 联网项目副本里被排除的密钥 / 凭据即使脚本自己造出来也不回写。
                    continue
                try:
                    info = entry.stat(follow_symlinks=False)
                except OSError:
                    complete = False
                    continue
                if stat.S_ISLNK(info.st_mode):
                    stats["links"] += 1
                    complete = False
                    continue
                if stat.S_ISDIR(info.st_mode):
                    stats["entries"] += 1
                    if stats["entries"] > MAX_ENTRIES:
                        stats["truncated"] = True
                        return results, stats, False
                    stack.append((rel_parts_next, entry.path))
                    continue
                if stat.S_ISREG(info.st_mode):
                    stats["entries"] += 1
                    if stats["entries"] > MAX_ENTRIES:
                        stats["truncated"] = True
                        return results, stats, False
                    stats["bytes"] += info.st_size
                    if stats["bytes"] > WRITE_BACK_LIMIT_BYTES:
                        stats["truncated"] = True
                        return results, stats, False
                    try:
                        digest = _hash_file(entry.path)
                    except OSError:
                        stats["special"] += 1
                        complete = False
                        continue
                    results[_rel_key(os.path.join(*rel_parts_next))] = (digest, info.st_size)
                    continue
                stats["special"] += 1
                complete = False
    return results, stats, complete


def _safe_parts(rel: str):
    parts = []
    for part in rel.split("/"):
        if part in ("", ".", "..") or "\x00" in part:
            return None
        parts.append(part)
    return parts


def _check_parents(user_root: str, parts, create=False):
    """逐级检查父目录：不能是符号链接 / 普通文件。

    ``create=False`` 只做预检，不落任何改动；``create=True`` 时把缺失父目录以
    root:root 0755 建出来（真正写入阶段用）。
    """
    current = user_root
    for part in parts[:-1]:
        current = os.path.join(current, part)
        try:
            info = os.lstat(current)
        except FileNotFoundError:
            if not create:
                continue
            try:
                os.mkdir(current, 0o755)
            except OSError:
                return False
            continue
        except OSError:
            return False
        if stat.S_ISLNK(info.st_mode) or not stat.S_ISDIR(info.st_mode):
            return False
    return True


def _precheck_write(user_root: str, rel: str, base_digest):
    """回写前预检：只读检查，不创建任何东西。返回 (ok, 原因)。"""
    parts = _safe_parts(rel)
    if parts is None:
        return False, "路径不安全"
    if not _check_parents(user_root, parts):
        return False, "父路径含链接或非目录"
    target = os.path.join(user_root, *parts)
    try:
        info = os.lstat(target)
    except FileNotFoundError:
        info = None
    except OSError:
        return False, "无法读取宿主目标"
    if info is not None:
        if stat.S_ISLNK(info.st_mode) or not stat.S_ISREG(info.st_mode):
            return False, "宿主目标是链接或特殊文件"
        if base_digest is None:
            return False, "运行期间用户新建了同名文件"
        try:
            if _hash_file(target) != base_digest:
                return False, "宿主文件已被并发修改"
        except OSError:
            return False, "无法校验宿主文件"
    elif base_digest is not None:
        return False, "宿主文件已被并发删除"
    return True, ""


def _precheck_delete(user_root: str, rel: str, base_digest: str):
    """删除前预检：只读检查，不删除任何东西。返回 (ok, 原因)。"""
    parts = _safe_parts(rel)
    if parts is None:
        return False, "路径不安全"
    if not _check_parents(user_root, parts):
        return False, "父路径含链接或非目录"
    target = os.path.join(user_root, *parts)
    try:
        info = os.lstat(target)
    except OSError:
        return False, "宿主文件不存在或不可读"
    if stat.S_ISLNK(info.st_mode) or not stat.S_ISREG(info.st_mode):
        return False, "宿主目标是链接或特殊文件"
    try:
        if _hash_file(target) != base_digest:
            return False, "宿主文件已被并发修改"
    except OSError:
        return False, "无法校验宿主文件"
    return True, ""


def _apply_write(user_root: str, src: str, rel: str, base_digest) -> str:
    """安全回写一个文件；返回 "written" 或 "conflict"。

    权限口径（task-53）：
    - 只从源 fd 的 fstat 同步“所有者执行位”，绝不复制 setuid / setgid / sticky；
    - 已存在的宿主文件保留原有私有读写位（既不放宽也不收窄），不新增 group/other x；
    - 新建文件按源是否可执行给 0600 / 0700，不再默认放大成 0644。
    """
    parts = _safe_parts(rel)
    if parts is None or not _check_parents(user_root, parts, create=True):
        return "conflict"
    target = os.path.join(user_root, *parts)
    base_mode = None
    try:
        info = os.lstat(target)
    except FileNotFoundError:
        info = None
    except OSError:
        return "conflict"
    if info is not None:
        if stat.S_ISLNK(info.st_mode) or not stat.S_ISREG(info.st_mode):
            return "conflict"
        if base_digest is None:
            return "conflict"      # 运行期间用户新建了同名文件
        try:
            if _hash_file(target) != base_digest:
                return "conflict"  # 运行期间用户改过，不能覆盖
        except OSError:
            return "conflict"
        base_mode = stat.S_IMODE(info.st_mode) & 0o777
    elif base_digest is not None:
        # 基线里有、宿主上却没了：用户在这期间并发删除了它。
        # 不能把隔离里的旧副本“复活”回去，按冲突处理（保守地保留用户意图）。
        return "conflict"
    tmp = os.path.join(os.path.dirname(target), f".taffy-wb-{uuid.uuid4().hex}")
    fd_in = fd_out = None
    try:
        fd_in = os.open(src, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
        owner_exec = bool(
            stat.S_IMODE(os.fstat(fd_in).st_mode) & stat.S_IXUSR
        )
        if base_mode is None:
            mode = 0o700 if owner_exec else 0o600
        else:
            mode = base_mode & ~0o7000          # 禁 setuid / setgid / sticky
            if owner_exec:
                mode |= 0o100
            else:
                mode &= ~0o100
        fd_out = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        while True:
            chunk = os.read(fd_in, 65536)
            if not chunk:
                break
            _write_all(fd_out, chunk)
        os.fchmod(fd_out, mode)
        os.close(fd_out)
        fd_out = None
        os.replace(tmp, target)
    except OSError:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        return "conflict"
    finally:
        if fd_in is not None:
            os.close(fd_in)
        if fd_out is not None:
            os.close(fd_out)
    return "written"


def _apply_delete(user_root: str, rel: str, base_digest: str) -> str:
    parts = _safe_parts(rel)
    if parts is None or not _check_parents(user_root, parts):
        return "conflict"
    target = os.path.join(user_root, *parts)
    try:
        info = os.lstat(target)
    except OSError:
        return "conflict"
    if stat.S_ISLNK(info.st_mode) or not stat.S_ISREG(info.st_mode):
        return "conflict"
    try:
        if _hash_file(target) != base_digest:
            return "conflict"
        os.unlink(target)
    except OSError:
        return "conflict"
    return "deleted"


def _write_back(user_root: str, work: str, baseline, excludes, deep_excludes=False):
    """可信侧安全回写，返回给模型看的提示行列表。

    规则（审查要求）：
    - 结果扫描不完整 → 不写任何文件、也不推断删除；
    - 先预检全部候选与删除（并发修改 / 并发删除 / 链接 / 超总量）→ 任一冲突整批拒绝；
    - 预检通过后先全部写入成功，再执行删除；写入失败保留原文件、不执行删除。
    """
    results, scan, complete = _scan_results(work, excludes, deep_excludes=deep_excludes)
    if not complete:
        return ["结果目录扫描不完整，未回写任何文件（未推断删除）"]
    candidates = []
    deletions = []
    total = 0
    for rel in sorted(results):
        digest, size = results[rel]
        if rel in baseline and baseline[rel] == digest:
            continue
        total += size
        if total > WRITE_BACK_LIMIT_BYTES:
            return ["回写总量超过上限，已拒绝整批回写（未回写任何文件）"]
        candidates.append((rel, digest))
    for rel in sorted(set(baseline) - set(results)):
        deletions.append(rel)
    for rel, _digest in candidates:
        ok, why = _precheck_write(user_root, rel, baseline.get(rel))
        if not ok:
            return [f"检测到回写冲突（{why}），已拒绝整批回写（未回写任何文件）"]
    for rel in deletions:
        ok, why = _precheck_delete(user_root, rel, baseline[rel])
        if not ok:
            return [
                f"检测到删除冲突（{why}），已拒绝整批回写（未回写任何文件，未删除任何文件）"
            ]
    notes = []
    written = 0
    write_failed = False
    for rel, _digest in candidates:
        src = os.path.join(work, *rel.split("/"))
        if _apply_write(user_root, src, rel, baseline.get(rel)) == "written":
            written += 1
        else:
            write_failed = True
            break
    deleted = 0
    delete_failed = 0
    if not write_failed:
        for rel in deletions:
            if _apply_delete(user_root, rel, baseline[rel]) == "deleted":
                deleted += 1
            else:
                delete_failed += 1
    if written:
        notes.append(f"回写 {written} 个文件")
    if deleted:
        notes.append(f"删除 {deleted} 个文件")
    skipped = scan["links"] + scan["special"]
    if skipped:
        notes.append(f"跳过 {skipped} 个链接 / 特殊文件")
    if write_failed:
        notes.append("回写未全部成功，已保留原文件（未执行删除）")
    if delete_failed:
        notes.append(
            f"回写未全部成功：{delete_failed} 个文件删除失败，已保留其余原文件"
        )
    return notes


# ---------------- systemd 单元 ----------------

def _client_env():
    return {
        "PATH": "/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin",
        "LANG": "C.UTF-8",
        "LC_ALL": "C.UTF-8",
    }


def _env_argv(skill: bool) -> list:
    """setpriv 之后用 ``env -i`` 重建白名单环境，避免 systemd / 宿主注入变量。

    systemd 会给服务塞一些环境变量；用户可写文件也不能影响启动环境。这里显式
    清空后只放白名单项，解释器 / 编译器看到的环境完全由服务端决定。
    """
    entries = [
        "PATH=/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin",
        "HOME=" + HOME,
        "TMPDIR=/tmp",
        "LANG=C.UTF-8",
        "LC_ALL=C.UTF-8",
        "USER=taffy-exec",
        "LOGNAME=taffy-exec",
    ]
    if skill:
        entries.append("DSH_SKILL_SCRIPT=1")
    return [_ENV, "-i", *entries]


def _setpriv(uid: int) -> list:
    return [
        _SETPRIV,
        f"--reuid={uid}",
        f"--regid={uid}",
        "--clear-groups",
        "--bounding-set=-all",
        "--inh-caps=-all",
        "--ambient-caps=-all",
        "--no-new-privs",
    ]


def _which_tool(raw: str, label: str) -> str:
    if not raw:
        raise ExecutionUnavailable(f"隔离环境缺少运行入口：{label}")
    path = raw if os.path.isabs(raw) else shutil.which(raw)
    if not path or not os.path.isfile(path):
        raise ExecutionUnavailable(f"隔离环境缺少运行入口：{label}（{raw}）")
    return os.path.realpath(path)


def _python() -> str:
    """返回解释器路径，必须保留 venv 形态（sys.executable 的路径）。

    realpath 会把 ``.venv/bin/python`` 解析成系统 Python，线上 .venv 里装的依赖
    （docx / pptx 等）会全部消失，所以这里只用 abspath，不做符号链接展开。
    """
    raw = os.environ.get("TAFFY_EXEC_PYTHON", "").strip() or sys.executable
    path = raw if os.path.isabs(raw) else shutil.which(raw)
    if not path or not os.path.isfile(path):
        raise ExecutionUnavailable(f"隔离环境缺少运行入口：python3（{raw}）")
    return os.path.abspath(path)

def _node() -> str:
    return _which_tool(os.environ.get("TAFFY_EXEC_NODE", "").strip() or "node", "node")


def _compiler(ext: str) -> str:
    if ext == ".c":
        if os.path.isabs(CXX):
            candidate = os.path.join(os.path.dirname(CXX), "gcc")
            if os.path.isfile(candidate):
                return os.path.realpath(candidate)
        return _which_tool("gcc", "gcc")
    return _which_tool(CXX, "g++")


def _guard_path() -> str:
    return os.path.realpath(
        os.path.join(os.path.dirname(os.path.abspath(__file__)), "tools", "_pyguard.py")
    )


_NODE_PERM = None
_NODE_LOCK = threading.Lock()


def _node_permission_supported() -> bool:
    global _NODE_PERM
    with _NODE_LOCK:
        if _NODE_PERM is None:
            try:
                out = subprocess.run(
                    [_node(), "--version"], capture_output=True, text=True, timeout=10,
                    env=_client_env(), stdin=subprocess.DEVNULL,
                ).stdout.strip().lstrip("v")
                _NODE_PERM = int(out.split(".")[0]) >= 20
            except Exception:  # noqa: BLE001
                _NODE_PERM = False
        return _NODE_PERM


def _runtime_binds() -> list:
    """解释器 / 编译器所在目录要只读挂进沙箱（/usr 之外的 venv 等）。"""
    candidates = []
    for prefix in (os.path.abspath(sys.prefix), os.path.realpath(sys.prefix)):
        if prefix and prefix not in candidates:
            candidates.append(prefix)
    for name in ("node", "gcc", "g++", "javac", "java"):
        found = shutil.which(name)
        if found:
            candidates.append(os.path.realpath(found))
    candidates.append(_guard_path())
    executable = os.path.abspath(sys.executable)
    unique = []
    for path in candidates:
        if not os.path.exists(path):
            continue
        if path == "/usr" or path.startswith("/usr/"):
            continue
        if any(_inside(path, kept) for kept in unique if os.path.isdir(kept)):
            continue
        unique.append(path)
    if not any(_inside(executable, kept) for kept in unique if os.path.isdir(kept)):
        unique.append(executable)
    unique.sort()
    return unique


def _java_etc_binds() -> list:
    """Ubuntu/Debian 的 OpenJDK 会读 /etc/java-*-openjdk 下的只读配置。

    只按需精确挂这些目录，不挂整个 /etc（/etc 里可能有凭据和宿主配置）。
    """
    found = []
    for pattern in ("/etc/java-*-openjdk", "/etc/java-*-openjdk-*"):
        found.extend(glob.glob(pattern))
    return sorted({os.path.realpath(path) for path in found if os.path.isdir(path)})


def _bind_specs(skill_host: Optional[str]) -> list:
    """返回 [(宿主源, 沙箱目标)]；/usr 由属性固定只读挂入。"""
    specs = [("/usr", "/usr")]
    if skill_host:
        specs.append((skill_host, SKILLS_MOUNT))
    for path in _runtime_binds():
        specs.append((path, path))
    for path in _java_etc_binds():
        specs.append((path, path))
    for src, _dest in specs:
        if any(ch in src for ch in (" ", ":", "\t", "\n")):
            raise ExecutionUnavailable(f"隔离挂载路径含空白或冒号，无法安全拼接：{src}")
    return specs


def _prepare_binds(root: str, specs) -> list:
    """在 RootDirectory 里创建挂载点脚手架，返回 BindReadOnlyPaths 条目。"""
    entries = []
    for src, dest in specs:
        dest_host = os.path.join(root, dest.lstrip("/"))
        parent = os.path.dirname(dest_host)
        if parent:
            os.makedirs(parent, exist_ok=True)
        if os.path.isdir(src):
            os.makedirs(dest_host, exist_ok=True)
        elif not os.path.exists(dest_host):
            with open(dest_host, "w", encoding="utf-8"):
                pass
        entries.append(src if dest == src else f"{src}:{dest}")
    return entries


def _build_rootdir(staging: str, uid: int, gid: int, skill_host: Optional[str]):
    """建 RootDirectory 脚手架：空根 + usr/tmp/dev/proc/run/etc + 只读挂载点。"""
    root = os.path.join(staging, "root")
    os.makedirs(root, exist_ok=True)
    os.chmod(root, 0o755)
    for name in ("usr", "etc", "tmp", "dev", "proc", "run", "work", "scratch", "opt"):
        os.makedirs(os.path.join(root, name), exist_ok=True)
    for link, target in (("bin", "usr/bin"), ("sbin", "usr/sbin"),
                         ("lib", "usr/lib"), ("lib64", "usr/lib64")):
        if os.path.isdir("/" + target):
            os.symlink(target, os.path.join(root, link))
    etc = os.path.join(root, "etc")
    with open(os.path.join(etc, "passwd"), "w", encoding="utf-8") as fh:
        fh.write("root:x:0:0:root:/root:/usr/sbin/nologin\n")
        fh.write(f"taffy-exec:x:{uid}:{gid}:sandbox:{HOME}:/usr/sbin/nologin\n")
    with open(os.path.join(etc, "group"), "w", encoding="utf-8") as fh:
        fh.write("root:x:0:\n")
        fh.write(f"taffy-exec:x:{gid}:\n")
    with open(os.path.join(etc, "nsswitch.conf"), "w", encoding="utf-8") as fh:
        fh.write("passwd: files\ngroup: files\nhosts: files\n")
    with open(os.path.join(etc, "hosts"), "w", encoding="utf-8") as fh:
        fh.write("127.0.0.1 localhost\n::1 localhost\n")
    return root, _prepare_binds(root, _bind_specs(skill_host))


def _unit_properties(staging: str, root: str, ro_entries, remaining: float) -> list:
    work = os.path.join(staging, "work")
    scratch = os.path.join(staging, "scratch")
    tmp = os.path.join(staging, "tmp")
    for raw in (work, scratch, tmp, root):
        if any(ch in raw for ch in (" ", ":", "\t", "\n")):
            raise ExecutionUnavailable(f"任务副本路径含空白或冒号，无法安全拼接：{raw}")
    return [
        "RootDirectory=" + root,
        "ProtectSystem=strict",
        "ProtectHome=yes",
        "BindReadOnlyPaths=" + " ".join(ro_entries),
        "BindPaths=" + work + ":" + WORK + " " + scratch + ":" + SCRATCH_MOUNT
        + " " + tmp + ":/tmp",
        "ReadWritePaths=" + WORK + " " + SCRATCH_MOUNT + " /tmp",
        "WorkingDirectory=" + WORK,
        "ProtectProc=invisible",
        "ProcSubset=pid",
        "PrivateNetwork=yes",
        "PrivateDevices=yes",
        "NoNewPrivileges=yes",
        "RestrictNamespaces=yes",
        "CapabilityBoundingSet=CAP_SETUID CAP_SETGID CAP_SETPCAP",
        "ProtectKernelTunables=yes",
        "ProtectKernelModules=yes",
        "ProtectKernelLogs=yes",
        "RestrictRealtime=yes",
        "RestrictAddressFamilies=AF_UNIX AF_INET AF_INET6",
        "RestrictSUIDSGID=yes",
        "LockPersonality=yes",
        "SystemCallArchitectures=native",
        "MemoryMax=" + MEMORY_MAX,
        "MemorySwapMax=0",
        "TasksMax=" + TASKS_MAX,
        "LimitFSIZE=128M",
        "CPUQuota=" + CPU_QUOTA,
        "RuntimeMaxSec=" + str(max(1, int(remaining) + 5)),
        "KillMode=control-group",
        "SendSIGKILL=yes",
        "UMask=0077",
    ]


def _kill_unit(unit: str):
    for argv in (
        [_SYSTEMCTL, "kill", "--kill-whom=all", "--signal=SIGKILL", unit],
        [_SYSTEMCTL, "stop", unit],
    ):
        try:
            subprocess.run(
                argv, env=_client_env(), stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=10,
            )
        except (OSError, subprocess.SubprocessError):
            pass


def _cleanup_unit(unit: str):
    _kill_unit(unit)
    try:
        subprocess.run(
            [_SYSTEMCTL, "reset-failed", unit], env=_client_env(),
            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL, timeout=10,
        )
    except (OSError, subprocess.SubprocessError):
        pass


def _decode(raw: bytes) -> str:
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError:
        text = raw.decode(locale.getpreferredencoding(False), "replace")
    return text.replace("\r\n", "\n")


def _run_unit(unit: str, uid: int, env_argv: list, argv: list, stdin_text: str,
              remaining: float, on_start, is_cancelled, properties: list,
              output_cap: int):
    """跑一个 systemd 临时单元，返回 (退出码, 输出字节, 超时, 输出超限, 取消)。"""
    cmd = [_SYSTEMD_RUN, "--quiet", "--wait", "--pipe", "--collect",
           "--expand-environment=no", "--unit=" + unit]
    cmd.extend("--property=" + prop for prop in properties)
    cmd.extend(_setpriv(uid))
    cmd.extend(env_argv)
    cmd.extend(argv)
    try:
        proc = subprocess.Popen(
            cmd, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT, env=_client_env(), cwd="/",
        )
    except OSError as exc:
        raise ExecutionUnavailable(f"无法启动隔离单元（systemd-run）：{exc}")
    kill_fn = lambda _proc=None: _kill_unit(unit)  # noqa: E731
    if on_start is not None:
        try:
            on_start(proc, kill_fn)
        except Exception:  # noqa: BLE001
            pass
    if is_cancelled is not None and is_cancelled():
        _kill_unit(unit)
    box = {"data": bytearray(), "limited": False}

    def feed():
        try:
            if stdin_text:
                proc.stdin.write(stdin_text.encode("utf-8"))
            proc.stdin.close()
        except (BrokenPipeError, OSError, ValueError):
            pass

    def read():
        while True:
            try:
                chunk = proc.stdout.read(65536)
            except (OSError, ValueError):
                break
            if not chunk:
                break
            if len(box["data"]) + len(chunk) > output_cap:
                room = max(0, output_cap - len(box["data"]))
                box["data"].extend(chunk[:room])
                box["limited"] = True
                _kill_unit(unit)
                break
            box["data"].extend(chunk)

    threading.Thread(target=feed, daemon=True).start()
    reader = threading.Thread(target=read, daemon=True)
    reader.start()
    timed_out = False
    try:
        code = proc.wait(timeout=max(0.5, remaining) + 1.0)
    except subprocess.TimeoutExpired:
        timed_out = True
        _kill_unit(unit)
        try:
            code = proc.wait(timeout=5)
        except (subprocess.TimeoutExpired, OSError):
            try:
                proc.kill()
            except OSError:
                pass
            code = None
    reader.join(2.0)
    cancelled = bool(is_cancelled is not None and is_cancelled())
    _cleanup_unit(unit)
    return code, bytes(box["data"]), timed_out, box["limited"], cancelled


# ---------------- 执行步骤构造 ----------------

def _copy_into_scratch(work: str, rel: str, scratch: str, name: str, uid: int, gid: int) -> str:
    src = os.path.join(work, *rel.split("/"))
    info = os.lstat(src)
    if not stat.S_ISREG(info.st_mode):
        raise ExecutionDenied("编译源文件不是普通文件，拒绝执行")
    dst = os.path.join(scratch, name)
    _copy_file(src, dst, uid, gid)
    return SCRATCH_MOUNT + "/" + name


def _skills_inner(rel: str) -> str:
    return rel[len("skills/"):] if rel.startswith("skills/") else rel


def _java_class_name(scratch: str, name: str):
    """从任务副本里的源码读主类名（不二次读宿主文件，避免运行时被换掉）。"""
    path = os.path.join(scratch, name)
    try:
        fd = os.open(path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
        with os.fdopen(fd, "r", encoding="utf-8", errors="replace") as fh:
            text = fh.read()
    except OSError:
        return None
    match = re.search(r"class\s+(\w+)", text)
    return match.group(1) if match else None


def _build_steps(spec, language: str, rel: str, args: tuple, work: str,
                 scratch: str, uid: int, source_host: str):
    """构造固定 argv 的步骤；返回 [{"argv": [...], "compile": bool, "stdin": str}]。"""
    py = _python()
    if language == "python":
        if spec.skill_script:
            argv = [py, "-I", "-X", "utf8", WORK + "/skills/" + _skills_inner(rel), *args]
        else:
            argv = [py, "-I", "-X", "utf8", _guard_path(), WORK, WORK + "/" + rel, *args]
        return [{"argv": argv, "compile": False, "stdin": "keep"}]
    if language == "node":
        node = _node()
        perm = []
        if _node_permission_supported():
            perm = ["--permission", "--allow-fs-read=/usr",
                    "--allow-fs-read=" + WORK, "--allow-fs-write=" + WORK]
            if spec.skill_script:
                perm.append("--allow-child-process")
                perm.append("--allow-fs-read=" + SKILLS_MOUNT)
        script = (WORK + "/skills/" + _skills_inner(rel)) if spec.skill_script \
            else (WORK + "/" + rel)
        return [{"argv": [node, *perm, script, *args], "compile": False, "stdin": "keep"}]
    if language in ("c", "cpp"):
        ext = os.path.splitext(source_host)[1].lower()
        src = _copy_into_scratch(work, rel, scratch, "main" + ext, uid, uid)
        exe = SCRATCH_MOUNT + "/main"
        cmd = [_compiler(ext), src, "-static", "-o", exe]
        if ext != ".c":
            cmd.insert(2, "-std=c++11")
        return [
            {"argv": cmd, "compile": True, "stdin": ""},
            {"argv": [exe, *args], "compile": False, "stdin": "keep"},
        ]
    if language == "java":
        base_name = os.path.basename(rel)
        src = _copy_into_scratch(work, rel, scratch, base_name, uid, uid)
        cls = _java_class_name(scratch, base_name) or os.path.splitext(base_name)[0]
        javac = _which_tool("javac", "javac")
        java = _which_tool("java", "java")
        return [
            {"argv": [javac, "-encoding", "UTF-8", "-implicit:none",
                      "-sourcepath", SCRATCH_MOUNT, "-d", SCRATCH_MOUNT, src], "compile": True,
             "stdin": ""},
            {"argv": [java, "-Dfile.encoding=UTF-8", "-Dstdout.encoding=UTF-8",
                      "-Dstderr.encoding=UTF-8", "-cp", SCRATCH_MOUNT, cls, *args],
             "compile": False, "stdin": "keep"},
        ]
    raise ExecutionDenied(f"不支持的语言：{language}")


# ---------------- 主入口 ----------------

def run_task(spec: TaskSpec) -> TaskResult:
    """服务端唯一执行入口：校验身份 / 实时策略 → 建临时副本 → 隔离执行 → 可信回写。"""
    owner_key = _validate_owner(spec.owner)
    session_id = sandbox.current_session()
    if not isolation_enabled():
        raise ExecutionUnavailable("隔离执行未开启（TAFFY_EXEC_MODE 未显式配置），拒绝回退宿主")
    # 1) 身份与执行策略必须在任何 safe_path 之前实时查库；失败直接拒绝。
    policy = _authorized_policy(owner_key)
    language = _validate_language(spec.language)
    full, rel, is_skill = _resolve_source(spec, owner_key, language)
    if is_skill != bool(spec.skill_script):
        raise ExecutionDenied("技能脚本标记与路径不符，拒绝执行")
    network_request = effective_network(full, language, is_skill, spec.network)
    _require_network_allowed(policy, network_request)
    args = _validate_args(spec.args)
    stdin_text = _validate_stdin(spec.stdin)
    timeout = _clamp_timeout(spec.timeout)
    ready, reason = probe()
    if not ready:
        raise ExecutionUnavailable(reason)
    uid = _assign_uid(owner_key)
    lock = _acquire_slot(owner_key)
    try:
        # 2) 拿到并发锁后、真正开始前再查一次库：排队期间可能被封 / 降级 / 撤权。
        policy = _authorized_policy(owner_key)
        _require_network_allowed(policy, network_request)
        # 身份在入口处固定：执行线程中途变化也不能把副本 / 回写切到别的会话。
        user_root = os.path.realpath(
            sandbox.user_workspace(owner_key, session_id=session_id)
        )
        skill_host = _skills_root() if is_skill else None
        excludes = set()
        if is_skill:
            excludes.add(MANAGED_SKILLS_LINK)
        run_rel = rel
        writeback_root = user_root
        if network_request and not is_skill:
            if rel.count("/") == 0:
                # 根脚本联网副本里只有脚本本身：回写只看新增输出，脚本自身不写回。
                excludes.add(rel)
            else:
                # 父目录就是项目根：副本里脚本在 /work/<文件名>，写回落到父目录。
                run_rel = rel.rsplit("/", 1)[1]
                writeback_root = _network_writeback_root(user_root, rel)
        with task_staging(owner_key, uid) as staging:
            work = staging.work
            scratch = staging.scratch
            task_uid = staging.uid
            try:
                if network_request:
                    baseline, copy_stats = _copy_network_project(
                        user_root, full, rel, work, task_uid, task_uid)
                else:
                    baseline, copy_stats = _copy_workspace(
                        user_root, work, task_uid, task_uid, excludes)
            except OSError as exc:
                raise ExecutionUnavailable(f"无法建立任务副本：{exc}")
            if is_skill:
                link = os.path.join(work, MANAGED_SKILLS_LINK)
                if os.path.lexists(link):
                    if os.path.isdir(link) and not os.path.islink(link):
                        shutil.rmtree(link, ignore_errors=True)
                    else:
                        os.unlink(link)
                os.symlink(SKILLS_MOUNT, link)
            root, ro_entries = _build_rootdir(
                staging.path, task_uid, task_uid, skill_host)
            steps = _build_steps(
                spec, language, run_rel, args, work, scratch, task_uid, full)
            task_token = uuid.uuid4().hex[:12]
            deadline = time.monotonic() + timeout
            result = TaskResult(exit_code=None)
            used_output = 0
            last_output = b""
            base_env = _env_argv(bool(spec.skill_script))
            with contextlib.ExitStack() as stack:
                for index, step in enumerate(steps):
                    if spec.is_cancelled is not None and spec.is_cancelled():
                        result.cancelled = True
                        break
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        result.timed_out = True
                        break
                    unit = f"taffy-exec-{task_token}-{index}.service"
                    step_argv = step["argv"]
                    step_ro = ro_entries
                    if network_request and not step["compile"]:
                        # 联网只落在真正的脚本运行步；编译步保持离线，技能默认离线。
                        step_argv, step_ro = stack.enter_context(
                            execution_access.network_step(
                                staging, int(owner_key), step_argv, ro_entries,
                                purpose="run_code",
                            )
                        )
                    properties = _unit_properties(staging.path, root, step_ro, remaining)
                    cap = max(0, OUTPUT_LIMIT_BYTES - used_output)
                    stdin_for_step = stdin_text if step["stdin"] == "keep" else ""
                    code, raw, timed, limited, cancelled = _run_unit(
                        unit, task_uid, base_env, step_argv, stdin_for_step, remaining,
                        spec.on_start, spec.is_cancelled, properties, cap,
                    )
                    used_output += len(raw)
                    last_output = raw
                    if cancelled:
                        result.cancelled = True
                    if timed:
                        result.timed_out = True
                    if limited:
                        result.output_limited = True
                    if step["compile"]:
                        if code != 0 or timed or limited or cancelled:
                            result.compile_failed = True
                            result.exit_code = code
                            break
                        continue
                    result.exit_code = code
                    if timed or limited or cancelled:
                        break
            result.output = _decode(last_output) if last_output else ""
            if result.output_limited:
                result.output = result.output.rstrip("\n") + "\n"
            if result.exit_code is None and not (result.timed_out or result.cancelled):
                result.exit_code = 0
            if copy_stats["links"] or copy_stats["special"]:
                result.warnings.append(
                    f"副本跳过 {copy_stats['links'] + copy_stats['special']} 个链接 / 特殊文件"
                )
            succeeded = (
                result.exit_code == 0
                and not result.timed_out
                and not result.cancelled
                and not result.output_limited
                and not result.compile_failed
            )
            if succeeded:
                # 3) 写回前再查一次库：任务期间被禁用 / 降级 / 撤掉联网授权，
                #    整份副本丢弃，绝不把越权结果写进用户工作区。
                try:
                    fresh = _authorized_policy(owner_key)
                    _require_network_allowed(fresh, network_request)
                except ExecutionDenied:
                    writeback_notes = ["执行权限已变更（账号状态 / 网络授权），未回写任务副本"]
                else:
                    try:
                        writeback_notes = _write_back(
                            writeback_root, work, baseline, excludes,
                            deep_excludes=bool(network_request),
                        )
                    except OSError as exc:
                        writeback_notes = [f"回写失败：{exc}"]
            else:
                writeback_notes = ["任务未成功完成，未回写任务副本（避免半成品或误删）"]
            result.warnings.extend(writeback_notes)
            return result
    finally:
        _release_slot(lock)
