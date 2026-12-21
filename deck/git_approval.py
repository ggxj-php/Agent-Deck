"""按账号 / 会话 / 操作摘要绑定的一次性 Git 审批（第二阶段，独立模块）。

边界与目标
==========

``docs/superpowers/specs/2026-12-20-execution.md``：写远端、覆盖文件等操作要先拿到
真实用户对**具体操作**的一次性批准。本模块只做审批状态机，**不**执行 Git、不访问
网络、不读写远端、不保存任何凭据；凭据由任务外代理按仓库限定（未来集成），绝不进入
Operation、摘要或公开摘要。

状态只存当前进程内存（单进程服务）：线程锁保护、按 ``time.monotonic`` 5 分钟过期、
总数与会话数都有上限。进程重启后全部丢弃——**绝不默认同意**，重启后旧审批一律
消费失败，必须重新申请并由用户重新确认。

Operation 与摘要
================

Operation 是服务端用**受信数据**构造的冻结对象（八字段）::

    Operation(action, path, remote, branch, head, target,
              worktree_digest, files)

* ``action``：仅 ``push`` / ``pull`` / ``restore`` / ``remote``（remote 表示设置远端
  地址）。不接受模型自带的命令、参数或审批参数。
* ``path``：工作区内项目相对路径（与 Git 工具的项目登记一致）。
* ``remote``：push/pull/remote 必填的 HTTPS 远端地址；restore 必须为 ``None``。
  只接受无凭据、无端口、无 query/fragment/编码/歧义的写法；带 userinfo（``@``）、
  ``http``、``ssh``、IP、非小写主机等一律在构造 Operation 时拒绝。
* ``branch``：push/pull 必填的目标分支；restore/remote 必须为 ``None``。
* ``head`` / ``target``：源提交 / 目标提交，40 或 64 位小写十六进制。
* ``worktree_digest``：服务端计算的工作区摘要（64 位小写十六进制）；restore 用它
  绑定被覆盖前的工作区状态，remote 设置为 ``None``。
* ``files``：被覆盖文件列表，构造时归一化排序并拒绝重复/穿越；restore 必须非空。

``operation_digest`` 是八个字段规范化 JSON（``sort_keys`` + 紧凑分隔符）的 sha256。
它稳定、与进程无关、不含 owner/session 与凭据；同一操作在不同账号/会话下摘要相同，
但消费时还必须同时匹配 owner + session。

生命周期与接口（含未来接入点）
==============================

1. 模型只能请求 Git 工具，由**服务端**用校验后的结构化请求、托管仓库元数据和真实
   工作区摘要构造 ``Operation``，再调用 ``request_approval(owner, session,
   operation)``。owner/session 只能来自服务端登录态与真实会话归属，不接受模型声明。
2. ``request_approval`` 现查真实账号、会话所有权和 ``execution_policy.resolve_policy``
   当前权限；通过后产生带随机 id 的公开摘要（不含凭据）供 Web 展示。同一会话对同一
   摘要的重复请求复用同一条待确认记录。
3. 用户在未来**受鉴权的 Web**端点里确认（例如 ``POST /api/git/approvals/decide``：
   服务端 cookie -> owner、校验会话归属后调用
   ``decide_approval(owner, session, approval_id, approved)``）。
   ``decide_approval`` 绝不注册为模型工具、不接受模型传入的批准参数；模型既看不到也
   不能调用它。
4. 用户批准后，git 运行时必须**重新执行同一个操作**：重新从受信状态构造 Operation、
   重新计算摘要并调用 ``consume_approval(owner, session, operation_digest)``；只有返回
   ``True`` 才允许继续，且该批准随即作废（原子单次消费）。禁止把旧摘要、旧 id 或模型
   声明的「已批准」当作授权。
5. 消费时再次现查账号、会话和策略：过期、重放、跨账号/会话、拒绝、会话删除、降权、
   撤权、断网、关闭本地 Git、目标/内容变化全部失败。被拒绝或授权失效的待确认记录
   立即作废。

单进程内存是刻意选择：当前部署只有一个 Web 进程。未来若多进程，必须换成带原子
CAS（例如数据库行锁）的持久实现，语义保持不变；本模块不提供跨进程保证。

公开接口
========

``Operation`` / ``operation_digest`` / ``request_approval`` /
``pending_approvals`` / ``decide_approval`` / ``consume_approval``。
"""
import hashlib
import json
import re
import secrets
import threading
import time
from dataclasses import dataclass

