"""隔离 Git 远端步骤的服务端 smart HTTP 中继（独立模块，不执行任何 Git）。

部署位置与边界
==============

沙箱里 Git 只认固定本地 URL ``http://127.0.0.1:18080/repo.git``；桥脚本（另由
受信启动器部署）把该回环 TCP 上的原始 HTTP 收发转给本任务专属的 AF_UNIX socket。
本模块在宿主侧接那个 socket，做**受控转发**：

- 不执行 Git、不碰工作区、不挂载远端；
- 不读真实凭据目录之外的任何东西，凭据只在宿主内构造成 HTTPS ``Authorization``，
  不进入模型、任务、请求或日志；
- 目标只允许 github.com / gitee.com 上规范 ``owner/repo.git``；
- 每次请求都用可信闭包现查 ``execution_policy`` 的策略（入口一次、转发前再复核，
  长连接期间周期复查），再经 ``egress`` 固定 IP、校验证书后转发；
- 只转发 Git smart HTTP 的固定几条请求，其余一律拒绝（不回落直连）。

协议口径
========

只接受 ``Host: 127.0.0.1:18080``，以及::

    GET  /repo.git/info/refs?service=git-upload-pack | git-receive-pack
    POST /repo.git/git-upload-pack   Content-Type: application/x-git-upload-pack-request
    POST /repo.git/git-receive-pack  Content-Type: application/x-git-receive-pack-request

并严格拒绝绝对 URL、重定向、歧义请求 / 重复头、客户端自带的 auth、chunked 请求
（调用方配置 ``postBuffer`` 与 ``http.version HTTP/1.1``）和方法旁路。上游响应只
接受 200 与 Git 对应的 advertisement / result MIME，错误正文绝不转发；响应正文
按分片流式读取，每片先在共享字节额度里预扣再累积，并发请求不能一起越过上限。
每个连接有 30 秒绝对上限，取消会切断所有在途连接并回收工作线程。

凭据与写远端
============

``git-receive-pack`` 的 POST 必须同时满足：调用方显式给出 ``approved_update=
(old_oid, new_oid, branch)``（外层已消费真实用户审批）、当前策略是管理员且
``git_remote_write``、宿主存在对应仓库的凭据文件、请求正文 pkt-line 恰好一条
匹配 ref/oid 的更新且不是删除；每个 ``GitBroker`` 实例只允许一次推送。未拿到
写权限时只可以读 advertisement。

凭据只认显式环境 ``TAFFY_GIT_CREDENTIAL_DIR``（宿主机私有绝对目录）。文件名为
``f"{owner}-{sha256(规范URL)}"``，必须是 root 持有、模式 0600 的普通文件（拒绝
链接），内容单行 ``user:secret``。**默认 ``approved_read=False``，只做公开分支
发现**：任何匿名 lookup / 未批准的 receive 广告都不会打开凭据文件、也不会附带
``Authorization``；只有受信调用方在消费真实 fetch 审批后显式传 ``approved_read=
True`` 才使用凭据（现阶段不为私有分支发现提供绕过）。
``approved_update`` 非 None 的 receive-pack（已批准的推送）允许使用凭据；推送未
配置凭据一律安全拒绝。

接口契约（``tests/test_git_broker.py`` 验收）::

    canonical_remote(remote) -> str
    credential_path(directory, owner, remote) -> str
    GitBroker(socket_path, uid, owner, remote, *, service="git-upload-pack",
              approved_update=None, approved_read=False,
              policy_provider=..., authorizer=..., connector=..., tls_factory=...,
              credential_dir=None, connection_lifetime=30.0, policy_refresh=1.0, ...)
"""
import base64
import hashlib
import logging
import os
import re
import socket
import ssl
import stat
import threading
import time

from . import egress, execution_policy

logger = logging.getLogger(__name__)

LOCAL_HOST = "127.0.0.1:18080"
LOCAL_REPO_PATH = "/repo.git"
LOCAL_URL = "http://127.0.0.1:18080/repo.git"
SERVICES = ("git-upload-pack", "git-receive-pack")
CREDENTIAL_ENV = "TAFFY_GIT_CREDENTIAL_DIR"
UPSTREAM_HOSTS = ("github.com", "gitee.com")

MAX_HEADER_BYTES = 8192
MAX_HEADER_LINES = 40
MAX_BODY_BYTES = 64 * 1024 * 1024
MAX_RESPONSE_BYTES = 64 * 1024 * 1024
MAX_TOTAL_BYTES = 100 * 1024 * 1024
MAX_RESPONSE_HEADER_BYTES = 16384
MAX_CHUNK_LINE_BYTES = 1024
MAX_CONNECTIONS = 3
MAX_CREDENTIAL_BYTES = 4096
CHUNK_BYTES = 65536

HEADER_TIMEOUT = 5.0
IO_TIMEOUT = 60.0
CONNECT_TIMEOUT = 10.0
CONNECTION_LIFETIME = 30.0
POLICY_REFRESH_SECONDS = 1.0

USER_AGENT = "taffy-git-broker/1"

