"""唯一 Git 工具的隔离执行层：临时 systemd 单元里跑真实本地 Git + 公开 HTTPS 克隆。

边界（见 ``.superpowers/sdd/2026-12-20-execution/task-3-runtime-brief.md`` 与
``docs/superpowers/specs/2026-12-20-execution.md``）：

- 身份只来自服务端登录态的正整数 owner；``execution_policy.resolve_policy`` 实时
  查库，检查 ``git_local``（clone 另要网络授权）：解析用户路径之前查一次，拿到
  并发槽位后立刻再查一次。
- 隔离不可用（``execution.probe()`` 不就绪）直接拒绝，**绝不回退宿主 Git**；本模块
  不自己起进程，只通过 ``execution`` 的固定 systemd 单元入口执行。
- 只操作本人工作区里的**单个子项目**：不接受根目录、保留目录、链接 / 硬链接 /
  特殊文件 / 歧义名 / 任何大小写的 ``.git``。
- 仓库元数据只从 ``git_store`` 的私有托管副本恢复（不读用户项目里的 .git），
  成功后用 ``git_store.save_repo`` 原子保存；工作区里永远不出现 ``.git``。
- ``init`` 可导入已有普通文件但不覆盖已登记仓库；``clone`` 只收公开 HTTPS 仓库、
  不覆盖已有数据 / 已登记仓库；``switch`` 不覆盖脏工作区；status / diff / log 只读。
- 固定 argv、``env -i`` + ``git_protocol.git_env()`` 的干净环境、低权限任务 UID；
  clone 唯一允许联网（``execution_access.network_step(..., purpose='git')``）。
"""
import contextlib
import dataclasses
import os
import stat
import time
import uuid

from . import (
    execution,
    execution_access,
    execution_policy,
    git_actions,
    git_store,
    git_transport,
    sandbox,
)
from .git_protocol import (
    APPROVAL_ACTIONS,
    GIT_BINARY,
    GitProtocolError,
    GitRequest,
    build_argv,
    git_env,
    parse_request,
)

# 一次 Git 工具调用的上限：与 run_code 共用 60 秒 / 256 KiB 输出上限。
MAX_TIMEOUT = execution.MAX_TIMEOUT
DEFAULT_TIMEOUT = execution.MAX_TIMEOUT
# 第二阶段审批动作的最小上线开关（只在 systemd 服务里生效，默认关闭）。
APPROVAL_ENV = "TAFFY_GIT_APPROVAL_ACTIONS"
LS_FILES_ARGV = (
    GIT_BINARY,
    "--no-pager",
    "--literal-pathspecs",
    "ls-files",
    "-z",
)
# init 导入已有普通文件：由服务端固定 argv，绝不来自模型。
IMPORT_ARGV = (GIT_BINARY, "--no-pager", "--literal-pathspecs", "add", "--all")
REPO_DIR = ".git"
EXCLUDES = frozenset({REPO_DIR})
_MAX_COMPONENT = 255
_MAX_PATH = git_store.MAX_PATH_LEN
_UNSET = object()


class GitRuntimeError(RuntimeError):
    """Git 执行层错误基类。"""


class GitDenied(GitRuntimeError):
    """身份 / 授权 / 输入 / 项目内容不合法：拒绝执行，不回退宿主。"""


class GitUnavailable(GitRuntimeError):
    """隔离环境、托管存储或落盘不可用：fail closed，不回退宿主。"""


@dataclasses.dataclass(frozen=True)
class GitOutcome:
    """一次 Git 调用的结果；``text`` 直接作为工具结果交给模型。"""

    ok: bool
    text: str
    warnings: tuple = ()


# ---------------------------------------------------------------- 基础校验

def _require_owner(owner) -> int:
    """owner 只接受服务端登录态里的正整数账号 id；其它类型一律拒绝。"""
    if isinstance(owner, bool) or not isinstance(owner, int):
        raise GitDenied("缺少可信用户身份（owner 必须是服务端正整数账号 id），拒绝执行 Git")
    if owner <= 0 or owner > 2**31 - 1:
        raise GitDenied("用户身份超出合法范围，拒绝执行 Git")
    return owner


def _resolve_policy(owner: int, action: str):
    """实时查库并检查 Git 授权；任何异常都拒绝而不是放行。"""
    try:
        policy = execution_policy.resolve_policy(owner)
    except execution_policy.PolicyDenied as exc:
        raise GitDenied("Git 权限校验失败：%s" % exc) from exc
    except Exception as exc:  # noqa: BLE001 - 查库失败必须 fail closed
        raise GitDenied("Git 权限校验失败（账号库不可用）：%s" % exc) from exc
    if not policy.git_local:
        raise GitDenied("未授权本地 Git（git_local=false），拒绝执行")
    if action == "clone" and policy.network == "off":
        raise GitDenied("联网未授权，拒绝克隆公开仓库")
    return policy


def approval_actions_enabled() -> bool:
    """审批动作上线开关：非 systemd 服务环境保持现状；生产默认关闭。

    只有 ``execution.running_under_systemd()`` 为真且 ``TAFFY_GIT_APPROVAL_ACTIONS=1``
    时才放行 remote / pull / push / restore。开关只决定是否进入审批编排，**不跳过**
    身份、会话、策略、参数、绑定、审批状态等任何校验。
    """
    if not execution.running_under_systemd():
        return True
    return os.environ.get(APPROVAL_ENV, "").strip() == "1"