from . import execution_policy, store

APPROVAL_TTL_SECONDS = 300.0
MAX_PENDING_PER_SESSION = 8
MAX_PENDING_TOTAL = 128
MAX_FILES = 1000

_ACTIONS = ("push", "pull", "restore", "remote")
_MAX_PATH_BYTES = 1024
_MAX_COMPONENT_BYTES = 255
_MAX_URL_BYTES = 2048
_MAX_BRANCH_BYTES = 255
_MAX_SESSION_BYTES = 128

_APPROVAL_ID_RE = re.compile(r"^[0-9a-f]{32}$")
_COMMIT_RE = re.compile(r"^(?:[0-9a-f]{40}|[0-9a-f]{64})$")
_HEX64_RE = re.compile(r"^[0-9a-f]{64}$")
_BRANCH_PART_RE = re.compile(r"^[A-Za-z0-9._-]+$")
_DNS_LABEL_RE = re.compile(r"^[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?$")
_URL_PART_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*$")


class OperationError(ValueError):
    """Operation / 摘要参数不合规：在进入状态机之前拒绝。"""


class ApprovalDenied(ValueError):
    """身份、会话、策略或状态不允许这次审批动作；调用方必须按拒绝处理。"""


# ---------------- Operation 校验 ----------------


def _has_control(text):
    return any(ord(char) < 0x20 or ord(char) == 0x7F or 0x80 <= ord(char) <= 0x9F
               for char in text)


def _validate_rel_path(value, label):
    """项目路径 / 文件名：相对、干净、无控制字符、不能指向 Git 元数据。"""
    if not isinstance(value, str):
        raise OperationError(f"{label} 必须是字符串")
    if not value or value != value.strip():
        raise OperationError(f"{label} 不能为空或带首尾空白")
    if len(value.encode("utf-8")) > _MAX_PATH_BYTES:
        raise OperationError(f"{label} 过长")
    if "\x00" in value or "\\" in value or ":" in value or "~" in value:
        raise OperationError(f"{label} 含备用分隔符 / 盘符 / 家目录写法")
    if value.startswith("/"):
        raise OperationError(f"{label} 必须是相对路径")
    if _has_control(value):
        raise OperationError(f"{label} 含控制字符")
    for part in value.split("/"):
        if part in ("", ".", ".."):
            raise OperationError(f"{label} 含空目录 / . / .. 段")
        if part != part.strip():
            raise OperationError(f"{label} 目录段不能带首尾空白")
        if part.startswith("-"):
            raise OperationError(f"{label} 目录段不能以 - 开头")
        if part.casefold() == ".git":
            raise OperationError(f"{label} 不能指向 Git 元数据")
        if len(part.encode("utf-8")) > _MAX_COMPONENT_BYTES:
            raise OperationError(f"{label} 目录段过长")


def _normalize_files(files):
    if isinstance(files, (str, bytes)) or not isinstance(files, (list, tuple)):
        raise OperationError("files 必须是文件路径列表")
    if len(files) > MAX_FILES:
        raise OperationError("files 数量过多")
    names = []
    for name in files:
        _validate_rel_path(name, "files 里的文件名")
        if name in names:
            raise OperationError("files 不能重复")
        names.append(name)
    return tuple(sorted(names))


def _validate_branch(branch):
    if not isinstance(branch, str):
        raise OperationError("branch 必须是字符串")
    if not branch or branch != branch.strip():
        raise OperationError("branch 不能为空或带首尾空白")
    if len(branch.encode("utf-8")) > _MAX_BRANCH_BYTES:
        raise OperationError("branch 过长")
    if _has_control(branch):
        raise OperationError("branch 含控制字符")
    if branch.casefold() == "head" or branch.casefold().startswith("refs/"):
        raise OperationError("branch 不能是 HEAD 或 full ref")
    if ".." in branch or "@" in branch:
        raise OperationError("branch 不能含 .. 或 @")
    if branch.startswith(("/", ".", "-")) or branch.endswith("/"):
        raise OperationError("branch 不能以 / . - 开头或以 / 结尾")
    for part in branch.split("/"):
        if part in ("", ".", ".."):
            raise OperationError("branch 含空段 / . / ..")
        if not _BRANCH_PART_RE.fullmatch(part):
            raise OperationError("branch 只允许字母、数字、. _ - /")
        if part.startswith((".", "-")):
            raise OperationError("branch 目录段不能以 . 或 - 开头")
        if part.endswith(".") or part.endswith(".lock"):
            raise OperationError("branch 目录段不能以 . 或 .lock 结尾")