_ALLOWED_CLIENT_HEADERS = frozenset({
    "host", "accept", "user-agent", "pragma", "accept-encoding",
    "git-protocol", "content-type", "content-length", "expect", "connection",
})
_AUTH_HEADERS = frozenset({"authorization", "proxy-authorization"})
_HEADER_NAME_RE = re.compile(r"^[!#$%&'*+.^_`|~0-9A-Za-z-]+$")
_PKT_SIZE_RE = re.compile(rb"^[0-9a-f]{4}$")
_HEX_OID_RE = re.compile(r"^(?:[0-9a-f]{40}|[0-9a-f]{64})$")
_URL_PART_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*$")
_BRANCH_PART_RE = re.compile(r"^[A-Za-z0-9._-]+$")
_CAPABILITY_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9=._-]*$")
# 真实 Git 只发 agent=git/<版本号>；不允许把一般带斜杠 token 放宽进来。
_AGENT_CAPABILITY_RE = re.compile(r"^agent=git/[0-9][0-9A-Za-z._-]*$")

_REASONS = {
    400: "Bad Request",
    403: "Forbidden",
    405: "Method Not Allowed",
    413: "Payload Too Large",
    502: "Bad Gateway",
    503: "Service Unavailable",
}


class BrokerError(ValueError):
    """构造参数 / 凭据目录配置不合规：在建立中继之前拒绝。"""


class _Reject(Exception):
    """单次请求的拒绝：只把状态码交回给调用方，不携带任何敏感细节。"""

    __slots__ = ("status",)

    def __init__(self, status):
        super().__init__(status)
        self.status = status


class _Request:
    """校验通过的客户端请求；body 已按 Content-Length 收齐。"""

    __slots__ = ("method", "service", "body", "git_protocol")

    def __init__(self, method, service, body, git_protocol):
        self.method = method
        self.service = service
        self.body = body
        self.git_protocol = git_protocol


# ---------------------------------------------------------------- 规范目标 / 凭据


def _has_control(text):
    for char in text:
        code = ord(char)
        if code < 0x20 or code == 0x7F or 0x80 <= code <= 0x9F:
            return True
    return False


def canonical_remote(remote):
    """只接受 github.com / gitee.com 的规范 ``owner/repo.git``，返回规范 URL。"""
    if not isinstance(remote, str):
        raise BrokerError("远端必须是字符串")
    if not remote or remote != remote.strip():
        raise BrokerError("远端不能为空或带首尾空白")
    if len(remote.encode("utf-8")) > 2048:
        raise BrokerError("远端地址过长")
    if _has_control(remote) or " " in remote:
        raise BrokerError("远端地址含空白或控制字符")
    if not remote.startswith("https://"):
        raise BrokerError("远端必须是 HTTPS 地址")
    for token in ("\\", "%", "?", "#", "@"):
        if token in remote:
            raise BrokerError("远端含凭据 / 编码 / query / fragment / 备用分隔符")
    parts = remote[len("https://"):].split("/")
    if len(parts) != 3:
        raise BrokerError("远端必须是 host/owner/repo 三段")
    host, owner, repo = parts
    if host not in UPSTREAM_HOSTS:
        raise BrokerError("远端只允许 github.com 或 gitee.com")
    if repo.endswith(".git"):
        repo = repo[:-4]
        if repo.endswith(".git") or not repo:
            raise BrokerError("远端仓库名多层 .git 后缀")
    for part in (owner, repo):
        if not part or len(part.encode("utf-8")) > 255:
            raise BrokerError("远端 owner / repo 为空或过长")
        if part.startswith((".", "-")) or part.endswith(".") or ".." in part:
            raise BrokerError("远端 owner / repo 有歧义")
        if _URL_PART_RE.fullmatch(part) is None:
            raise BrokerError("远端 owner / repo 只允许字母、数字、. _ -")
    return "https://%s/%s/%s.git" % (host, owner, repo)


def credential_path(directory, owner, remote):
    """宿主私有目录里按 owner + sha256(规范 URL) 精确索引的凭据文件路径。"""
    if isinstance(owner, bool) or not isinstance(owner, int) or owner <= 0:
        raise BrokerError("owner 不合法")
    url = canonical_remote(remote)
    digest = hashlib.sha256(url.encode("ascii")).hexdigest()
    return os.path.join(os.fspath(directory), "%d-%s" % (owner, digest))


def _validate_branch(branch):
    if not isinstance(branch, str):
        raise BrokerError("branch 必须是字符串")
    if not branch or branch != branch.strip():
        raise BrokerError("branch 不能为空或带首尾空白")
    if len(branch.encode("utf-8")) > 255:
        raise BrokerError("branch 过长")
    if _has_control(branch):
        raise BrokerError("branch 含控制字符")
    lowered = branch.casefold()
    if lowered == "head" or lowered.startswith("refs/"):
        raise BrokerError("branch 不能是 HEAD 或 full ref")
    if ".." in branch or "@" in branch:
        raise BrokerError("branch 不能含 .. 或 @")
    if branch.startswith(("/", ".", "-")) or branch.endswith("/"):
        raise BrokerError("branch 不能以 / . - 开头或以 / 结尾")
    for part in branch.split("/"):
        if part in ("", ".", ".."):
            raise BrokerError("branch 含空段 / . / ..")
        if _BRANCH_PART_RE.fullmatch(part) is None:
            raise BrokerError("branch 只允许字母、数字、. _ - /")
        if part.startswith((".", "-")):
            raise BrokerError("branch 目录段不能以 . 或 - 开头")
        if part.endswith(".") or part.endswith(".lock"):
            raise BrokerError("branch 目录段不能以 . 或 .lock 结尾")


