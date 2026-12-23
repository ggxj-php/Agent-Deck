"""审批绑定的远端与恢复编排（受控 Git 任务内部，无直连、无宿主 Git）。

边界与目标
==========

``docs/superpowers/specs/2026-12-20-execution.md`` 第二阶段：写远端、覆盖工作区文件
必须先由真实用户在受鉴权网页里对**具体操作**做一次性批准。本模块只做**操作编排**：

* 不启动进程、不联网、不执行 Git 二进制、不读凭据、不改用户项目里的 ``.git``；
* 隔离执行全部交给调用方传入的回调：``step(argv)`` 跑在任务副本里，
  ``remote_step(remote, kind, branch, approved_update=None)`` 交给远端中继；
* 身份只认服务端登录态的正整数 owner 与真实会话，每次现查账号、会话归属和
  ``execution_policy.resolve_policy``；任何查库失败都 fail closed。

运行器已经持有项目锁，并把项目副本和从 ``git_store`` 恢复的托管 ``.git`` 放进
``work``；``perform`` 返回成功时由调用方决定是否统一保存副本与 ``.git``。

接口
====

``perform(owner, session, request, work, step, remote_step) -> (ok, info, writeback)``

* ``request``：服务端构造的 ``git_protocol.GitRequest``，只接受四个动作：
  ``remote(url)`` / ``pull(branch)`` / ``push(branch)`` / ``restore(files)``；
* ``step(argv)`` / ``remote_step(...)`` 返回
  ``(code, raw, timed, limited, cancelled)``；固定 argv、无 shell；
* ``(ok, info, writeback)``：``writeback=True`` 只在 pull / restore 成功时返回
  （副本与 ``.git`` 需外部统一保存）；remote / push 不写回复制；
* 身份 / 权限 / 参数 / 绑定 / 审批状态不合法统一抛 ``ActionDenied``；
  执行期超时、输出截断、取消、命令失败返回 ``(False, 说明, False)``。

approval 流程：先拿到受信数据（远端分支 OID、本地 HEAD、干净工作区、副本摘要），
用 ``git_approval.Operation`` 绑定后先 ``consume_approval``；没有可消费的批准就
``request_approval`` 并返回网页待批的非成功结果。用户批准后重新执行同一操作，只有
再次消费成功才真正 fetch / merge / push / restore，且每个批准只消费一次。

远端登记
========

``remote(url)`` 只接受严格规范的 ``https://github.com|gitee.com/owner/repo.git``
（无凭据、无端口、无 query/fragment/编码）。审批通过后把规范 URL 登记到
``git_store.store_root()`` **之外的同级**私有目录（``remote_store_root()``）：

* ``<root>/<owner>/<sha256(owner + NUL + 项目路径)>.json``，目录 0700、文件 0600；
* 临时文件 O_EXCL + fsync + ``os.replace`` 原子替换，拒绝链接 / 非普通文件 /
  放宽权限 / 越界内容；
* 项目里的 ``.git/config``、模型参数、环境变量都不能改变远端；只有这里登记过的
  远端才能 pull / push。

pull / push
===========

两者都要求：管理员、当前策略开放网络且域名允许；push 还要求当前
``git_remote_write``。操作前先查远端**精确分支** OID（``lookup``；首版拒绝不存在的
远端分支），本地 HEAD 必须在该分支上、工作区必须干净，并把 head / target / remote /
branch / 全部副本文件摘要（排除 ``.git``，按路径排序流式哈希，拒绝链接、硬链接、
特殊文件和嵌套 ``.git``）绑定进 Operation。

* pull：消费批准后 ``fetch``，再用 ``rev-parse --verify FETCH_HEAD`` 二次校验目标
  OID 与审批一致，然后固定 ``git merge --ff-only FETCH_HEAD``；成功返回 writeback；
* push：消费批准后只传 ``approved_update=(target, head, branch)``（旧 OID、新 OID、
  分支）给 ``remote_step(..., kind='push')``；不 force、失败不自动重试。

restore
-------

只允许列 HEAD 已跟踪的文件（``ls-tree -r -z --name-only HEAD``），Operation 绑定
files 与这些文件当前内容的摘要（缺失记为特殊标记，内容或缺失状态变化都要重批）。
批准后固定执行 ``git restore --source=HEAD --worktree -- <files>``，成功返回 writeback。
"""
import hashlib
import json
import os
import re
import stat
import uuid

from . import execution_policy, git_approval, git_broker, git_store, store
from .git_protocol import GIT_BINARY, GitRequest

ACTIONS = ("remote", "pull", "push", "restore")
REMOTE_STORE_DIRNAME = "git-remotes"

MAX_REMOTE_RECORD_BYTES = 4096
MAX_SCAN_ENTRIES = 200000
MAX_SCAN_BYTES = 256 * 1024 * 1024
MAX_RESTORE_FILES = 1000
MAX_MESSAGE_CHARS = 400