def _validate_commit(value, label):
    if not isinstance(value, str) or not _COMMIT_RE.fullmatch(value):
        raise OperationError(f"{label} 必须是 40/64 位小写十六进制提交号")


def _validate_worktree_digest(value):
    if not isinstance(value, str) or not _HEX64_RE.fullmatch(value):
        raise OperationError("worktree_digest 必须是 64 位小写十六进制")


def _validate_remote_url(value):
    """只接受公开、无凭据、无歧义的 HTTPS 远端，返回小写主机名。"""
    if not isinstance(value, str) or not value or value != value.strip():
        raise OperationError("remote 必须是非空的 HTTPS 地址")
    if len(value.encode("utf-8")) > _MAX_URL_BYTES:
        raise OperationError("remote 地址过长")
    if _has_control(value) or " " in value:
        raise OperationError("remote 地址含空白或控制字符")
    if not value.startswith("https://"):
        raise OperationError("remote 必须是 https:// 地址")
    for token in ("\\", "%", "?", "#", "@"):
        if token in value:
            raise OperationError("remote 含凭据 / 编码 / query / fragment / 备用分隔符")
    rest = value[len("https://"):]
    parts = rest.split("/")
    if len(parts) != 3:
        raise OperationError("remote 必须是 host/owner/repo 三段")
    host, owner, repo = parts
    if not host or not owner or not repo:
        raise OperationError("remote 的 host / owner / repo 不能为空")
    if host != host.lower():
        raise OperationError("remote 主机名必须小写")
    labels = host.split(".")
    if len(labels) < 2:
        raise OperationError("remote 要写完整域名")
    if not all(_DNS_LABEL_RE.fullmatch(label) for label in labels):
        raise OperationError("remote 主机名含非法字符或端口")
    if all(label.isdigit() for label in labels):
        raise OperationError("remote 不接受 IP 地址")
    if repo.endswith(".git"):
        repo = repo[:-4]
        if repo.endswith(".git") or not repo:
            raise OperationError("remote 仓库名多层 .git 后缀")
    for part in (owner, repo):
        if not _URL_PART_RE.fullmatch(part):
            raise OperationError("remote 只允许字母、数字、. _ -")
        if ".." in part or part.endswith("."):
            raise OperationError("remote 的 owner/repo 有歧义")
    return host


def _validate_operation(operation):
    action = operation.action
    if not isinstance(action, str) or action not in _ACTIONS:
        raise OperationError("不支持的操作：%r" % (action,))
    _validate_rel_path(operation.path, "path")

    files = operation.files
    if not isinstance(files, tuple):
        raise OperationError("files 必须是元组")
    for name in files:
        _validate_rel_path(name, "files 里的文件名")

    if action == "remote":
        _validate_remote_url(operation.remote)
        for label, value in (
            ("branch", operation.branch),
            ("head", operation.head),
            ("target", operation.target),
            ("worktree_digest", operation.worktree_digest),
        ):
            if value is not None:
                raise OperationError(f"remote 设置不接受 {label}")
        if files:
            raise OperationError("remote 设置不接受 files")
        return

    if action == "restore":
        if operation.remote is not None:
            raise OperationError("restore 不接受 remote")
        if operation.branch is not None:
            raise OperationError("restore 不接受 branch")
    else:
        _validate_remote_url(operation.remote)
        _validate_branch(operation.branch)
    _validate_commit(operation.head, "head")
    _validate_commit(operation.target, "target")
    _validate_worktree_digest(operation.worktree_digest)
    if action == "restore" and not files:
        raise OperationError("restore 必须列出被覆盖的文件")


@dataclass(frozen=True)
class Operation:
    """服务端构造、模型不可声明的冻结 Git 操作（八字段，无凭据）。"""

    action: str
    path: str
    remote: "str | None" = None
    branch: "str | None" = None
    head: "str | None" = None
    target: "str | None" = None
    worktree_digest: "str | None" = None
    files: "tuple[str, ...]" = ()

    def __post_init__(self):
        object.__setattr__(self, "files", _normalize_files(self.files))
        _validate_operation(self)