def _validate_approved_update(value):
    if not isinstance(value, tuple) or len(value) != 3:
        raise BrokerError("approved_update 必须是 (old_oid, new_oid, branch) 三元组")
    old_oid, new_oid, branch = value
    for label, oid in (("old_oid", old_oid), ("new_oid", new_oid)):
        if not isinstance(oid, str) or _HEX_OID_RE.fullmatch(oid) is None:
            raise BrokerError("%s 必须是 40/64 位小写十六进制" % label)
    if set(new_oid) == {"0"}:
        raise BrokerError("推送不能是删除")
    _validate_branch(branch)
    return (old_oid, new_oid, branch)


# --------------------------------------------------------------------- 中继本体


class GitBroker:
    """任务专属的 Git smart HTTP 受控中继（宿主侧，无 Git 执行面）。"""

    def __init__(
        self,
        socket_path,
        uid,
        owner,
        remote,
        *,
        service="git-upload-pack",
        approved_update=None,
        approved_read=False,
        policy_provider=None,
        authorizer=None,
        connector=None,
        tls_factory=None,
        credential_dir=None,
        max_connections=MAX_CONNECTIONS,
        max_bytes=MAX_TOTAL_BYTES,
        max_body_bytes=MAX_BODY_BYTES,
        max_response_bytes=MAX_RESPONSE_BYTES,
        header_timeout=HEADER_TIMEOUT,
        io_timeout=IO_TIMEOUT,
        connect_timeout=CONNECT_TIMEOUT,
        connection_lifetime=CONNECTION_LIFETIME,
        policy_refresh=POLICY_REFRESH_SECONDS,
        deadline=None,
    ):
        if isinstance(uid, bool) or not isinstance(uid, int) or uid < 0:
            raise BrokerError("任务 uid 不合法")
        if isinstance(owner, bool) or not isinstance(owner, int) or owner <= 0:
            raise BrokerError("owner 不合法")
        if service not in SERVICES:
            raise BrokerError("只支持 git-upload-pack / git-receive-pack")
        if not isinstance(approved_read, bool):
            raise BrokerError("approved_read 必须是布尔值")
        if service == "git-receive-pack" and approved_read:
            raise BrokerError("approved_read 只用于 fetch，推送凭据由 approved_update 决定")
        url = canonical_remote(remote)
        self.host = url.split("/")[2]
        self.upstream_path = "/" + "/".join(url.split("/")[3:])
        self.remote = url
        self.service = service
        self.uid = uid
        self.owner = owner
        self.approved_read = approved_read
        if service == "git-receive-pack":
            self.approved_update = (
                None if approved_update is None else _validate_approved_update(approved_update))
        else:
            if approved_update is not None:
                raise BrokerError("upload-pack 不接受 approved_update")
            self.approved_update = None

        path = os.fspath(socket_path)
        if not isinstance(path, str) or not path:
            raise BrokerError("socket 路径不合法")
        self.socket_path = path
        if credential_dir is not None:
            credential_dir = os.fspath(credential_dir)
            if not isinstance(credential_dir, str) or not os.path.isabs(credential_dir):
                raise BrokerError("凭据目录必须是宿主机绝对路径")
        else:
            credential_dir = os.environ.get(CREDENTIAL_ENV) or None
            if credential_dir is not None and not os.path.isabs(credential_dir):
                raise BrokerError("凭据目录必须是宿主机绝对路径")
        self.credential_dir = credential_dir

        for name, value, minimum in (
            ("max_connections", max_connections, 1),
            ("max_bytes", max_bytes, 0),
            ("max_body_bytes", max_body_bytes, 0),
            ("max_response_bytes", max_response_bytes, 0),
            ("header_timeout", header_timeout, 0.001),
            ("io_timeout", io_timeout, 0.001),
            ("connect_timeout", connect_timeout, 0.001),
            ("connection_lifetime", connection_lifetime, 0.001),
            ("policy_refresh", policy_refresh, 0.001),
        ):
            if isinstance(value, bool) or not isinstance(value, (int, float)) or value < minimum:
                raise BrokerError("%s 不合法" % name)
        if deadline is not None and (
                isinstance(deadline, bool) or not isinstance(deadline, (int, float))):
            raise BrokerError("deadline 不合法")

        self.max_connections = int(max_connections)
        self.max_bytes = int(max_bytes)
        self.max_body_bytes = int(max_body_bytes)
        self.max_response_bytes = int(max_response_bytes)
        self.header_timeout = float(header_timeout)
        self.io_timeout = float(io_timeout)
        self.connect_timeout = float(connect_timeout)
        self.connection_lifetime = float(connection_lifetime)
        self.policy_refresh = float(policy_refresh)
        self.deadline = None if deadline is None else float(deadline)

        self.policy_provider = (
            execution_policy.resolve_policy if policy_provider is None else policy_provider)
        if not callable(self.policy_provider):
            raise BrokerError("policy_provider 必须是可信闭包")
        self.authorizer = egress.authorize_target if authorizer is None else authorizer
        self.connector = egress.connect_pinned if connector is None else connector
        self.tls_factory = ssl.create_default_context if tls_factory is None else tls_factory
        for name, hook in (("authorizer", self.authorizer), ("connector", self.connector),
                           ("tls_factory", self.tls_factory)):
            if not callable(hook):
                raise BrokerError("%s 必须可调用" % name)

        self._lock = threading.RLock()
        self._stop = threading.Event()
        self._closed = False
        self._started = False
        self._listener = None
        self._owns_socket = False
        self._accept_thread = None
        self._threads = set()
        self._workers = 0
        self._sockets = set()
        self._bytes_total = 0
        self._push_done = False
        self._push_lock = threading.Lock()

    # -------- 生命周期 --------

    def __enter__(self):
        with self._lock:
            if self._closed:
                raise BrokerError("中继已取消")
            if self._started:
                raise BrokerError("中继已启动")
        self._open_listener()
        thread = threading.Thread(
            target=self._accept_loop, name="git-broker-accept", daemon=True)
        self._accept_thread = thread
        with self._lock:
            self._started = True
        thread.start()
        return self

    def __exit__(self, exc_type, exc, tb):
        self.cancel()
        return False

    def _open_listener(self):
        path = self.socket_path
        try:
            info = os.lstat(path)
        except FileNotFoundError:
            pass
        except OSError as exc:
            raise BrokerError("中继 socket 路径不可用") from exc
        else:
            if stat.S_ISLNK(info.st_mode) or not stat.S_ISSOCK(info.st_mode):
                raise BrokerError("中继 socket 路径已被非 socket 文件占用")
            try:
                os.unlink(path)
            except OSError as exc:
                raise BrokerError("清理旧中继 socket 失败") from exc
        listener = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        try:
            listener.bind(path)
            os.chmod(path, 0o600)
            if self.uid != os.geteuid():
                os.chown(path, self.uid, -1)
            listener.listen(16)
            listener.settimeout(0.2)
        except OSError as exc:
            listener.close()
            try:
                os.unlink(path)
            except OSError:
                pass
            raise BrokerError("创建任务中继 socket 失败") from exc
        self._listener = listener
        self._owns_socket = True

    def cancel(self):
        with self._lock:
            if self._closed:
                return
            self._closed = True
            sockets = list(self._sockets)
            threads = [
                thread for thread in self._threads
                if thread is not threading.current_thread()]
        self._stop.set()
        listener = self._listener
        if listener is not None:
            try:
                listener.close()
            except OSError:
                pass
        for sock in sockets:
            _close_quiet(sock)
        if self._owns_socket:
            self._owns_socket = False
            try:
                os.unlink(self.socket_path)
            except OSError:
                pass
        accept_thread = self._accept_thread
        if accept_thread is not None and accept_thread is not threading.current_thread():
            accept_thread.join(1.0)
        for thread in threads:
            thread.join(0.5)

    @property
    def bytes_total(self):
        with self._lock:
            return self._bytes_total

    # -------- accept / 并发限额 --------

    def _accept_loop(self):
        while not self._stop.is_set():
            if self.deadline is not None and time.monotonic() >= self.deadline:
                self.cancel()
                return
            listener = self._listener
            if listener is None:
                return
            try:
                conn, _addr = listener.accept()
            except socket.timeout:
                continue
            except OSError:
                return
            with self._lock:
                if self._closed:
                    _close_quiet(conn)
                    return
                busy = self._workers >= self.max_connections
                if not busy:
                    self._workers += 1
            if busy:
                self._respond(conn, 503, _REASONS[503])
                _close_quiet(conn)
                continue
            thread = threading.Thread(
                target=self._run_worker, args=(conn,), name="git-broker-conn", daemon=True)
            with self._lock:
                self._threads.add(thread)
            try:
                thread.start()
            except BaseException:
                with self._lock:
                    self._threads.discard(thread)
                    self._workers -= 1
                _close_quiet(conn)
                raise

    def _run_worker(self, conn):
        try:
            self._handle(conn)
        finally:
            with self._lock:
                self._workers -= 1
                self._threads.discard(threading.current_thread())
            _close_quiet(conn)

    # -------- 单个连接 --------

    def _handle(self, conn):
        try:
            try:
                if egress.peer_uid(conn) != self.uid:
                    return
            except OSError:
                return
            with self._lock:
                if self._closed:
                    return
                self._sockets.add(conn)
            deadline = time.monotonic() + self.connection_lifetime
            request = self._read_request(conn, deadline)
            push = request.method == "POST" and request.service == "git-receive-pack"
            policy = self._refresh_policy(push=False)
            credential = self._load_credential() if self._credential_allowed() else None
            if push:
                self._approve_push(request.body, policy, credential)
            policy = self._refresh_policy(push=push)
            payload, media = self._call_upstream(
                request, policy, credential, deadline, push)
            self._respond(conn, 200, "OK", payload, media)
        except _Reject as exc:
            self._respond(conn, exc.status, _REASONS.get(exc.status, "Error"))
        except socket.timeout:
            pass
        except OSError:
            pass
        except Exception:  # pragma: no cover - 保底：任何意外只影响本连接
            logger.debug("git broker connection failed", exc_info=False)
            self._respond(conn, 502, _REASONS[502])
        finally:
            with self._lock:
                self._sockets.discard(conn)

    # -------- 请求解析（严格白名单） --------

    def _read_request(self, conn, deadline):
        data = bytearray()
        marker = -1
        while marker < 0:
            self._check_deadline(deadline)
            self._set_timeout(conn, deadline, self.header_timeout)
            chunk = conn.recv(4096)
            if not chunk:
                raise _Reject(400)
            data.extend(chunk)
            if len(data) > MAX_HEADER_BYTES:
                raise _Reject(400)
            marker = data.find(b"\r\n\r\n")
        head = bytes(data[:marker])
        extra = bytes(data[marker + 4:])
        lines = head.split(b"\r\n")
        if len(lines) - 1 > MAX_HEADER_LINES:
            raise _Reject(400)
        method, target = self._parse_request_line(lines[0])
        headers = self._parse_headers(lines[1:])
        if headers.get("host") != LOCAL_HOST:
            raise _Reject(400)
        service = self._match_target(method, target)
        git_protocol = headers.get("git-protocol")
        if git_protocol is not None and git_protocol != "version=2":
            raise _Reject(400)
        if method == "GET":
            if extra:
                raise _Reject(400)
            for name in ("content-type", "content-length", "transfer-encoding"):
                if name in headers:
                    raise _Reject(400)
            return _Request(method, service, b"", git_protocol)
        if "transfer-encoding" in headers:
            raise _Reject(400)
        expected_media = "application/x-%s-request" % service
        if headers.get("content-type") != expected_media:
            raise _Reject(400)
        raw_length = headers.get("content-length")
        if raw_length is None or not raw_length.isdigit():
            raise _Reject(400)
        length = int(raw_length)
        if length > self.max_body_bytes:
            raise _Reject(413)
        body = bytearray(extra)
        if len(body) > length:
            raise _Reject(400)
        if body:
            self._charge(len(body))
        push = service == "git-receive-pack"
        clock = [time.monotonic()]
        while len(body) < length:
            self._check_deadline(deadline)
            if time.monotonic() - clock[0] >= self.policy_refresh:
                self._refresh_policy(push=push)
                clock[0] = time.monotonic()
            budget = self._remaining_budget()
            if budget <= 0:
                raise _Reject(502)
            want = min(CHUNK_BYTES, length - len(body), budget)
            if want <= 0:
                raise _Reject(413)
            self._set_timeout(conn, deadline, self.io_timeout, refresh=True)
            try:
                chunk = conn.recv(want)
            except socket.timeout:
                continue
            if not chunk:
                raise _Reject(400)
            self._charge(len(chunk))
            body.extend(chunk)
        return _Request(method, service, bytes(body), git_protocol)

    def _parse_request_line(self, raw):
        parts = raw.split(b" ")
        if len(parts) != 3:
            raise _Reject(400)
        method_raw, target_raw, version_raw = parts
        if version_raw != b"HTTP/1.1":
            raise _Reject(400)
        if method_raw not in (b"GET", b"POST"):
            raise _Reject(405)
        try:
            target = target_raw.decode("ascii")
        except UnicodeDecodeError:
            raise _Reject(400) from None
        if not target.startswith("/") or "://" in target or target.startswith("//"):
            raise _Reject(400)
        return method_raw.decode("ascii"), target

    def _parse_headers(self, lines):
        headers = {}
        for line in lines:
            if not line or line[:1] in (b" ", b"\t"):
                raise _Reject(400)
            name_raw, sep, value_raw = line.partition(b":")
            if not sep:
                raise _Reject(400)
            try:
                name = name_raw.decode("ascii").lower()
            except UnicodeDecodeError:
                raise _Reject(400) from None
            if _HEADER_NAME_RE.fullmatch(name) is None:
                raise _Reject(400)
            if name in headers:
                raise _Reject(400)
            value_raw = value_raw.strip(b" \t")
            if any(byte < 0x20 or byte == 0x7F or byte >= 0x80 for byte in value_raw):
                raise _Reject(400)
            if name in _AUTH_HEADERS:
                raise _Reject(403)
            if name not in _ALLOWED_CLIENT_HEADERS:
                raise _Reject(400)
            headers[name] = value_raw.decode("ascii")
        return headers

    def _match_target(self, method, target):
        if method == "GET":
            expected = LOCAL_REPO_PATH + "/info/refs?service=" + self.service
            if target != expected:
                raise _Reject(400)
            return self.service
        expected = LOCAL_REPO_PATH + "/" + self.service
        if target != expected:
            raise _Reject(400)
        return self.service

    # -------- 策略 / 凭据 --------

    def _current_policy(self):
        try:
            return self.policy_provider(self.owner)
        except Exception:  # noqa: BLE001 - 身份 / 策略查询失败一律拒绝
            raise _Reject(403) from None

    def _check_policy(self, policy):
        try:
            git_local = policy.git_local
            network = policy.network
            allowed = policy.allowed_hosts
        except AttributeError:
            raise _Reject(403) from None
        if git_local is not True:
            raise _Reject(403)
        if network not in ("basic", "extended"):
            raise _Reject(403)
        if not isinstance(allowed, (tuple, list)):
            raise _Reject(403)
        if self.host not in allowed:
            raise _Reject(403)

    def _refresh_policy(self, *, push):
        """现查策略并复核；push 时连管理员写远端权限一起复核。"""
        policy = self._current_policy()
        self._check_policy(policy)
        if push:
            if getattr(policy, "is_admin", False) is not True:
                raise _Reject(403)
            if getattr(policy, "git_remote_write", False) is not True:
                raise _Reject(403)
        return policy

    def _credential_allowed(self):
        """默认匿名公开只读；只有已批准 fetch / 已批准推送才允许使用凭据。"""
        if self.approved_read:
            return True
        return self.service == "git-receive-pack" and self.approved_update is not None

    def _load_credential(self):
        directory = self.credential_dir
        if not directory:
            return None
        try:
            info = os.lstat(directory)
        except FileNotFoundError:
            return None
        except OSError:
            raise _Reject(403) from None
        if stat.S_ISLNK(info.st_mode) or not stat.S_ISDIR(info.st_mode):
            raise _Reject(403)
        path = credential_path(directory, self.owner, self.remote)
        try:
            file_info = os.lstat(path)
        except FileNotFoundError:
            return None
        except OSError:
            raise _Reject(403) from None
        if stat.S_ISLNK(file_info.st_mode) or not stat.S_ISREG(file_info.st_mode):
            raise _Reject(403)
        if stat.S_IMODE(file_info.st_mode) != 0o600:
            raise _Reject(403)
        expected_uid = 0 if os.geteuid() == 0 else os.geteuid()
        if file_info.st_uid != expected_uid:
            raise _Reject(403)
        if not 0 < file_info.st_size <= MAX_CREDENTIAL_BYTES:
            raise _Reject(403)
        flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_CLOEXEC", 0)
        try:
            fd = os.open(path, flags)
        except OSError:
            raise _Reject(403) from None
        try:
            opened = os.fstat(fd)
            if (opened.st_dev, opened.st_ino) != (file_info.st_dev, file_info.st_ino):
                raise _Reject(403)
            raw = os.read(fd, MAX_CREDENTIAL_BYTES + 1)
        finally:
            os.close(fd)
        return self._basic_authorization(raw)

    def _basic_authorization(self, raw):
        if len(raw) > MAX_CREDENTIAL_BYTES:
            raise _Reject(403)
        if raw.endswith(b"\r\n"):
            raw = raw[:-2]
        elif raw.endswith(b"\n"):
            raw = raw[:-1]
        if b"\n" in raw or b"\r" in raw or b"\0" in raw:
            raise _Reject(403)
        try:
            text = raw.decode("utf-8")
        except UnicodeDecodeError:
            raise _Reject(403) from None
        if _has_control(text):
            raise _Reject(403)
        user, sep, secret = text.partition(":")
        if not sep or not user or not secret:
            raise _Reject(403)
        token = base64.b64encode(text.encode("utf-8")).decode("ascii")
        return "Basic " + token

    # -------- 推送审批校验 --------

    def _approve_push(self, body, policy, credential):
        if self.approved_update is None:
            raise _Reject(403)
        if credential is None:
            raise _Reject(403)
        if getattr(policy, "is_admin", False) is not True:
            raise _Reject(403)
        if getattr(policy, "git_remote_write", False) is not True:
            raise _Reject(403)
        if not self._push_body_matches(body):
            raise _Reject(403)
        with self._push_lock:
            if self._push_done:
                raise _Reject(403)
            self._push_done = True

    def _push_body_matches(self, body):
        command = _first_pktline(body)
        if command is None:
            return False
        command_part, sep, capabilities = command.partition(b"\0")
        if sep and b"\0" in capabilities:
            return False
        tokens = command_part.split(b" ")
        if len(tokens) != 3:
            return False
        try:
            old_oid, new_oid, ref = (token.decode("ascii") for token in tokens)
        except UnicodeDecodeError:
            return False
        if _HEX_OID_RE.fullmatch(old_oid) is None or _HEX_OID_RE.fullmatch(new_oid) is None:
            return False
        if set(new_oid) == {"0"}:
            return False
        approved_old, approved_new, branch = self.approved_update
        if old_oid != approved_old or new_oid != approved_new:
            return False
        if ref != "refs/heads/" + branch:
            return False
        if capabilities:
            try:
                text = capabilities.decode("ascii")
            except UnicodeDecodeError:
                return False
            # 标准 Git 在 NUL 后先放一个空格再接空格分隔的 capabilities；
            # 只允许这一个可选前导空格，其余空白滥用仍拒绝。
            if text.startswith(" "):
                text = text[1:]
            if not text or text.startswith(" "):
                return False
            for capability in text.split(" "):
                if not capability:
                    return False
                if (_CAPABILITY_RE.fullmatch(capability) is None
                        and _AGENT_CAPABILITY_RE.fullmatch(capability) is None):
                    return False
        return True

    # -------- 额度 / 超时 --------

    def _charge(self, count):
        """共享字节额度：先原子检查再计数，并发请求不能一起越过上限。"""
        if count <= 0:
            return
        with self._lock:
            if self._bytes_total + count > self.max_bytes:
                raise _Reject(502)
            self._bytes_total += count

    def _remaining_budget(self):
        with self._lock:
            return self.max_bytes - self._bytes_total

    def _check_deadline(self, deadline):
        if time.monotonic() >= deadline:
            raise _Reject(502)

    def _set_timeout(self, sock, deadline, cap, refresh=False):
        remaining = max(0.001, deadline - time.monotonic())
        timeout = min(cap, remaining)
        if refresh:
            timeout = min(timeout, self.policy_refresh)
        try:
            sock.settimeout(max(0.001, timeout))
        except OSError:
            raise _Reject(502) from None

    def _recv_chunk(self, sock, deadline, push, clock, cap):
        """按共享额度和周期策略复查读取一个分片；超时返回 None 让调用方重试。"""
        while True:
            self._check_deadline(deadline)
            if time.monotonic() - clock[0] >= self.policy_refresh:
                self._refresh_policy(push=push)
                clock[0] = time.monotonic()
            budget = self._remaining_budget()
            if budget <= 0:
                raise _Reject(502)
            want = min(CHUNK_BYTES, cap, budget)
            if want <= 0:
                raise _Reject(413)
            self._set_timeout(sock, deadline, self.io_timeout, refresh=True)
            try:
                return sock.recv(want)
            except socket.timeout:
                continue

    # -------- 上游转发 --------

    def _call_upstream(self, request, policy, credential, deadline, push):
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise _Reject(502)
        try:
            endpoint = self.authorizer(self.host, 443, policy)
        except egress.EgressDenied:
            raise _Reject(403) from None
        except Exception:  # noqa: BLE001 - 解析 / 授权失败按网关错误拒绝
            raise _Reject(502) from None
        try:
            raw = self.connector(endpoint, max(0.001, min(self.connect_timeout, remaining)))
        except OSError:
            raise _Reject(502) from None
        tls_sock = None
        try:
            with self._lock:
                if self._closed:
                    raise _Reject(502)
                self._sockets.add(raw)
            raw.settimeout(max(0.001, min(self.io_timeout, remaining)))
            context = self.tls_factory()
            tls_sock = context.wrap_socket(raw, server_hostname=self.host)
            with self._lock:
                if self._closed:
                    raise _Reject(502)
                self._sockets.add(tls_sock)
            self._send_upstream_request(tls_sock, request, credential, deadline)
            return self._read_upstream_response(
                tls_sock, request, deadline, push, [time.monotonic()])
        except _Reject:
            raise
        except (ssl.SSLError, OSError, ValueError):
            raise _Reject(502) from None
        except Exception:  # noqa: BLE001 - 任何意外都不外泄细节
            raise _Reject(502) from None
        finally:
            with self._lock:
                for sock in (raw, tls_sock):
                    if sock is not None:
                        self._sockets.discard(sock)
            for sock in (tls_sock, raw):
                if sock is not None:
                    _close_quiet(sock)

    def _send_upstream_request(self, tls_sock, request, credential, deadline):
        headers = self._upstream_headers(request, credential)
        path = (
            self.upstream_path + "/info/refs?service=" + self.service
            if request.method == "GET"
            else self.upstream_path + "/" + self.service
        )
        lines = ["%s %s HTTP/1.1" % (request.method, path)]
        lines.extend("%s: %s" % (name, value) for name, value in headers.items())
        head = ("\r\n".join(lines) + "\r\n\r\n").encode("ascii")
        payload = head if request.method == "GET" else head + request.body
        self._set_timeout(tls_sock, deadline, self.io_timeout)
        tls_sock.sendall(payload)

    def _upstream_headers(self, request, credential):
        headers = {
            "Host": self.host,
            "User-Agent": USER_AGENT,
            "Accept": "*/*",
            "Accept-Encoding": "identity",
        }
        if request.method == "POST":
            headers["Content-Type"] = "application/x-%s-request" % self.service
            headers["Content-Length"] = str(len(request.body))
        if request.git_protocol is not None:
            headers["Git-Protocol"] = request.git_protocol
        if credential is not None:
            headers["Authorization"] = credential
        return headers

    # -------- 上游响应（分片读取 + 周期复查） --------

    def _read_upstream_response(self, tls_sock, request, deadline, push, clock):
        buffer = bytearray()
        marker = -1
        while marker < 0:
            self._check_deadline(deadline)
            if time.monotonic() - clock[0] >= self.policy_refresh:
                self._refresh_policy(push=push)
                clock[0] = time.monotonic()
            self._set_timeout(tls_sock, deadline, self.io_timeout, refresh=True)
            try:
                chunk = tls_sock.recv(4096)
            except socket.timeout:
                continue
            if not chunk:
                raise _Reject(502)
            buffer.extend(chunk)
            if len(buffer) > MAX_RESPONSE_HEADER_BYTES:
                raise _Reject(502)
            marker = buffer.find(b"\r\n\r\n")
        head = bytes(buffer[:marker])
        initial = bytes(buffer[marker + 4:])
        headers = self._parse_upstream_head(head)
        expected_media = "application/x-%s-%s" % (
            self.service,
            "advertisement" if request.method == "GET" else "result")
        content_type = headers.get("content-type", "").split(";")[0].strip().lower()
        if content_type != expected_media:
            raise _Reject(502)
        payload = bytearray()
        transfer = headers.get("transfer-encoding")
        if transfer is not None:
            if transfer.strip().lower() != "chunked":
                raise _Reject(502)
            self._read_chunked_body(
                tls_sock, initial, payload, deadline, push, clock)
        elif "content-length" in headers:
            raw_length = headers["content-length"]
            if not raw_length.isdigit():
                raise _Reject(502)
            length = int(raw_length)
            if length > self.max_response_bytes:
                raise _Reject(502)
            self._read_fixed_body(
                tls_sock, initial, length, payload, deadline, push, clock)
        else:
            self._read_until_eof(tls_sock, initial, payload, deadline, push, clock)
        return bytes(payload), expected_media

    def _parse_upstream_head(self, head):
        lines = head.split(b"\r\n")
        if not lines:
            raise _Reject(502)
        parts = lines[0].split(b" ")
        if len(parts) < 2 or parts[0] not in (b"HTTP/1.1", b"HTTP/1.0"):
            raise _Reject(502)
        try:
            status = int(parts[1])
        except ValueError:
            raise _Reject(502) from None
        if status != 200:
            raise _Reject(502)
        headers = {}
        for line in lines[1:]:
            name_raw, sep, value_raw = line.partition(b":")
            if not sep:
                raise _Reject(502)
            try:
                name = name_raw.strip().lower().decode("ascii")
                value = value_raw.strip().decode("ascii")
            except UnicodeDecodeError:
                raise _Reject(502) from None
            if not name or any(ord(char) < 0x20 for char in value):
                raise _Reject(502)
            if name in ("content-length", "transfer-encoding", "content-type"):
                if name in headers:
                    raise _Reject(502)
            headers.setdefault(name, value)
        return headers

    def _append_payload(self, payload, piece):
        if len(payload) + len(piece) > self.max_response_bytes:
            raise _Reject(502)
        self._charge(len(piece))
        payload.extend(piece)

    def _read_fixed_body(self, sock, initial, length, payload, deadline, push, clock):
        pending = bytearray(initial)
        remaining = length
        while remaining > 0:
            if pending:
                take = min(len(pending), remaining, CHUNK_BYTES)
                piece = bytes(pending[:take])
                del pending[:take]
            else:
                piece = self._recv_chunk(sock, deadline, push, clock, remaining)
                if not piece:
                    raise _Reject(502)
            self._append_payload(payload, piece)
            remaining -= len(piece)

    def _read_until_eof(self, sock, initial, payload, deadline, push, clock):
        pending = bytearray(initial)
        while True:
            if pending:
                take = min(len(pending), CHUNK_BYTES)
                piece = bytes(pending[:take])
                del pending[:take]
            else:
                piece = self._recv_chunk(sock, deadline, push, clock, CHUNK_BYTES)
                if not piece:
                    return
            self._append_payload(payload, piece)

    def _read_chunked_body(self, sock, initial, payload, deadline, push, clock):
        pending = bytearray(initial)

        def read_line():
            while True:
                index = pending.find(b"\r\n")
                if index >= 0:
                    line = bytes(pending[:index])
                    del pending[:index + 2]
                    return line
                if len(pending) > MAX_CHUNK_LINE_BYTES:
                    raise _Reject(502)
                piece = self._recv_chunk(
                    sock, deadline, push, clock, MAX_CHUNK_LINE_BYTES)
                if not piece:
                    raise _Reject(502)
                pending.extend(piece)

        while True:
            line = read_line()
            size_text = line.split(b";")[0].strip()
            try:
                size = int(size_text, 16)
            except ValueError:
                raise _Reject(502) from None
            if size < 0 or size > self.max_response_bytes:
                raise _Reject(502)
            if size == 0:
                while True:
                    trailer = read_line()
                    if not trailer:
                        return
            remaining = size
            while remaining > 0:
                if pending:
                    take = min(len(pending), remaining, CHUNK_BYTES)
                    piece = bytes(pending[:take])
                    del pending[:take]
                else:
                    piece = self._recv_chunk(sock, deadline, push, clock, remaining)
                    if not piece:
                        raise _Reject(502)
                self._append_payload(payload, piece)
                remaining -= len(piece)
            while len(pending) < 2:
                piece = self._recv_chunk(sock, deadline, push, clock, 16)
                if not piece:
                    raise _Reject(502)
                pending.extend(piece)
            if bytes(pending[:2]) != b"\r\n":
                raise _Reject(502)
            del pending[:2]

    # -------- 响应 --------

    def _respond(self, conn, status, reason, body=b"", content_type=None):
        lines = [
            "HTTP/1.1 %d %s" % (status, reason),
            "Content-Length: %d" % len(body),
            "Connection: close",
        ]
        if content_type is not None:
            lines.append("Content-Type: " + content_type)
        head = ("\r\n".join(lines) + "\r\n\r\n").encode("ascii")
        try:
            conn.sendall(head + body)
        except OSError:
            pass