def _under(path: str, root: str) -> bool:
    target = os.path.normcase(os.path.realpath(path))
    base = os.path.normcase(os.path.realpath(root))
    return target == base or target.startswith(base.rstrip(os.sep) + os.sep)


def _resolve_project(owner: int, path: str, session_id=_UNSET) -> str:
    """项目必须是本人工作区里的一个子目录：不是根、没有链接路径段、不越界。"""
    if session_id is _UNSET:
        session_id = sandbox.current_session()
    try:
        root = os.path.realpath(
            sandbox.user_workspace(owner, session_id=session_id)
        )
    except (ValueError, OSError) as exc:
        raise GitDenied("用户工作区不可用：%s" % exc) from exc
    try:
        resolved = sandbox.safe_path(path, owner=owner)
    except ValueError as exc:
        raise GitDenied("项目路径不合法：%s" % exc) from exc
    resolved = os.path.realpath(resolved)
    if resolved == root or not _under(resolved, root):
        raise GitDenied("Git 项目必须是本人工作区里的一个子项目，拒绝根目录 / 越界路径")
    # 逐段检查真实目录项：safe_path 会 realpath，链接落在工作区内部也会被藏起来。
    current = root
    for part in path.split("/"):
        current = os.path.join(current, part)
        if not os.path.lexists(current):
            break
        if os.path.islink(current):
            raise GitDenied("项目路径含符号链接，拒绝执行 Git")
    return resolved


def _scan_project(src: str) -> int:
    """项目内容只允许普通目录 / 普通单链接文件；任何 .git 一律拒绝。返回条目数。"""
    if not os.path.lexists(src):
        return 0
    info = os.lstat(src)
    if stat.S_ISLNK(info.st_mode) or not stat.S_ISDIR(info.st_mode):
        raise GitDenied("Git 项目必须是普通目录（不是链接 / 特殊文件）")
    entries = 0
    stack = [src]
    while stack:
        current = stack.pop()
        try:
            iterator = os.scandir(current)
        except OSError as exc:
            raise GitUnavailable("读取 Git 项目失败：%s" % exc) from exc
        with iterator:
            for entry in iterator:
                if entry.name.casefold() == REPO_DIR:
                    raise GitDenied("Git 项目里含 .git 元数据目录（大小写不敏感），拒绝执行")
                try:
                    stat_info = entry.stat(follow_symlinks=False)
                except OSError as exc:
                    raise GitUnavailable("读取 Git 项目条目失败：%s" % exc) from exc
                if stat.S_ISLNK(stat_info.st_mode):
                    raise GitDenied("Git 项目里含符号链接，拒绝执行")
                if stat.S_ISDIR(stat_info.st_mode):
                    stack.append(entry.path)
                elif stat.S_ISREG(stat_info.st_mode):
                    if stat_info.st_nlink != 1:
                        raise GitDenied("Git 项目里含硬链接，拒绝执行")
                else:
                    raise GitDenied("Git 项目里含特殊文件（FIFO / 设备 / socket），拒绝执行")
                entries += 1
                if entries > execution.MAX_ENTRIES:
                    raise GitDenied(
                        "Git 项目条目太多（上限 %d），拒绝执行" % execution.MAX_ENTRIES
                    )
    return entries