def operation_digest(operation):
    """八字段规范化 JSON 的 sha256；稳定、无凭据、不含 owner/session。"""
    if not isinstance(operation, Operation):
        raise OperationError("operation 必须是服务端构造的 Operation")
    _validate_operation(operation)
    payload = {
        "action": operation.action,
        "path": operation.path,
        "remote": operation.remote,
        "branch": operation.branch,
        "head": operation.head,
        "target": operation.target,
        "worktree_digest": operation.worktree_digest,
        "files": list(operation.files),
    }
    raw = json.dumps(
        payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


# ---------------- 内存状态 ----------------


@dataclass
class _Entry:
    approval_id: str
    owner: int
    session: str
    operation: Operation
    digest: str
    created: float
    expires: float
    status: str = "pending"


_entries = {}
_lock = threading.Lock()


def _monotonic():
    """唯一的时间来源（测试与未来替换都从这里进）；不用墙钟。"""
    return time.monotonic()


def _validate_owner(owner):
    if isinstance(owner, bool) or not isinstance(owner, int) or owner <= 0:
        raise ApprovalDenied("缺少有效的服务端账号身份")


def _valid_session_id(session):
    return (
        isinstance(session, str)
        and bool(session)
        and session == session.strip()
        and len(session.encode("utf-8")) <= _MAX_SESSION_BYTES
        and not _has_control(session)
    )


def _session_owned(owner, session):
    """真实会话归属：必须能按 (owner, session) 在账号库会话表里查到。"""
    if not _valid_session_id(session):
        return False
    try:
        return store.get(owner, session) is not None
    except Exception:                      # noqa: BLE001
        return False


def _authorize(owner, session, operation):
    """现查身份、会话所有权与当前策略；任何异常都拒绝而不是放行。"""
    _validate_owner(owner)
    if not _session_owned(owner, session):
        raise ApprovalDenied("会话不存在或不属于当前账号")
    try:
        policy = execution_policy.resolve_policy(owner)
    except execution_policy.PolicyDenied as exc:
        raise ApprovalDenied("当前账号不允许执行 Git 操作") from exc
    except Exception as exc:               # noqa: BLE001
        raise ApprovalDenied("执行策略读取失败") from exc
    if not policy.git_local:
        raise ApprovalDenied("当前策略不允许本地 Git")
    if operation.action in ("push", "pull", "remote"):
        if policy.network == "off":
            raise ApprovalDenied("当前策略未开放网络")
        host = _validate_remote_url(operation.remote)
        if host not in policy.allowed_hosts:
            raise ApprovalDenied("目标远端不在当前允许访问的域名内")
    if operation.action == "push" and not (policy.is_admin and policy.git_remote_write):
        raise ApprovalDenied("写远端需要管理员当前拥有远端写权限")
    return policy


def _purge(now):
    """调用方必须持有 _lock；过期即删，绝不延长。"""
    expired = [key for key, entry in _entries.items() if now >= entry.expires]
    for key in expired:
        _entries.pop(key, None)


def _summary(entry, now):
    """给 Web / 调用方看的公开摘要：只有操作事实与剩余有效期，无凭据。"""
    operation = entry.operation
    return {
        "approval_id": entry.approval_id,
        "operation_digest": entry.digest,
        "status": entry.status,
        "action": operation.action,
        "path": operation.path,
        "remote": operation.remote,
        "branch": operation.branch,
        "head": operation.head,
        "target": operation.target,
        "worktree_digest": operation.worktree_digest,
        "files": list(operation.files),
        "expires_in": max(0, int(round(entry.expires - now))),
    }


# ---------------- 对外接口 ----------------


def request_approval(owner, session, operation):
    """为一次具体操作申请待确认审批，返回公开摘要（供 Web 展示）。

    只接受服务端构造的 Operation；重复请求同一会话同一摘要复用原记录。审批刚创建
    时一定是 pending，没有「默认同意」路径。
    """
    if not isinstance(operation, Operation):
        raise OperationError("operation 必须是服务端构造的 Operation")
    digest = operation_digest(operation)
    _authorize(owner, session, operation)
    now = _monotonic()
    with _lock:
        _purge(now)
        for entry in _entries.values():
            if (entry.owner == owner and entry.session == session
                    and entry.digest == digest
                    and entry.status in ("pending", "approved")):
                return _summary(entry, now)
        mine = sum(1 for entry in _entries.values()
                   if entry.owner == owner and entry.session == session)
        if mine >= MAX_PENDING_PER_SESSION:
            raise ApprovalDenied("当前会话待确认的审批过多，请先处理")
        if len(_entries) >= MAX_PENDING_TOTAL:
            raise ApprovalDenied("审批队列已满，请稍后再试")
        entry = _Entry(
            approval_id=secrets.token_hex(16),
            owner=owner,
            session=session,
            operation=operation,
            digest=digest,
            created=now,
            expires=now + APPROVAL_TTL_SECONDS,
        )
        _entries[entry.approval_id] = entry
        return _summary(entry, now)


def pending_approvals(owner, session):
    """列当前账号当前会话里仍待用户确认的审批（按创建顺序）。"""
    _validate_owner(owner)
    if not _valid_session_id(session):
        raise ApprovalDenied("会话标识不合法")
    if not _session_owned(owner, session):
        raise ApprovalDenied("会话不存在或不属于当前账号")
    now = _monotonic()
    with _lock:
        _purge(now)
        entries = [
            entry for entry in _entries.values()
            if entry.owner == owner and entry.session == session
            and entry.status == "pending"
        ]
        entries.sort(key=lambda entry: entry.created)
        return [_summary(entry, now) for entry in entries]


def decide_approval(owner, session, approval_id, approved):
    """用户在未来受鉴权 Web 里的明确确认；模型侧绝不可调用或传参。

    只处理属于 (owner, session) 的 pending 记录；批准前再次现查会话与策略，任何失效
    都拒绝并作废该记录。返回处理后的公开摘要（approved / rejected）。
    """
    _validate_owner(owner)
    if not isinstance(approval_id, str) or not _APPROVAL_ID_RE.fullmatch(approval_id):
        raise ApprovalDenied("审批编号不合法")
    if not isinstance(approved, bool):
        raise ApprovalDenied("approved 必须是布尔值")
    now = _monotonic()
    with _lock:
        _purge(now)
        entry = _entries.get(approval_id)
        if entry is None or entry.owner != owner or entry.session != session:
            raise ApprovalDenied("审批不存在或不属于当前账号会话")
        if entry.status != "pending":
            raise ApprovalDenied("审批已处理或已失效")
        try:
            _authorize(owner, session, entry.operation)
        except ApprovalDenied:
            del _entries[approval_id]
            raise
        entry.status = "approved" if approved else "rejected"
        summary = _summary(entry, now)
        if not approved:
            del _entries[approval_id]
        return summary


def consume_approval(owner, session, operation_digest):
    """一次性消费：全部绑定相符且已显式同意才返回 True，任何异常都失败。

    由 git 运行时在**重新执行同一操作**前调用；成功后该审批立即删除。失败（未批准、
    过期、重放、跨账号/会话、目标或内容变化、降权、撤权、断网、会话删除、查库异常）
    一律返回 False。
    """
    try:
        if isinstance(owner, bool) or not isinstance(owner, int) or owner <= 0:
            return False
        if not _valid_session_id(session):
            return False
        if not isinstance(operation_digest, str):
            return False
        if not _HEX64_RE.fullmatch(operation_digest):
            return False
        now = _monotonic()
        with _lock:
            _purge(now)
            for key, entry in list(_entries.items()):
                if not (
                    entry.owner == owner
                    and entry.session == session
                    and entry.digest == operation_digest
                    and entry.status == "approved"
                ):
                    continue
                try:
                    _authorize(owner, session, entry.operation)
                except ApprovalDenied:
                    del _entries[key]
                    return False
                del _entries[key]
                return True
            return False
    except Exception:                      # noqa: BLE001
        return False


__all__ = [
    "APPROVAL_TTL_SECONDS",
    "ApprovalDenied",
    "MAX_PENDING_PER_SESSION",
    "MAX_PENDING_TOTAL",
    "Operation",
    "OperationError",
    "consume_approval",
    "decide_approval",
    "operation_digest",
    "pending_approvals",
    "request_approval",
]