def _first_pktline(body):
    """取 receive-pack 正文第一条 pkt-line 的命令载荷；不是恰好一条命令就返回 None。"""
    position = 0
    first = None
    while True:
        if position + 4 > len(body):
            return None
        raw_size = body[position:position + 4]
        if raw_size == b"0000":
            return first
        if _PKT_SIZE_RE.fullmatch(raw_size) is None:
            return None
        size = int(raw_size, 16)
        if size < 12 or size > 0xFFFF:
            return None
        end = position + size
        if end > len(body):
            return None
        if first is not None:
            return None
        first = body[position + 4:end]
        position = end


def _close_quiet(sock):
    if sock is None:
        return
    try:
        sock.shutdown(socket.SHUT_RDWR)
    except OSError:
        pass
    try:
        sock.close()
    except OSError:
        pass


__all__ = [
    "BrokerError",
    "CREDENTIAL_ENV",
    "GitBroker",
    "LOCAL_HOST",
    "LOCAL_REPO_PATH",
    "LOCAL_URL",
    "MAX_BODY_BYTES",
    "MAX_CONNECTIONS",
    "MAX_HEADER_BYTES",
    "MAX_RESPONSE_BYTES",
    "MAX_TOTAL_BYTES",
    "SERVICES",
    "canonical_remote",
    "credential_path",
]