_MAX_PATH_BYTES = 1024
_MAX_COMPONENT_BYTES = 255
_MAX_BRANCH_BYTES = 255
_MAX_SESSION_BYTES = 128

_OID_RE = re.compile(r"^(?:[0-9a-f]{40}|[0-9a-f]{64})$")
_BRANCH_PART_RE = re.compile(r"^[A-Za-z0-9._-]+$")
_URL_USERINFO_RE = re.compile(r"(https?://)[^/@\s]+@")

# 全部由服务端固定的 argv；不来自模型、不经过 shell。
STATUS_ARGV = (
    GIT_BINARY, "--no-pager", "--literal-pathspecs",
    "status", "--porcelain=v1", "-z", "--ignored=matching",
)
SYMBOLIC_REF_ARGV = (GIT_BINARY, "--no-pager", "symbolic-ref", "--quiet", "HEAD")
HEAD_OID_ARGV = (GIT_BINARY, "--no-pager", "rev-parse", "--verify", "HEAD")
FETCH_HEAD_ARGV = (
    GIT_BINARY, "--no-pager", "rev-parse", "--verify", "FETCH_HEAD",
)
LS_TREE_ARGV = (
    GIT_BINARY, "--no-pager", "--literal-pathspecs",
    "ls-tree", "-r", "-z", "--name-only", "HEAD",
)
MERGE_FF_ARGV = (GIT_BINARY, "--no-pager", "merge", "--ff-only", "FETCH_HEAD")
RESTORE_PREFIX = (
    GIT_BINARY, "--no-pager", "--literal-pathspecs",
    "restore", "--source=HEAD", "--worktree", "--",
)


class ActionDenied(ValueError):
    """身份、权限、参数、绑定或审批状态不允许这次远端 / 恢复操作。"""


# ---------------------------------------------------------------- 基础校验


def _has_control(text):
    for char in text:
        code = ord(char)
        if code < 0x20 or code == 0x7F or 0x80 <= code <= 0x9F:
            return True
    return False


def _under(path, root):
    target = os.path.normcase(os.path.realpath(path))
    base = os.path.normcase(os.path.realpath(root))
    return target == base or target.startswith(base.rstrip(os.sep) + os.sep)


def _require_owner(owner):
    if isinstance(owner, bool) or not isinstance(owner, int) or owner <= 0:
        raise ActionDenied("缺少有效的服务端账号身份")


def _valid_session(session):
    return (
        isinstance(session, str)
        and bool(session)
        and session == session.strip()
        and len(session.encode("utf-8")) <= _MAX_SESSION_BYTES
        and not _has_control(session)
    )


def _session_owned(owner, session):
    """真实会话归属：按 (owner, session) 在账号库会话表里查得到才算。"""
    if not _valid_session(session):
        return False
    try:
        return store.get(owner, session) is not None
    except Exception:                       # noqa: BLE001 - 查库失败一律拒绝
        return False


def _require_identity(owner, session):
    _require_owner(owner)
    if not _session_owned(owner, session):
        raise ActionDenied("会话不存在或不属于当前账号")


def _resolve_policy(owner):
    try:
        return execution_policy.resolve_policy(owner)
    except execution_policy.PolicyDenied as exc:
        raise ActionDenied("Git 权限校验失败：%s" % exc) from exc
    except Exception as exc:                # noqa: BLE001 - 查库失败必须 fail closed
        raise ActionDenied("Git 权限校验失败（账号库不可用）：%s" % exc) from exc


def _authorize(owner, session, action, remote=None):
    """现查身份、会话、Git / 网络 / 管理员 / 远端写权限；任何异常都拒绝。"""
    _require_identity(owner, session)
    policy = _resolve_policy(owner)
    if not policy.git_local:
        raise ActionDenied("当前策略不允许本地 Git")
    if action in ("remote", "pull", "push"):
        if policy.is_admin is not True:
            raise ActionDenied("只有管理员可以使用远端 Git 操作")
        if policy.network == "off":
            raise ActionDenied("当前策略未开放网络")
        if remote is not None:
            host = remote.split("/")[2]
            allowed = policy.allowed_hosts
            if not isinstance(allowed, (tuple, list)) or host not in allowed:
                raise ActionDenied("目标远端不在当前允许访问的域名内")
    if action == "push" and policy.git_remote_write is not True:
        raise ActionDenied("当前没有远端写权限（git_remote_write）")
    return policy


def _canonical_remote(value):
    try:
        return git_broker.canonical_remote(value)
    except git_broker.BrokerError as exc:
        raise ActionDenied("远端地址不合规：%s" % exc) from exc