def _copy_project(src: str, work: str, uid: int) -> dict:
    """把项目内容复制进任务副本根（``/work``）；返回 {相对路径: sha256} 基线。"""
    baseline = {}
    if not os.path.lexists(src):
        return baseline
    _scan_project(src)
    limit = execution._copy_limit()
    total = 0
    stack = [((), src)]
    while stack:
        parts, directory = stack.pop()
        try:
            iterator = os.scandir(directory)
        except OSError as exc:
            raise GitUnavailable("复制 Git 项目失败：%s" % exc) from exc
        with iterator:
            for entry in iterator:
                rel_parts = parts + (entry.name,)
                rel = "/".join(rel_parts)
                try:
                    stat_info = entry.stat(follow_symlinks=False)
                except OSError as exc:
                    raise GitUnavailable("读取 Git 项目条目失败：%s" % exc) from exc
                if stat.S_ISLNK(stat_info.st_mode):
                    raise GitDenied("Git 项目里含符号链接，拒绝执行")
                if stat.S_ISDIR(stat_info.st_mode):
                    destination = os.path.join(work, *rel_parts)
                    try:
                        os.makedirs(destination, 0o700, exist_ok=True)
                        execution._chown(destination, uid, uid)
                    except OSError as exc:
                        raise GitUnavailable("建立任务副本失败：%s" % exc) from exc
                    stack.append((rel_parts, entry.path))
                    continue
                if not stat.S_ISREG(stat_info.st_mode):
                    raise GitDenied("Git 项目里含特殊文件，拒绝执行")
                if stat_info.st_nlink != 1:
                    raise GitDenied("Git 项目里含硬链接，拒绝执行")
                total += stat_info.st_size
                if total > limit:
                    raise GitDenied(
                        "Git 项目超过隔离副本上限（%d MiB），拒绝执行" % (limit // (1024 * 1024))
                    )
                destination = os.path.join(work, *rel_parts)
                try:
                    baseline[rel] = execution._copy_file(
                        entry.path, destination, uid, uid
                    )
                except execution.ExecutionDenied as exc:
                    raise GitDenied(str(exc)) from exc
                except OSError as exc:
                    raise GitUnavailable("复制 Git 项目失败：%s" % exc) from exc
    return baseline


# -------------------------------------------------- 已跟踪列表 / 工作区校验

def _validate_tracked_path(rel: str):
    if not isinstance(rel, str) or not rel or len(rel) > _MAX_PATH:
        raise GitDenied("Git 已跟踪路径不合法")
    if "\x00" in rel or "\\" in rel or rel.startswith("/"):
        raise GitDenied("Git 已跟踪路径不合法")
    parts = rel.split("/")
    if any(part in ("", ".", "..") or len(part) > _MAX_COMPONENT for part in parts):
        raise GitDenied("Git 已跟踪路径不合法")
    if any(ord(ch) < 0x20 for ch in rel):
        raise GitDenied("Git 已跟踪路径含控制字符")
    if any(part.casefold() == REPO_DIR for part in parts):
        raise GitDenied("Git 已跟踪路径不能指向 .git 元数据")


def parse_tracked(raw) -> tuple:
    """解析 ``git ls-files -z``：拒绝截断 / 非法路径 / 重复项 / 空路径。"""
    if isinstance(raw, (bytearray, memoryview)):
        raw = bytes(raw)
    if not isinstance(raw, bytes):
        raise GitDenied("Git 已跟踪列表格式不合法")
    if not raw:
        return ()
    if not raw.endswith(b"\x00"):
        raise GitDenied("Git 已跟踪列表被截断，拒绝保存")
    tracked = []
    seen = set()
    for token in raw.split(b"\x00")[:-1]:
        if not token:
            raise GitDenied("Git 已跟踪列表含空路径")
        try:
            rel = token.decode("utf-8")
        except UnicodeDecodeError as exc:
            raise GitDenied("Git 已跟踪列表含非 UTF-8 路径") from exc
        _validate_tracked_path(rel)
        if rel in seen:
            raise GitDenied("Git 已跟踪列表含重复路径")
        seen.add(rel)
        tracked.append(rel)
        if len(tracked) > git_store.MAX_TRACKED:
            raise GitDenied("Git 已跟踪文件过多，拒绝保存")
    return tuple(tracked)


def _scan_worktree(work: str):
    """拒绝子模块 / 链接 / 特殊文件 / 嵌套 .git；顶层 .git 是托管元数据，跳过。"""
    stack = [((), work)]
    while stack:
        parts, current = stack.pop()
        try:
            iterator = os.scandir(current)
        except OSError as exc:
            raise GitUnavailable("扫描 Git 工作区失败：%s" % exc) from exc
        with iterator:
            for entry in iterator:
                name = entry.name
                if not parts and name == REPO_DIR:
                    continue
                if name.casefold() == REPO_DIR:
                    raise GitDenied("Git 工作区含嵌套 .git / 子模块元数据，拒绝保存")
                if not parts and name == ".gitmodules":
                    raise GitDenied("Git 仓库含子模块（.gitmodules），拒绝保存")
                try:
                    stat_info = entry.stat(follow_symlinks=False)
                except OSError as exc:
                    raise GitUnavailable("扫描 Git 工作区失败：%s" % exc) from exc
                if stat.S_ISLNK(stat_info.st_mode):
                    raise GitDenied("Git 工作区含符号链接，拒绝保存")
                if stat.S_ISDIR(stat_info.st_mode):
                    stack.append((parts + (name,), entry.path))
                elif stat.S_ISREG(stat_info.st_mode):
                    if stat_info.st_nlink != 1:
                        raise GitDenied("Git 工作区含硬链接，拒绝保存")
                else:
                    raise GitDenied("Git 工作区含特殊文件，拒绝保存")


def _validate_worktree(work: str, tracked) -> None:
    """已跟踪项必须是普通文件（链接 / 子模块目录一律拒绝）；其它内容再整体扫一遍。"""
    for rel in tracked:
        full = os.path.join(work, *rel.split("/"))
        try:
            stat_info = os.lstat(full)
        except FileNotFoundError:
            continue  # 工作区里被删掉的已跟踪文件是正常的 status 结果
        except OSError as exc:
            raise GitUnavailable("校验 Git 工作区失败：%s" % exc) from exc
        if stat.S_ISLNK(stat_info.st_mode):
            raise GitDenied("Git 工作区含符号链接，拒绝保存")
        if stat.S_ISDIR(stat_info.st_mode):
            raise GitDenied("Git 工作区含子模块目录，拒绝保存")
    _scan_worktree(work)


# ---------------------------------------------------------------- 输出渲染

def _decode(raw) -> str:
    if isinstance(raw, (bytearray, memoryview)):
        raw = bytes(raw)
    if not isinstance(raw, bytes):
        return str(raw)
    return execution._decode(raw)


def render_status(raw) -> str:
    """把 ``status --porcelain=v1 -z`` 渲染成模型可读文本（分支 + 状态行）。"""
    text = _decode(raw)
    records = [item for item in text.split("\x00") if item]
    branch = ""
    lines = []
    index = 0
    while index < len(records):
        record = records[index]
        index += 1
        if record.startswith("## "):
            branch = record[3:].split("...")[0].strip()
            continue
        if len(record) >= 3 and record[0] in "RC":
            # 重命名 / 复制记录：后一个 token 是原路径。
            original = records[index] if index < len(records) else ""
            if original:
                index += 1
            lines.append("%s %s → %s" % (record[:2].rstrip(), record[3:], original))
            continue
        if len(record) >= 3:
            lines.append("%s %s" % (record[:2].rstrip(), record[3:]))
        else:
            lines.append(record)
    output = []
    if branch:
        output.append("分支：" + branch)
    output.extend(lines or ["（工作区干净）"])
    return "\n".join(output)


def redact_argv(argv) -> list:
    """日志 / 错误里回显命令行前，去掉 URL 里的 userinfo（凭据）。"""
    if not isinstance(argv, (list, tuple)):
        raise GitDenied("argv 必须是字符串列表")
    out = []
    for token in argv:
        if isinstance(token, str) and "://" in token and "@" in token:
            scheme, rest = token.split("://", 1)
            authority, separator, tail = rest.partition("/")
            if "@" in authority:
                host = authority.rsplit("@", 1)[1]
                token = scheme + "://***@" + host
                if separator:
                    token += "/" + tail
        out.append(token)
    return out


# ---------------------------------------------------------------- 执行

def _jobs_cancelled() -> bool:
    """后台任务取消标记（延迟导入避免 tools 包循环导入）。"""
    from .tools import jobs

    return bool(jobs.is_cancelled())


@contextlib.contextmanager
def _no_network(argv, ro_entries):
    yield list(argv), list(ro_entries)


def _run_step(staging, root, uid, env_argv, step_argv, ro_entries, remaining,
              output_cap, token, index, is_cancelled):
    if is_cancelled():
        return None, b"", False, False, True
    if remaining <= 0:
        return None, b"", True, False, False
    unit = "taffy-git-%s-%d.service" % (token, index)
    properties = execution._unit_properties(staging.path, root, ro_entries, remaining)
    return execution._run_unit(
        unit, uid, env_argv, step_argv, "", remaining, None, is_cancelled,
        properties, output_cap,
    )


def _create_project_dir(project: str):
    """独占创建项目目录；返回是否由本次调用创建（用于失败回滚）。"""
    if os.path.lexists(project):
        if os.path.islink(project) or not os.path.isdir(project):
            raise GitDenied("Git 项目路径不是普通目录，拒绝执行")
        return False
    parent = os.path.dirname(project)
    try:
        os.makedirs(parent, 0o700, exist_ok=True)
        os.mkdir(project, 0o755)
        os.chmod(project, 0o755)
    except OSError as exc:
        raise GitUnavailable("创建 Git 项目目录失败：%s" % exc) from exc
    return True


def _create_exclusive_dir(project: str):
    """clone 用：目标目录必须由本次调用独占创建；并发出现的目录一律拒绝。"""
    if os.path.lexists(project):
        raise GitDenied("目标路径已存在，拒绝覆盖克隆")
    parent = os.path.dirname(project)
    try:
        os.makedirs(parent, 0o700, exist_ok=True)
        os.mkdir(project, 0o755)
        os.chmod(project, 0o755)
    except FileExistsError:
        raise GitDenied("目标路径已存在，拒绝覆盖克隆") from None
    except OSError as exc:
        raise GitUnavailable("创建克隆目录失败：%s" % exc) from exc


def _copy_plain(source: str, target: str):
    """发布克隆产物：按源文件 fd 的 owner 可执行位只给 0644 / 0744。

    绝不继承 setuid / setgid / sticky 等任何特殊位；临时目标先 0600，写完 fchmod。
    """
    fd_in = fd_out = None
    try:
        fd_in = os.open(source, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
        stat_info = os.fstat(fd_in)
        if not stat.S_ISREG(stat_info.st_mode) or stat_info.st_nlink != 1:
            raise GitDenied("Git 工作区含链接 / 特殊文件，拒绝发布")
        mode = 0o744 if stat_info.st_mode & stat.S_IXUSR else 0o644
        fd_out = os.open(target, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        while True:
            chunk = os.read(fd_in, 1024 * 1024)
            if not chunk:
                break
            execution._write_all(fd_out, chunk)
        os.fchmod(fd_out, mode)
        os.fsync(fd_out)
    except GitDenied:
        raise
    except OSError as exc:
        raise GitUnavailable("发布 Git 文件失败：%s" % exc) from exc
    finally:
        for descriptor in (fd_in, fd_out):
            if descriptor is not None:
                try:
                    os.close(descriptor)
                except OSError:
                    pass


def _publish_tree(work: str, target: str, created: list):
    """把任务副本（不含 .git）发布进刚创建的空目录；只收普通目录 / 普通文件。

    ``created`` 累积本次新建的每个路径（文件 + 目录），失败回滚只删这些，
    绝不递归删除并发写入的其它文件。
    """
    stack = [(work, target)]
    while stack:
        source, destination = stack.pop()
        try:
            iterator = os.scandir(source)
        except OSError as exc:
            raise GitUnavailable("发布 Git 项目失败：%s" % exc) from exc
        with iterator:
            for entry in iterator:
                if source == work and entry.name == REPO_DIR:
                    continue
                if entry.name.casefold() == REPO_DIR:
                    raise GitDenied("Git 工作区含嵌套 .git，拒绝发布")
                try:
                    stat_info = entry.stat(follow_symlinks=False)
                except OSError as exc:
                    raise GitUnavailable("发布 Git 项目失败：%s" % exc) from exc
                dest = os.path.join(destination, entry.name)
                if stat.S_ISDIR(stat_info.st_mode):
                    try:
                        if not os.path.lexists(dest):
                            os.makedirs(dest, 0o755)
                            created.append(dest)
                    except OSError as exc:
                        raise GitUnavailable("发布 Git 目录失败：%s" % exc) from exc
                    stack.append((entry.path, dest))
                elif stat.S_ISREG(stat_info.st_mode) and stat_info.st_nlink == 1:
                    _copy_plain(entry.path, dest)
                    created.append(dest)
                else:
                    raise GitDenied("Git 工作区含链接 / 特殊文件，拒绝发布")


def _rollback_published(created) -> None:
    """只删本次发布的文件 / 空目录；并发写进同一目录的新文件原样保留。"""
    for path in reversed(created):
        try:
            if os.path.islink(path) or not os.path.isdir(path):
                os.unlink(path)
            else:
                os.rmdir(path)
        except OSError:
            pass


def _remove_empty_dir(project: str) -> None:
    """失败回滚创建的目录：只在为空时删除，绝不递归。"""
    try:
        os.rmdir(project)
    except OSError:
        pass


def _final_check(owner: int, action: str) -> bool:
    """成功之后、发布 / 返回之前再查一次库并检查取消：运行期间可能撤权 / 被取消。"""
    _resolve_policy(owner, action)
    return not _jobs_cancelled()


def _require_clean(step, project_path):
    """switch 前要求工作区干净：有未提交 / 未跟踪改动就拒绝，绝不覆盖。"""
    status_argv = list(build_argv(parse_request("status", project_path)))
    # 连同被 .gitignore 忽略的文件一起检查：switch 可能覆盖它们，不能假装看不见。
    status_argv.append("--ignored=matching")
    code, raw, timed, limited, cancelled = step(status_argv)
    if cancelled:
        raise GitDenied("Git 操作已取消")
    if timed:
        raise GitUnavailable("检查工作区状态超时，拒绝切换分支")
    if limited:
        raise GitUnavailable("检查工作区状态输出超限，拒绝切换分支")
    if code != 0:
        raise GitUnavailable("检查工作区状态失败（退出码 %r）" % (code,))
    text = _decode(raw)
    for record in text.split("\x00"):
        if record and not record.startswith("## "):
            raise GitDenied("工作区有未提交 / 未跟踪改动，拒绝 switch（请先 commit 或清理）")


def _preflight_writeback(user_root: str, work: str, baseline) -> None:
    """切换分支前先算清回写冲突：任何冲突都在保存 metadata 之前失败。"""
    try:
        results, _stats, complete = execution._scan_results(work, EXCLUDES)
    except OSError as exc:
        raise GitUnavailable("检查工作区回写失败：%s" % exc) from exc
    if not complete:
        raise GitDenied("Git 工作区扫描不完整，拒绝切换分支")
    for rel in sorted(results):
        digest, _size = results[rel]
        if rel in baseline and baseline[rel] == digest:
            continue
        ok, why = execution._precheck_write(user_root, rel, baseline.get(rel))
        if not ok:
            raise GitDenied("切换分支会覆盖本地文件（%s：%s），拒绝执行" % (rel, why))
    for rel in sorted(set(baseline) - set(results)):
        ok, why = execution._precheck_delete(user_root, rel, baseline[rel])
        if not ok:
            raise GitDenied("切换分支会删除本地文件（%s：%s），拒绝执行" % (rel, why))


def _writeback_failed(notes) -> bool:
    """回写提示里出现任何未完成 / 冲突信号：整次操作按失败返回。"""
    return any(
        ("冲突" in note) or ("未回写" in note) or ("未全部成功" in note)
        for note in notes
    )


def _metadata_text(request, output: str) -> str:
    action = request.action
    if action == "add":
        return "已暂存：%s" % "、".join(request.files)
    if action == "commit":
        return output.strip() or "已提交"
    if action == "branch":
        if request.branch:
            return "已创建分支：%s" % request.branch
        return output.strip() or "（没有本地分支）"
    if action == "diff":
        return output.strip() or "（没有未暂存差异）"
    if action == "log":
        return output.strip() or "（还没有提交）"
    return output.strip()


def _execute(owner: int, request: GitRequest, argv, staging, timeout: int,
             project: str, registered: bool, session) -> GitOutcome:
    action = request.action
    uid = staging.uid
    work = staging.work
    root, ro_entries = execution._build_rootdir(staging.path, uid, uid, None)
    env_argv = list(execution._env_argv(False))
    env_argv.extend("%s=%s" % (key, value) for key, value in git_env().items())
    token = uuid.uuid4().hex[:12]
    deadline = time.monotonic() + timeout
    used = {"bytes": 0}
    steps = {"index": 0}

    def step(step_argv, step_ro=None):
        remaining = deadline - time.monotonic()
        cap = max(0, execution.OUTPUT_LIMIT_BYTES - used["bytes"])
        outcome = _run_step(
            staging, root, uid, env_argv, step_argv,
            ro_entries if step_ro is None else step_ro,
            remaining, cap, token, steps["index"], _jobs_cancelled,
        )
        steps["index"] += 1
        used["bytes"] += len(outcome[1])
        return outcome

    baseline = {}
    if action != "clone":
        baseline = _copy_project(project, work, uid)
        if registered:
            repo_dir = os.path.join(work, REPO_DIR)
            if not git_store.load_repo(owner, request.path, repo_dir, uid):
                raise GitUnavailable("Git 元数据恢复失败，拒绝执行")
        if action == "switch":
            _require_clean(step, request.path)

    if action in APPROVAL_ACTIONS:
        # 四个敏感动作交 git_actions 编排；remote_step 闭包接任务专属 GitBroker。
        return _execute_approval(
            owner, request, staging, project, baseline, step, ro_entries, session
        )

    if action == "clone":
        context = execution_access.network_step(
            staging, owner, argv, ro_entries, purpose="git"
        )
    else:
        context = _no_network(argv, ro_entries)
    with context as (step_argv, step_ro):
        code, raw, timed, limited, cancelled = step(step_argv, step_ro)

    if cancelled:
        return GitOutcome(False, "错误：Git 操作已取消，未保存任何改动")
    if timed:
        return GitOutcome(False, "错误：Git 操作超时（上限 %d 秒），未保存任何改动" % timeout)
    if limited:
        return GitOutcome(False, "错误：Git 输出超过限制，已终止且未保存任何改动")
    output = _decode(raw)
    if code != 0:
        return GitOutcome(
            False,
            "错误：Git 命令失败（退出码 %r）：\n%s" % (code, output.strip() or "（无输出）"),
        )

    if action == "init":
        import_outcome = step(IMPORT_ARGV)
        import_code, import_raw, import_timed, import_limited, import_cancelled = import_outcome
        if import_cancelled:
            return GitOutcome(False, "错误：Git 操作已取消，未保存任何改动")
        if import_timed:
            return GitOutcome(False, "错误：导入已有文件超时，未保存任何改动")
        if import_limited:
            return GitOutcome(False, "错误：导入已有文件输出超过限制，未保存任何改动")
        if import_code != 0:
            return GitOutcome(
                False,
                "错误：导入已有文件失败（退出码 %r）：\n%s"
                % (import_code, _decode(import_raw).strip() or "（无输出）"),
            )

    persisted = action not in ("status", "diff", "log")
    tracked = ()
    if persisted:
        code, raw, timed, limited, cancelled = step(LS_FILES_ARGV)
        if cancelled:
            return GitOutcome(False, "错误：Git 操作已取消，未保存任何改动")
        if timed:
            return GitOutcome(False, "错误：读取已跟踪文件超时，未保存任何改动")
        if limited:
            return GitOutcome(False, "错误：已跟踪文件列表被截断，拒绝保存")
        if code != 0:
            return GitOutcome(
                False,
                "错误：读取已跟踪文件失败（退出码 %r）：\n%s"
                % (code, _decode(raw).strip() or "（无输出）"),
            )
        tracked = parse_tracked(raw)
        _validate_worktree(work, tracked)

    # 成功之后、发布 / 返回之前再查一次库和取消：运行期间被禁用 / 降级 / 取消，
    # 整份副本丢弃，绝不把越权结果发布出去。
    if not _final_check(owner, action):
        return GitOutcome(False, "错误：Git 操作已取消，未保存任何改动")

    if not persisted:
        text = render_status(raw) if action == "status" else _metadata_text(request, output)
        return GitOutcome(True, text)

    repo_dir = os.path.join(work, REPO_DIR)
    if action == "clone":
        _create_exclusive_dir(project)
        published = []
        try:
            _publish_tree(work, project, published)
            saved = git_store.save_repo(owner, request.path, repo_dir, tracked)
        except BaseException:
            _rollback_published(published)
            _remove_empty_dir(project)
            raise
        if not saved:
            _rollback_published(published)
            _remove_empty_dir(project)
            raise GitUnavailable("Git 元数据保存失败，已撤销克隆目录")
        return GitOutcome(
            True, "已克隆公开仓库到 %s（%d 个已跟踪文件）" % (request.path, len(tracked))
        )

    if action == "init":
        created = _create_project_dir(project)
        try:
            saved = git_store.save_repo(owner, request.path, repo_dir, tracked)
        except BaseException:
            if created:
                _remove_empty_dir(project)
            raise
        if not saved:
            if created:
                _remove_empty_dir(project)
            raise GitUnavailable("Git 元数据保存失败，init 未生效")
        text = "Git 仓库已初始化：%s（main）" % request.path
        if tracked:
            text += "\n已导入 %d 个文件" % len(tracked)
        return GitOutcome(True, text)

    if action == "switch":
        _preflight_writeback(project, work, baseline)
        if not git_store.save_repo(owner, request.path, repo_dir, tracked):
            raise GitUnavailable("Git 元数据保存失败，分支未切换")
        try:
            notes = execution._write_back(project, work, baseline, EXCLUDES)
        except OSError as exc:
            return GitOutcome(
                False, "错误：分支已切换但工作区回写失败（%s），请重新执行 status 检查" % exc
            )
        if _writeback_failed(notes):
            return GitOutcome(
                False,
                "错误：分支已切换但工作区回写冲突，请重新执行 status 检查：%s"
                % "；".join(notes),
            )
        text = "已切换到分支：%s" % request.branch
        if notes:
            text += "\n" + "\n".join(notes)
        return GitOutcome(True, text)

    # add / commit / branch：只更新托管 metadata，不写回工作区
    if not git_store.save_repo(owner, request.path, repo_dir, tracked):
        raise GitUnavailable("Git 元数据保存失败，操作未生效")
    return GitOutcome(True, _metadata_text(request, output))


# ---------------------------------------------------------------- 审批动作

def _approval_redact(text) -> str:
    """审批结果 / 错误说明：去掉 URL 里的凭据，绝不回显敏感信息。"""
    try:
        return git_actions._redact(str(text))
    except Exception:  # noqa: BLE001 - 仅用于说明文本
        return "Git 审批结果不可用"


def _approval_pending(text) -> bool:
    """git_actions 的待批结果（非失败，也不是已执行）。"""
    return isinstance(text, str) and "网页审批" in text


def _approval_failure_text(action, text) -> str:
    """失败 / 异常说明：push 远端状态不明时提示核验，不自动重试。"""
    text = _approval_redact(text)
    if action != "push":
        return text
    return (
        "%s\n（远端写入是否已发生不确定时，请先在网页核验远端状态；本次不会自动重试）"
        % text
    )


def _approval_writeback(owner, request, staging, project, baseline, step, info, session):
    """pull / restore 成功后的受控回写：ls-files、扫描、授权/取消复核、预检、写回。

    pull 与 switch 同逻辑（保存托管 metadata 后写回工作区）；restore 只写回工作
    文件，不保存 / 不改动 HEAD 与任何 Git 元数据。
    """
    action = request.action
    try:
        # 执行期间可能被撤权 / 降级 / 会话失效：写回前重新核验完整授权。
        git_actions._authorize(owner, session, action)
    except git_actions.ActionDenied as exc:
        raise GitDenied("Git 权限复核失败：%s" % _approval_redact(exc)) from None

    code, raw, timed, limited, cancelled = step(LS_FILES_ARGV)
    if cancelled:
        return GitOutcome(False, "错误：Git 操作已取消，未回写任何文件")
    if timed:
        return GitOutcome(False, "错误：读取已跟踪文件超时，未回写任何文件")
    if limited:
        return GitOutcome(False, "错误：已跟踪文件列表被截断，未回写任何文件")
    if code != 0:
        return GitOutcome(False, "错误：读取已跟踪文件失败，未回写任何文件")
    tracked = parse_tracked(raw)
    _validate_worktree(staging.work, tracked)

    # 成功之后、发布 / 返回之前再查一次库和取消。
    if not _final_check(owner, action):
        return GitOutcome(False, "错误：Git 操作已取消，未回写任何文件")
    _preflight_writeback(project, staging.work, baseline)
    if action == "pull":
        if not git_store.save_repo(
            owner, request.path, os.path.join(staging.work, REPO_DIR), tracked
        ):
            raise GitUnavailable("Git 元数据保存失败，拉取结果未回写")
    try:
        notes = execution._write_back(project, staging.work, baseline, EXCLUDES)
    except OSError:
        return GitOutcome(
            False, "错误：Git 操作已完成但工作区回写失败，请重新执行 status 检查"
        )
    if _writeback_failed(notes):
        return GitOutcome(
            False, "错误：Git 操作已完成但工作区回写冲突，请重新执行 status 检查"
        )
    text = _approval_redact(info)
    if notes:
        text += "\n" + "\n".join(notes)
    return GitOutcome(True, text)


def _execute_approval(owner, request, staging, project, baseline, step, ro_entries,
                      session):
    """四个审批动作的唯一执行编排：使用入口处固定的服务端会话身份。"""
    action = request.action

    def remote_step(remote, kind, branch, *, approved_update=None):
        return git_transport.broker_step(
            staging,
            owner,
            ro_entries,
            lambda step_argv, augmented: step(step_argv, augmented),
            remote,
            kind,
            branch,
            approved_update=approved_update,
        )

    try:
        ok, info, needs_writeback = git_actions.perform(
            owner,
            session,
            request,
            staging.work,
            lambda argv: step(list(argv)),
            remote_step,
        )
    except git_actions.ActionDenied as exc:
        raise GitDenied(_approval_failure_text(action, exc)) from None
    except Exception:  # noqa: BLE001 - 内部异常不回显
        raise GitUnavailable(
            _approval_failure_text(action, "Git 审批编排不可用，已拒绝继续")
        ) from None

    if not ok:
        if _approval_pending(info):
            return GitOutcome(False, _approval_redact(info))
        # 非待批失败统一以「错误：」开头：调用方按这个前缀判定失败，不能误判成功。
        return GitOutcome(False, "错误：" + _approval_failure_text(action, info))
    if not needs_writeback:
        # remote / push：远端写入已发生，安全返回；不二次执行，也不因后续取消假称未执行。
        return GitOutcome(True, _approval_redact(info))
    return _approval_writeback(
        owner, request, staging, project, baseline, step, info, session
    )


def run_git(owner, request, *, timeout=DEFAULT_TIMEOUT) -> GitOutcome:
    """服务端唯一 Git 执行入口：身份 / 策略 / 路径校验 → 隔离单元 → 托管保存。"""
    owner_id = _require_owner(owner)
    session = sandbox.current_session()
    if not isinstance(request, GitRequest):
        raise GitDenied("Git 请求必须是已校验的 GitRequest")
    action = request.action
    if not isinstance(action, str):
        raise GitDenied("Git 请求 action 不合法")
    if action in APPROVAL_ACTIONS and not approval_actions_enabled():
        # 第二阶段单独上线：服务环境默认关闭，开关只决定是否进入审批编排。
        raise GitDenied("Git 审批动作未启用（服务端阶段开关关闭），拒绝执行")
    if action in APPROVAL_ACTIONS:
        # 审批动作不过 build_argv：重新 parse 校验结构化参数，防止伪造 GitRequest。
        # GitRequest.files 默认是空元组；parse_request 需要 None 表示“未提供”，
        # 但绝不能把非空 / 非法的 files 吞掉（remote / pull / push 必须被拒绝）。
        files = None if request.files == () else request.files
        try:
            request = parse_request(
                action, request.path, url=request.url, branch=request.branch,
                files=files, message=request.message,
            )
        except GitProtocolError as exc:
            raise GitDenied("Git 参数不合法：%s" % exc) from exc
        argv = None
    else:
        try:
            argv = build_argv(request)
        except GitProtocolError as exc:
            raise GitDenied("Git 参数不合法：%s" % exc) from exc
    action = request.action
    timeout = execution._clamp_timeout(timeout)

    # 1) 策略必须在解析用户路径之前实时查库。
    _resolve_policy(owner_id, action)

    # 2) 项目路径 / 内容 / 登记状态（只读，不执行）。
    project = _resolve_project(owner_id, request.path, session)
    try:
        registered = git_store.repo_exists(owner_id, request.path)
    except ValueError as exc:
        raise GitUnavailable("Git 托管存储不可用：%s" % exc) from exc

    if action == "init":
        if registered:
            raise GitDenied("项目已登记 Git 仓库，拒绝用 init 覆盖；请用 status / add / commit")
        if os.path.lexists(project):
            if os.path.islink(project) or not os.path.isdir(project):
                raise GitDenied("Git 项目路径不是普通目录，拒绝执行")
            _scan_project(project)
    elif action == "clone":
        if registered:
            raise GitDenied("该项目已登记 Git 仓库，拒绝覆盖克隆")
        if os.path.lexists(project):
            raise GitDenied("目标路径已存在，拒绝覆盖克隆")
    else:
        if not registered:
            raise GitDenied("项目还没有登记 Git 仓库，请先 init 再执行 %s" % action)
        if not os.path.isdir(project) or os.path.islink(project):
            raise GitDenied("Git 项目目录不存在或不是普通目录，拒绝执行")
        _scan_project(project)

    # 3) 隔离就绪检查：不就绪就拒绝，绝不回退宿主 Git。
    ready, reason = execution.probe()
    if not ready:
        raise GitUnavailable("隔离 Git 不可用：%s" % reason)

    uid = execution._assign_uid(str(owner_id))
    lock = execution._acquire_slot(str(owner_id))
    try:
        # 排队期间可能被封禁 / 降级 / 撤销 git_local，真正开始前再查一次库。
        _resolve_policy(owner_id, action)
        # 排队期间项目状态也可能变：重新解析路径、查登记状态，且 clone 目标仍须不存在。
        project_after = _resolve_project(owner_id, request.path, session)
        try:
            registered_after = git_store.repo_exists(owner_id, request.path)
        except ValueError as exc:
            raise GitUnavailable("Git 托管存储不可用：%s" % exc) from exc
        if project_after != project or registered_after != registered:
            raise GitDenied("Git 项目在排队期间发生变化，拒绝执行")
        if action == "clone":
            if os.path.lexists(project_after):
                raise GitDenied("目标路径已存在，拒绝覆盖克隆")
        elif os.path.lexists(project_after) and (
            not os.path.isdir(project_after) or os.path.islink(project_after)
        ):
            raise GitDenied("Git 项目目录在排队期间发生变化，拒绝执行")
        with execution.task_staging(str(owner_id), uid=uid) as staging:
            return _execute(owner_id, request, argv, staging, timeout, project,
                            registered, session)
    finally:
        execution._release_slot(lock)


__all__ = [
    "APPROVAL_ENV",
    "DEFAULT_TIMEOUT",
    "GitDenied",
    "GitOutcome",
    "GitRuntimeError",
    "GitUnavailable",
    "MAX_TIMEOUT",
    "approval_actions_enabled",
    "parse_tracked",
    "redact_argv",
    "render_status",
    "run_git",
]