def _clean_project_path(path):
    if not isinstance(path, str) or not path or path != path.strip():
        raise ActionDenied("项目路径不能为空或带首尾空白")
    if len(path.encode("utf-8")) > _MAX_PATH_BYTES:
        raise ActionDenied("项目路径过长")
    if "\x00" in path or "\\" in path or path.startswith("/"):
        raise ActionDenied("项目路径必须是相对、干净路径")
    if _has_control(path):
        raise ActionDenied("项目路径含控制字符")
    for part in path.split("/"):
        if part in ("", ".", ".."):
            raise ActionDenied("项目路径含空段 / . / ..")
        if part != part.strip() or part.startswith("-"):
            raise ActionDenied("项目路径目录段不合法")
        if part.casefold() == ".git":
            raise ActionDenied("项目路径不能指向 Git 元数据")
        if len(part.encode("utf-8")) > _MAX_COMPONENT_BYTES:
            raise ActionDenied("项目路径目录段过长")
    return path


def _clean_rel(value, label):
    """提交给 Git 的相对路径 / 文件名：严格、无歧义、不能指向 .git。"""
    if not isinstance(value, str) or not value or value != value.strip():
        raise ActionDenied("%s不能为空或带首尾空白" % label)
    if len(value.encode("utf-8")) > _MAX_PATH_BYTES:
        raise ActionDenied("%s过长" % label)
    if "\x00" in value or "\\" in value or ":" in value or "~" in value:
        raise ActionDenied("%s含备用分隔符 / 盘符 / 家目录写法" % label)
    if value.startswith("/"):
        raise ActionDenied("%s必须是相对路径" % label)
    if _has_control(value):
        raise ActionDenied("%s含控制字符" % label)
    for part in value.split("/"):
        if part in ("", ".", ".."):
            raise ActionDenied("%s含空段 / . / .." % label)
        if part != part.strip() or part.startswith("-"):
            raise ActionDenied("%s目录段不合法" % label)
        if part.casefold() == ".git":
            raise ActionDenied("%s不能指向 Git 元数据" % label)
        if len(part.encode("utf-8")) > _MAX_COMPONENT_BYTES:
            raise ActionDenied("%s目录段过长" % label)
    return value


def _clean_branch(branch):
    if not isinstance(branch, str):
        raise ActionDenied("branch 必须是字符串")
    if not branch or branch != branch.strip():
        raise ActionDenied("branch 不能为空或带首尾空白")
    if len(branch.encode("utf-8")) > _MAX_BRANCH_BYTES:
        raise ActionDenied("branch 过长")
    if _has_control(branch):
        raise ActionDenied("branch 含控制字符")
    lowered = branch.casefold()
    if lowered == "head" or lowered.startswith("refs/"):
        raise ActionDenied("branch 不能是 HEAD 或 full ref")
    if ".." in branch or "@" in branch:
        raise ActionDenied("branch 不能含 .. 或 @")
    if branch.startswith(("/", ".", "-")) or branch.endswith("/"):
        raise ActionDenied("branch 不能以 / . - 开头或以 / 结尾")
    for part in branch.split("/"):
        if part in ("", ".", ".."):
            raise ActionDenied("branch 含空段 / . / ..")
        if _BRANCH_PART_RE.fullmatch(part) is None:
            raise ActionDenied("branch 只允许字母、数字、. _ - /")
        if part.startswith((".", "-")):
            raise ActionDenied("branch 目录段不能以 . 或 - 开头")
        if part.endswith(".") or part.endswith(".lock"):
            raise ActionDenied("branch 目录段不能以 . 或 .lock 结尾")
    return branch


def _clean_files(files):
    if isinstance(files, (str, bytes)) or not isinstance(files, (list, tuple)):
        raise ActionDenied("restore 必须给出显式文件列表")
    if not files:
        raise ActionDenied("restore 必须列出要恢复的文件")
    if len(files) > MAX_RESTORE_FILES:
        raise ActionDenied("restore 文件数量过多")
    names = []
    seen = set()
    for name in files:
        _clean_rel(name, "restore 文件名")
        if name in seen:
            raise ActionDenied("restore 文件不能重复")
        seen.add(name)
        names.append(name)
    return tuple(sorted(names))


# ---------------------------------------------------------------- 远端登记


def remote_store_root():
    """登记根的真实路径：``git_store.store_root()`` 的同级独立目录；不可用时 ""。"""
    root = git_store.store_root()
    if not root:
        return ""
    parent = os.path.dirname(root)
    if not parent:
        return ""
    candidate = os.path.realpath(os.path.join(parent, REMOTE_STORE_DIRNAME))
    if candidate == root or _under(candidate, root) or _under(root, candidate):
        return ""
    return candidate


def origin_record_path(owner, path):
    """owner + 项目路径 sha256 对应的登记文件绝对路径；不改文件系统。"""
    _require_owner(owner)
    _clean_project_path(path)
    root = remote_store_root()
    if not root:
        raise ActionDenied("Git 远端登记目录配置不合法或不可用")
    key = git_store._project_path(path)
    digest = hashlib.sha256(("%d\x00%s" % (owner, key)).encode("utf-8")).hexdigest()
    return os.path.join(root, str(owner), digest + ".json")


def _prepare_remote_root():
    root = remote_store_root()
    if not root:
        raise ActionDenied("Git 远端登记目录配置不合法或不可用")
    try:
        if os.path.lexists(root):
            if os.path.islink(root) or not os.path.isdir(root):
                raise ActionDenied("Git 远端登记根不是普通私有目录")
        else:
            os.makedirs(root, mode=0o700)
    except ActionDenied:
        raise
    except OSError as exc:
        raise ActionDenied("Git 远端登记目录创建失败") from exc
    if os.path.islink(root) or not os.path.isdir(root):
        raise ActionDenied("Git 远端登记根不是普通私有目录")
    try:
        os.chmod(root, 0o700)
    except OSError as exc:
        raise ActionDenied("Git 远端登记目录无法收紧权限") from exc
    return root


def _write_all(fd, data):
    view = memoryview(data)
    while view:
        written = os.write(fd, view)
        view = view[written:]


def _write_origin(owner, path, remote):
    """把已审批的规范远端原子写进私有登记：0600、O_EXCL 临时文件、fsync、替换。"""
    record = origin_record_path(owner, path)
    owner_dir = os.path.dirname(record)
    _prepare_remote_root()
    try:
        if os.path.lexists(owner_dir):
            if os.path.islink(owner_dir) or not os.path.isdir(owner_dir):
                raise ActionDenied("Git 远端登记目录不是普通目录")
        else:
            os.makedirs(owner_dir, mode=0o700)
        os.chmod(owner_dir, 0o700)
    except ActionDenied:
        raise
    except OSError as exc:
        raise ActionDenied("Git 远端登记目录不可用") from exc

    payload = {
        "version": 1,
        "owner": owner,
        "path": path,
        "remote": remote,
    }
    data = json.dumps(
        payload, ensure_ascii=False, sort_keys=True, separators=(",", ":")
    ).encode("utf-8")
    tmp = os.path.join(owner_dir, ".%s.tmp" % uuid.uuid4().hex)
    try:
        fd = os.open(
            tmp,
            os.O_WRONLY | os.O_CREAT | os.O_EXCL
            | getattr(os, "O_NOFOLLOW", 0),
            0o600,
        )
    except OSError as exc:
        raise ActionDenied("Git 远端登记写入失败") from exc
    try:
        try:
            _write_all(fd, data)
            os.fsync(fd)
        finally:
            os.close(fd)
        os.replace(tmp, record)
        os.chmod(record, 0o600)
    except OSError as exc:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise ActionDenied("Git 远端登记写入失败") from exc


def _load_origin(owner, path):
    """读回受信登记；没有登记返回 None，登记不可信 / 被改坏一律拒绝。"""
    record = origin_record_path(owner, path)
    try:
        info = os.lstat(record)
    except FileNotFoundError:
        return None
    except OSError as exc:
        raise ActionDenied("Git 远端登记不可读") from exc
    if stat.S_ISLNK(info.st_mode) or not stat.S_ISREG(info.st_mode):
        raise ActionDenied("Git 远端登记不是普通文件")
    if info.st_nlink != 1:
        raise ActionDenied("Git 远端登记含硬链接")
    if stat.S_IMODE(info.st_mode) != 0o600:
        raise ActionDenied("Git 远端登记权限被放宽")
    if not 0 < info.st_size <= MAX_REMOTE_RECORD_BYTES:
        raise ActionDenied("Git 远端登记大小不合法")
    flags = (
        os.O_RDONLY
        | getattr(os, "O_NOFOLLOW", 0)
        | getattr(os, "O_CLOEXEC", 0)
    )
    try:
        fd = os.open(record, flags)
    except OSError as exc:
        raise ActionDenied("Git 远端登记不可读") from exc
    try:
        opened = os.fstat(fd)
        if (opened.st_dev, opened.st_ino) != (info.st_dev, info.st_ino):
            raise ActionDenied("Git 远端登记在读取时发生变化")
        raw = os.read(fd, MAX_REMOTE_RECORD_BYTES + 1)
    except OSError as exc:
        raise ActionDenied("Git 远端登记不可读") from exc
    finally:
        os.close(fd)
    if len(raw) > MAX_REMOTE_RECORD_BYTES:
        raise ActionDenied("Git 远端登记大小不合法")
    try:
        data = json.loads(raw.decode("utf-8"))
    except (ValueError, UnicodeDecodeError) as exc:
        raise ActionDenied("Git 远端登记内容不合法") from exc
    if not isinstance(data, dict):
        raise ActionDenied("Git 远端登记内容不合法")
    if data.get("version") != 1:
        raise ActionDenied("Git 远端登记版本不合法")
    if data.get("owner") != owner or data.get("path") != path:
        raise ActionDenied("Git 远端登记与项目不匹配")
    remote = _canonical_remote(data.get("remote"))
    return remote


def _load_origin_or_deny(owner, path):
    remote = _load_origin(owner, path)
    if remote is None:
        raise ActionDenied("项目还没有登记受信远端，请先用 remote 设置 origin")
    return remote


# ---------------------------------------------------------------- 任务副本


def _require_work(work):
    if not isinstance(work, str) or not work or not os.path.isabs(work):
        raise ActionDenied("Git 任务副本路径不合法")
    if os.path.islink(work) or not os.path.isdir(work):
        raise ActionDenied("Git 任务副本不是普通目录")
    git_dir = os.path.join(work, ".git")
    if os.path.islink(git_dir) or not os.path.isdir(git_dir):
        raise ActionDenied("Git 任务副本缺少可信 .git 元数据")
    return work


# ---------------------------------------------------------------- 执行回调


def _normalize_outcome(outcome):
    if not isinstance(outcome, tuple) or len(outcome) != 5:
        raise ActionDenied("隔离 Git 执行结果不合法")
    code, raw, timed, limited, cancelled = outcome
    if isinstance(code, bool) or not isinstance(code, int):
        raise ActionDenied("隔离 Git 执行结果不合法")
    if isinstance(raw, (bytearray, memoryview)):
        raw = bytes(raw)
    if not isinstance(raw, bytes):
        raise ActionDenied("隔离 Git 执行结果不合法")
    for flag in (timed, limited, cancelled):
        if not isinstance(flag, bool):
            raise ActionDenied("隔离 Git 执行结果不合法")
    return code, raw, timed, limited, cancelled


def _run_local(step, argv):
    try:
        outcome = step(list(argv))
    except ActionDenied:
        raise
    except Exception as exc:               # noqa: BLE001 - 回调异常 fail closed
        raise ActionDenied("隔离 Git 执行不可用") from exc
    return _normalize_outcome(outcome)


def _run_remote(remote_step, remote, kind, branch, *, approved_update=None):
    try:
        if approved_update is None:
            outcome = remote_step(remote, kind, branch)
        else:
            outcome = remote_step(
                remote, kind, branch, approved_update=approved_update)
    except ActionDenied:
        raise
    except Exception as exc:               # noqa: BLE001 - 回调异常 fail closed
        raise ActionDenied("隔离远端 Git 执行不可用") from exc
    return _normalize_outcome(outcome)


def _must(step, argv, what):
    code, raw, timed, limited, cancelled = _run_local(step, argv)
    if cancelled:
        raise ActionDenied("%s已取消" % what)
    if timed:
        raise ActionDenied("%s超时" % what)
    if limited:
        raise ActionDenied("%s输出被截断" % what)
    if code != 0:
        raise ActionDenied("%s失败（退出码 %r）" % (what, code))
    return raw


def _redact(text):
    return _URL_USERINFO_RE.sub(r"\1***@", text)


def _safe_text(raw):
    try:
        text = raw.decode("utf-8", errors="replace")
    except Exception:                       # noqa: BLE001 - 仅用于错误说明
        return ""
    text = _redact(text)
    chars = []
    for char in text:
        if char in "\n\t":
            chars.append(" ")
        elif ord(char) < 0x20 or ord(char) == 0x7F:
            chars.append(" ")
        else:
            chars.append(char)
    return " ".join("".join(chars).split())[:MAX_MESSAGE_CHARS]


def _failure(label, outcome):
    """执行期失败统一转成非成功结果；返回 None 表示命令成功。"""
    code, raw, timed, limited, cancelled = outcome
    if cancelled:
        return (False, "%s已取消，未保存任何改动" % label, False)
    if timed:
        return (False, "%s超时，未保存任何改动" % label, False)
    if limited:
        return (False, "%s输出超过限制，未保存任何改动" % label, False)
    if code != 0:
        detail = _safe_text(raw)
        return (
            False,
            "%s失败（退出码 %r）：%s" % (label, code, detail or "（无输出）"),
            False,
        )
    return None


# ---------------------------------------------------------------- 状态读取


def _decode_oid(raw, what):
    try:
        text = raw.decode("ascii")
    except UnicodeDecodeError as exc:
        raise ActionDenied("%s输出不是 ASCII" % what) from exc
    if not text.endswith("\n"):
        raise ActionDenied("%s输出被截断" % what)
    line = text[:-1]
    if "\n" in line or "\r" in line:
        raise ActionDenied("%s输出不合法" % what)
    if _OID_RE.fullmatch(line) is None:
        raise ActionDenied("%s输出不是完整提交号" % what)
    return line


def _read_head_oid(step):
    raw = _must(step, HEAD_OID_ARGV, "读取本地提交")
    return _decode_oid(raw, "读取本地提交")


def _read_current_branch(step):
    raw = _must(step, SYMBOLIC_REF_ARGV, "读取当前分支")
    try:
        text = raw.decode("ascii")
    except UnicodeDecodeError as exc:
        raise ActionDenied("当前分支输出不是 ASCII") from exc
    if not text.endswith("\n"):
        raise ActionDenied("当前分支输出被截断")
    ref = text[:-1]
    if "\n" in ref or "\r" in ref or not ref.startswith("refs/heads/"):
        raise ActionDenied("当前 HEAD 不在普通分支上，拒绝远端操作")
    return ref[len("refs/heads/"):]


def _require_branch_state(step, branch):
    current = _read_current_branch(step)
    if current != branch:
        raise ActionDenied("本地 HEAD 不在目标分支 %s 上" % branch)
    return _read_head_oid(step)


def _require_clean(step):
    code, raw, timed, limited, cancelled = _run_local(step, STATUS_ARGV)
    if cancelled:
        raise ActionDenied("检查工作区状态已取消")
    if timed:
        raise ActionDenied("检查工作区状态超时，拒绝远端操作")
    if limited:
        raise ActionDenied("检查工作区状态输出被截断，拒绝远端操作")
    if code != 0:
        raise ActionDenied("检查工作区状态失败（退出码 %r）" % code)
    if not raw:
        return
    if not raw.endswith(b"\x00"):
        raise ActionDenied("工作区状态输出被截断，拒绝远端操作")
    for record in raw.split(b"\x00")[:-1]:
        if record:
            raise ActionDenied("工作区有未提交 / 未跟踪改动，拒绝远端操作")


def _hash_regular(digest, path):
    try:
        fd = os.open(
            path,
            os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
            | getattr(os, "O_CLOEXEC", 0),
        )
    except OSError as exc:
        raise ActionDenied("读取 Git 副本文件失败") from exc
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode):
            raise ActionDenied("Git 副本含非普通文件")
        if info.st_nlink != 1:
            raise ActionDenied("Git 副本含硬链接")
        while True:
            try:
                chunk = os.read(fd, 1024 * 1024)
            except OSError as exc:
                raise ActionDenied("读取 Git 副本文件失败") from exc
            if not chunk:
                break
            digest.update(chunk)
    finally:
        os.close(fd)


def _worktree_digest(work):
    """排除顶层 .git 的全部副本文件摘要：路径排序、内容流式哈希、拒绝链接。"""
    files = []
    stack = [(work, "")]
    entries = 0
    total = 0
    while stack:
        directory, prefix = stack.pop()
        try:
            iterator = os.scandir(directory)
        except OSError as exc:
            raise ActionDenied("读取 Git 副本失败") from exc
        with iterator:
            for entry in iterator:
                name = entry.name
                if not prefix and name == ".git":
                    continue
                if name.casefold() == ".git":
                    raise ActionDenied("Git 副本含嵌套 .git，拒绝绑定摘要")
                rel = prefix + name
                try:
                    info = entry.stat(follow_symlinks=False)
                except OSError as exc:
                    raise ActionDenied("读取 Git 副本条目失败") from exc
                if stat.S_ISLNK(info.st_mode):
                    raise ActionDenied("Git 副本含符号链接，拒绝绑定摘要")
                if stat.S_ISDIR(info.st_mode):
                    entries += 1
                    stack.append((entry.path, rel + "/"))
                elif stat.S_ISREG(info.st_mode):
                    if info.st_nlink != 1:
                        raise ActionDenied("Git 副本含硬链接，拒绝绑定摘要")
                    entries += 1
                    total += info.st_size
                    if entries > MAX_SCAN_ENTRIES:
                        raise ActionDenied("Git 副本条目过多，拒绝绑定摘要")
                    if total > MAX_SCAN_BYTES:
                        raise ActionDenied("Git 副本过大，拒绝绑定摘要")
                    files.append((rel, entry.path))
                else:
                    raise ActionDenied("Git 副本含特殊文件，拒绝绑定摘要")
    files.sort(key=lambda item: item[0])
    digest = hashlib.sha256()
    for rel, path in files:
        digest.update(b"F\x00")
        digest.update(rel.encode("utf-8"))
        digest.update(b"\x00")
        _hash_regular(digest, path)
        digest.update(b"\x00")
    return digest.hexdigest()


def _parse_tracked(raw):
    if isinstance(raw, (bytearray, memoryview)):
        raw = bytes(raw)
    if not isinstance(raw, bytes):
        raise ActionDenied("HEAD 文件列表格式不合法")
    if not raw:
        return ()
    if not raw.endswith(b"\x00"):
        raise ActionDenied("HEAD 文件列表被截断，拒绝恢复")
    names = []
    seen = set()
    for token in raw.split(b"\x00")[:-1]:
        if not token:
            raise ActionDenied("HEAD 文件列表含空路径")
        try:
            rel = token.decode("utf-8")
        except UnicodeDecodeError as exc:
            raise ActionDenied("HEAD 文件列表含非 UTF-8 路径") from exc
        _clean_rel(rel, "HEAD 已跟踪文件名")
        if rel in seen:
            raise ActionDenied("HEAD 文件列表含重复路径")
        seen.add(rel)
        names.append(rel)
        if len(names) > MAX_SCAN_ENTRIES:
            raise ActionDenied("HEAD 已跟踪文件过多")
    return tuple(names)


def _inside_file(work, rel):
    """按段拒绝链接地解析 work 内相对路径；不存在返回 None。"""
    current = work
    parts = rel.split("/")
    for index, part in enumerate(parts):
        current = os.path.join(current, part)
        try:
            info = os.lstat(current)
        except FileNotFoundError:
            return None
        except OSError as exc:
            raise ActionDenied("读取 restore 文件失败") from exc
        if stat.S_ISLNK(info.st_mode):
            raise ActionDenied("restore 文件路径含符号链接，拒绝绑定摘要")
        last = index == len(parts) - 1
        if last:
            if not stat.S_ISREG(info.st_mode):
                raise ActionDenied("restore 只能绑定普通文件")
            if info.st_nlink != 1:
                raise ActionDenied("restore 文件含硬链接")
            return current
        if not stat.S_ISDIR(info.st_mode):
            return None
    return None


def _files_digest(work, files):
    """restore 绑定：文件内容摘要，文件缺失用特殊标记区分。"""
    digest = hashlib.sha256()
    for rel in files:
        digest.update(b"F\x00")
        digest.update(rel.encode("utf-8"))
        digest.update(b"\x00")
        path = _inside_file(work, rel)
        if path is None:
            digest.update(b"M\x00")
        else:
            _hash_regular(digest, path)
            digest.update(b"\x00")
    return digest.hexdigest()


def _parse_lookup(raw, branch):
    if not raw:
        raise ActionDenied("远端不存在分支 %s，拒绝操作（首版不支持新建远端分支）" % branch)
    try:
        text = raw.decode("ascii")
    except UnicodeDecodeError as exc:
        raise ActionDenied("远端查询输出不是 ASCII") from exc
    if "\x00" in text:
        raise ActionDenied("远端查询输出含 NUL")
    if not text.endswith("\n"):
        raise ActionDenied("远端查询输出被截断，拒绝操作")
    lines = text[:-1].split("\n")
    if len(lines) != 1:
        raise ActionDenied("远端查询返回了多个引用，拒绝操作")
    oid, separator, ref = lines[0].partition("\t")
    if not separator or _OID_RE.fullmatch(oid) is None:
        raise ActionDenied("远端查询输出不合法")
    if ref != "refs/heads/" + branch:
        raise ActionDenied("远端查询引用不是目标分支 %s" % branch)
    return oid


def _lookup(remote_step, remote, branch):
    """返回 (target_oid, None) 或 (None, 非成功结果)。"""
    outcome = _run_remote(remote_step, remote, "lookup", branch)
    failure = _failure("远端分支查询", outcome)
    if failure is not None:
        return None, failure
    return _parse_lookup(outcome[1], branch), None


# ---------------------------------------------------------------- approval


def _describe(operation):
    if operation.action == "remote":
        return "设置远端 origin：%s" % operation.remote
    if operation.action == "pull":
        return "pull %s（目标 %s）" % (operation.branch, operation.target)
    if operation.action == "push":
        return "push %s（%s → %s）" % (
            operation.branch, operation.target, operation.head)
    return "restore %d 个文件（%s）" % (len(operation.files), operation.path)


def _pending_message(description):
    return "已提交网页审批，需要用户确认后重新执行：%s" % description


def _build_operation(fields):
    try:
        return git_approval.Operation(**fields)
    except git_approval.OperationError as exc:
        raise ActionDenied("Git 操作参数不合法：%s" % exc) from exc


def _consume_or_request(owner, session, operation):
    """先消费；没有可消费的批准就申请并返回公开描述（非 None 表示待批）。"""
    try:
        digest = git_approval.operation_digest(operation)
        if git_approval.consume_approval(owner, session, digest):
            return None
        git_approval.request_approval(owner, session, operation)
    except git_approval.ApprovalDenied as exc:
        raise ActionDenied("Git 审批不可用：%s" % exc) from exc
    except git_approval.OperationError as exc:
        raise ActionDenied("Git 审批参数不合法：%s" % exc) from exc
    return _describe(operation)


# ---------------------------------------------------------------- 四个动作


def _perform_remote(owner, session, request, work, step, remote_step):
    url = request.url
    if url is None:
        raise ActionDenied("remote 必须给出远端地址")
    remote = _canonical_remote(url)
    _authorize(owner, session, "remote", remote)
    _clean_project_path(request.path)
    origin_record_path(owner, request.path)      # 目录不可用要在审批前失败
    operation = _build_operation({
        "action": "remote",
        "path": request.path,
        "remote": remote,
    })
    pending = _consume_or_request(owner, session, operation)
    if pending is not None:
        return (False, _pending_message(pending), False)
    _authorize(owner, session, "remote", remote)
    _write_origin(owner, request.path, remote)
    return (True, "已登记受信远端 origin：%s" % remote, False)


def _perform_pull(owner, session, request, work, step, remote_step):
    path = request.path
    branch = _clean_branch(request.branch)
    _require_work(work)
    remote = _load_origin_or_deny(owner, path)
    _authorize(owner, session, "pull", remote)
    head = _require_branch_state(step, branch)
    _require_clean(step)
    digest = _worktree_digest(work)
    target, failure = _lookup(remote_step, remote, branch)
    if failure is not None:
        return failure
    operation = _build_operation({
        "action": "pull",
        "path": path,
        "remote": remote,
        "branch": branch,
        "head": head,
        "target": target,
        "worktree_digest": digest,
        "files": (),
    })
    pending = _consume_or_request(owner, session, operation)
    if pending is not None:
        return (False, _pending_message(pending), False)

    _authorize(owner, session, "pull", remote)
    outcome = _run_remote(remote_step, remote, "fetch", branch)
    failure = _failure("拉取", outcome)
    if failure is not None:
        return failure
    fetched = _decode_oid(
        _must(step, FETCH_HEAD_ARGV, "读取拉取结果"), "读取拉取结果")
    if fetched != target:
        raise ActionDenied("拉取到的提交与审批目标不一致，已停止合并，请重新审批")
    _authorize(owner, session, "pull", remote)
    failure = _failure("快进合并", _run_local(step, MERGE_FF_ARGV))
    if failure is not None:
        return failure
    return (True, "已拉取并快进合并分支 %s 到 %s" % (branch, target), True)


def _perform_push(owner, session, request, work, step, remote_step):
    path = request.path
    branch = _clean_branch(request.branch)
    _require_work(work)
    remote = _load_origin_or_deny(owner, path)
    _authorize(owner, session, "push", remote)
    head = _require_branch_state(step, branch)
    _require_clean(step)
    digest = _worktree_digest(work)
    target, failure = _lookup(remote_step, remote, branch)
    if failure is not None:
        return failure
    operation = _build_operation({
        "action": "push",
        "path": path,
        "remote": remote,
        "branch": branch,
        "head": head,
        "target": target,
        "worktree_digest": digest,
        "files": (),
    })
    pending = _consume_or_request(owner, session, operation)
    if pending is not None:
        return (False, _pending_message(pending), False)

    _authorize(owner, session, "push", remote)
    outcome = _run_remote(
        remote_step,
        remote,
        "push",
        branch,
        approved_update=(target, head, branch),
    )
    failure = _failure("推送", outcome)
    if failure is not None:
        return failure
    return (True, "已推送分支 %s 到 %s（%s）" % (branch, remote, head), False)


def _perform_restore(owner, session, request, work, step, remote_step):
    files = _clean_files(request.files)
    _require_work(work)
    _authorize(owner, session, "restore")
    head = _read_head_oid(step)
    tracked = _parse_tracked(_must(step, LS_TREE_ARGV, "读取 HEAD 文件列表"))
    known = set(tracked)
    missing = [name for name in files if name not in known]
    if missing:
        raise ActionDenied(
            "restore 只能恢复 HEAD 已跟踪文件：%s" % "、".join(missing[:5]))
    digest = _files_digest(work, files)
    operation = _build_operation({
        "action": "restore",
        "path": request.path,
        "remote": None,
        "branch": None,
        "head": head,
        "target": head,
        "worktree_digest": digest,
        "files": files,
    })
    pending = _consume_or_request(owner, session, operation)
    if pending is not None:
        return (False, _pending_message(pending), False)

    _authorize(owner, session, "restore")
    argv = tuple(RESTORE_PREFIX) + files
    failure = _failure("恢复文件", _run_local(step, argv))
    if failure is not None:
        return failure
    return (True, "已把 %d 个文件恢复为 HEAD 版本" % len(files), True)


# ---------------------------------------------------------------- 入口


def perform(owner, session, request, work, step, remote_step):
    """受控 Git 任务内部的远端 / 恢复编排；见模块文档与 ``tests/test_git_actions.py``。"""
    if not isinstance(request, GitRequest):
        raise ActionDenied("Git 请求必须是服务端构造的 GitRequest")
    action = request.action
    if not isinstance(action, str) or action not in ACTIONS:
        raise ActionDenied("不支持的 Git 远端 / 恢复操作：%r" % (action,))
    if not callable(step) or not callable(remote_step):
        raise ActionDenied("Git 执行回调不可用")
    _require_identity(owner, session)
    if action == "remote":
        return _perform_remote(owner, session, request, work, step, remote_step)
    if action == "pull":
        return _perform_pull(owner, session, request, work, step, remote_step)
    if action == "push":
        return _perform_push(owner, session, request, work, step, remote_step)
    return _perform_restore(owner, session, request, work, step, remote_step)


__all__ = [
    "ACTIONS",
    "ActionDenied",
    "MAX_RESTORE_FILES",
    "REMOTE_STORE_DIRNAME",
    "origin_record_path",
    "perform",
    "remote_store_root",
]
