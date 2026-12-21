"""Git 服务端中继（``deck/git_broker.py``）红测试：先落盘，由主会话代跑。

验收 team task-46「隔离 Git HTTPS 私有凭据及远程请求」的独立模块部分。模块只在
隔离 Git 远端步骤使用：沙箱内固定 URL ``http://127.0.0.1:18080/repo.git``，桥脚本
把原始 HTTP 收发转给任务专属 Unix socket，本模块负责服务端受控转发，**不执行任何
Git**、不读真实凭据、不联网发起未授权请求。

接口契约（实现必须满足；测试先于实现）::

    LOCAL_HOST == "127.0.0.1:18080"
    LOCAL_REPO_PATH == "/repo.git"
    LOCAL_URL == "http://127.0.0.1:18080/repo.git"
    SERVICES == ("git-upload-pack", "git-receive-pack")
    CREDENTIAL_ENV == "TAFFY_GIT_CREDENTIAL_DIR"

    BrokerError(ValueError)                      # 构造参数 / 凭据目录配置不合规
    canonical_remote(remote) -> str              # https://<github|gitee>/owner/repo.git
    credential_path(directory, owner, remote) -> str
        # f"{owner}-{sha256(规范 URL).hexdigest()}"，绝对路径

    GitBroker(socket_path, uid, owner, remote, *, service="git-upload-pack",
              approved_update=None, approved_read=False,
              policy_provider=None, authorizer=None, connector=None,
              tls_factory=None, credential_dir=None,
              max_connections=3, max_bytes=100MiB, max_body_bytes=64MiB,
              max_response_bytes=64MiB, header_timeout=5.0, io_timeout=60.0,
              connect_timeout=10.0, connection_lifetime=30.0,
              policy_refresh=1.0, deadline=None)
        .socket_path  .bytes_total  .cancel()  .__enter__ / .__exit__

    approved_update 只用于 ``git-receive-pack``：``(old_oid, new_oid, branch)``，
    oid 为 40/64 位小写十六进制，new 不能是删除（全 0），branch 为 Git 安全子集。
    approved_read 只用于 ``git-upload-pack``，默认 False 表示只做公开分支发现：
    匿名 lookup 和未批准的 receive 广告不读取、不附带任何凭据；只有受信调用方
    消费真实 fetch 审批后才显式传 True。

边界（只测这一层，不假装验证 systemd / 命名空间）：

- AF_UNIX socket 0600、chown 到任务 uid，``SO_PEERCRED`` 只接受该 uid；
- 只接受 Host ``127.0.0.1:18080`` 和严格 GET ``/repo.git/info/refs?service=...`` /
  同 service 的 POST ``/repo.git/git-xxx-pack``；拒绝绝对 URL、重定向、歧义请求、
  重复头、客户端 auth、chunked、方法旁路；
- 每个请求现查策略（``git_local`` + 域名），写远端还要求管理员
  ``git_remote_write``；接收推送 POST 必须带外层已消费审批得到的 ``approved_update``，
  正文 pkt-line 恰好一条匹配 ref/oid 的更新、无额外更新和删除、单次使用；
- 上游只允许 github.com / gitee.com 的规范 owner/repo.git，重建头不复制客户端头，
  用 ``egress.authorize_target`` + ``egress.connect_pinned`` 固定地址，再用
  ``ssl.create_default_context`` + ``server_hostname`` 校验证书；不转发上游错误正文；
- 凭据只在宿主用 ``TAFFY_GIT_CREDENTIAL_DIR`` 下按 owner+URL 摘要精确命名的
  独立文件（root 0600、拒链接）构造 Basic Authorization，绝不进日志/模型/任务；
  未配置允许公开只读，推送未配置安全拒绝。

测试只用 127.0.0.1 上的本地假上游、合成的 TLS 包装与临时合成凭据，不访问真实
公网、不读真实凭据、不执行 Git；远端证书校验本身由真实
``ssl.create_default_context`` 路径的失败用例覆盖。
"""
import ast
import base64
import dataclasses
import inspect
import logging
import os
import pathlib
import socket
import ssl
import stat
import struct
import threading
import time

import pytest

from deck import egress, git_broker

LOCAL_HOST = "127.0.0.1:18080"
REPO = "https://github.com/alice/demo.git"
OWNER = 7
OLD = "1" * 40
NEW = "2" * 40
BRANCH = "main"
PEER_CRED_SIZE = struct.calcsize("3i")


# ---------------------------------------------------------------- 合成策略 / TLS


@dataclasses.dataclass(frozen=True)
class _Policy:
    """合成的 frozen 策略；生产上由 execution_policy 用服务端身份实时解析。"""

    network: str = "basic"
    allowed_hosts: tuple = ("github.com",)
    git_local: bool = True
    is_admin: bool = False
    git_remote_write: bool = False


DEFAULT_POLICY = _Policy()
ADMIN_POLICY = _Policy(is_admin=True, git_remote_write=True)
_UNSET = object()


class FakeTLS:
    """假的 TLS 上下文：记录 server_hostname，不做握手，直接返回底层 socket。"""

    def __init__(self):
        self.calls = []

    def wrap_socket(self, sock, server_hostname=None):
        self.calls.append(server_hostname)
        return sock


def _real_peer_uid():
    """本进程在 SO_PEERCRED 里的真实 uid（proot 假 root 下 geteuid 不可信）。"""
    if not hasattr(socket, "SO_PEERCRED"):
        pytest.skip("本机没有 SO_PEERCRED")
    left, right = socket.socketpair(socket.AF_UNIX, socket.SOCK_STREAM)
    try:
        raw = left.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, PEER_CRED_SIZE)
        return struct.unpack("3i", raw)[1]
    finally:
        left.close()
        right.close()


@pytest.fixture(autouse=True)
def _clean_credential_env(monkeypatch):
    """每个用例默认没有配置凭据目录，避免宿主环境影响测试。"""
    monkeypatch.delenv(git_broker.CREDENTIAL_ENV, raising=False)


@pytest.fixture
def local_uid():
    return _real_peer_uid()


# ------------------------------------------------------------------ 本地上游


def _has_header_head(data):
    return b"\r\n\r\n" in data


class FakeUpstream:
    """127.0.0.1 上的本地假 Git 上游：记录请求，按脚本返回响应。"""

    def __init__(self, response=b"", *, close_immediately=False, parts=None):
        self.response = response
        self.close_immediately = close_immediately
        self.parts = parts
        self.requests = []
        self.accepted = 0
        self.sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self.sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self.sock.bind(("127.0.0.1", 0))
        self.sock.listen(8)
        self.sock.settimeout(0.2)
        self._stop = False
        self.thread = threading.Thread(
            target=self._serve, name="fake-git-upstream", daemon=True)
        self.thread.start()

    def endpoint(self, host="github.com"):
        return egress.Endpoint(
            host=host,
            port=443,
            address="127.0.0.1",
            family=socket.AF_INET,
            sockaddr=self.sock.getsockname(),
        )

    def _serve(self):
        while not self._stop:
            try:
                conn, _addr = self.sock.accept()
            except socket.timeout:
                continue
            except OSError:
                return
            self.accepted += 1
            try:
                if self.close_immediately:
                    continue
                self._handle(conn)
            except (OSError, ValueError):
                pass
            finally:
                try:
                    conn.close()
                except OSError:
                    pass

    def _handle(self, conn):
        conn.settimeout(3.0)
        data = b""
        while not _has_header_head(data):
            chunk = conn.recv(4096)
            if not chunk:
                return
            data += chunk
            if len(data) > 65536:
                return
        head, _sep, body = data.partition(b"\r\n\r\n")
        length = 0
        for line in head.split(b"\r\n")[1:]:
            name, _sep, value = line.partition(b":")
            if name.strip().lower() == b"content-length":
                length = int(value.strip())
        while len(body) < length:
            chunk = conn.recv(65536)
            if not chunk:
                break
            body += chunk
        self.requests.append(head + b"\r\n\r\n" + body[:length])
        if self.parts is not None:
            for data, delay in self.parts:
                if delay:
                    time.sleep(delay)
                if data:
                    conn.sendall(data)
            return
        payload = self.response(self.requests[-1]) if callable(self.response) else self.response
        if payload:
            conn.sendall(payload)

    def close(self):
        self._stop = True
        try:
            self.sock.close()
        except OSError:
            pass
        self.thread.join(1.0)


# ------------------------------------------------------------------ 报文构造


def adv_body(service="git-upload-pack"):
    line = ("# service=" + service + "\n").encode("ascii")
    return ("%04x" % (len(line) + 4)).encode("ascii") + line + b"0000"


def http_response(body, *, service="git-upload-pack", kind="advertisement",
                  status="200 OK", content_type=None, extra_headers=b""):
    media = content_type if content_type is not None else "application/x-%s-%s" % (service, kind)
    head = "HTTP/1.1 %s\r\nContent-Type: %s\r\nContent-Length: %d\r\n" % (
        status, media, len(body))
    return head.encode("ascii") + extra_headers + b"\r\n" + body


def adv_response(service="git-upload-pack", **kwargs):
    return http_response(adv_body(service), service=service, kind="advertisement", **kwargs)


def result_response(service, body=b"0000", **kwargs):
    return http_response(body, service=service, kind="result", **kwargs)


def get_request(service="git-upload-pack", *, host=LOCAL_HOST, extra_headers=b"",
                target=None):
    if target is None:
        target = "/repo.git/info/refs?service=" + service
    return (
        b"GET " + target.encode("ascii") + b" HTTP/1.1\r\nHost: "
        + host.encode("ascii") + b"\r\n" + extra_headers + b"\r\n"
    )


def post_request(service="git-upload-pack", body=b"0000", *, content_type=None,
                 host=LOCAL_HOST, extra_headers=b"", target=None,
                 content_length=None, include_length=True, include_type=True):
    if target is None:
        target = "/repo.git/" + service
    if content_type is None:
        content_type = "application/x-%s-request" % service
    head = b"POST " + target.encode("ascii") + b" HTTP/1.1\r\nHost: " + host.encode("ascii") + b"\r\n"
    if include_type:
        head += b"Content-Type: " + content_type.encode("ascii") + b"\r\n"
    if include_length:
        number = len(body) if content_length is None else content_length
        head += b"Content-Length: %d\r\n" % number
    return head + extra_headers + b"\r\n" + body


def pkt(payload):
    if len(payload) > 0xFFFF - 4:
        raise AssertionError("pkt-line 过长")
    return b"%04x" % (len(payload) + 4) + payload


def push_body(old=OLD, new=NEW, ref="refs/heads/main",
              caps="report-status side-band-64k", pack=b"PACK-DATA"):
    command = ("%s %s %s" % (old, new, ref)).encode("ascii") + b"\0" + caps.encode("ascii")
    return pkt(command) + b"0000" + pack


# ------------------------------------------------------------------ 客户端工具


@dataclasses.dataclass
class Resp:
    status: int
    headers: dict
    body: bytes


def read_until_close(client, timeout=3.0):
    client.settimeout(timeout)
    chunks = []
    while True:
        try:
            chunk = client.recv(65536)
        except (ConnectionResetError, ConnectionAbortedError, socket.timeout):
            break
        if not chunk:
            break
        chunks.append(chunk)
    return b"".join(chunks)


def raw_request(broker, payload, timeout=5.0):
    client = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    client.settimeout(timeout)
    try:
        client.connect(str(broker.socket_path))
        client.sendall(payload)
        return read_until_close(client, timeout)
    finally:
        client.close()


def parse_response(raw):
    if not raw:
        return Resp(0, {}, b"")
    head, _sep, body = raw.partition(b"\r\n\r\n")
    lines = head.split(b"\r\n")
    try:
        status = int(lines[0].split()[1])
    except (IndexError, ValueError):
        return Resp(0, {}, body)
    headers = {}
    for line in lines[1:]:
        name, _sep, value = line.partition(b":")
        headers[name.strip().lower().decode("ascii", "replace")] = (
            value.strip().decode("ascii", "replace"))
    return Resp(status, headers, body)


def request(broker, payload, timeout=5.0):
    return parse_response(raw_request(broker, payload, timeout))


def wait_for(predicate, timeout=2.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.01)
    return predicate()


def parse_upstream(raw):
    head, _sep, body = raw.partition(b"\r\n\r\n")
    lines = head.split(b"\r\n")
    parts = lines[0].decode("ascii").split(" ")
    assert len(parts) == 3, parts
    headers = {}
    for line in lines[1:]:
        name, _sep, value = line.partition(b":")
        headers[name.strip().lower().decode("ascii")] = value.strip().decode("ascii")
    return parts[0], parts[1], headers, body


def make_credential(tmp_path, *, owner=OWNER, remote=REPO,
                    text="x-access-token:tok-123\n", mode=0o600):
    directory = tmp_path / "creds"
    directory.mkdir()
    path = pathlib.Path(git_broker.credential_path(str(directory), owner, remote))
    path.write_bytes(text.encode("utf-8"))
    os.chmod(path, mode)
    return str(directory), path


class Harness:
    """把 fake 上游、合成策略、假 TLS 和 GitBroker 装在一起。"""

    def __init__(self, tmp_path, uid, upstream, *, service="git-upload-pack",
                 approved_update=None, approved_read=False, policy=_UNSET,
                 credential_dir=None, fake_tls=True, **broker_options):
        self.upstream = upstream
        self.policy_calls = []
        self.authorize_calls = []
        self.tls = FakeTLS()
        self._sequence = None
        if isinstance(policy, (list, tuple)):
            self._sequence = list(policy)
            policy = _UNSET
        self._state = {"policy": DEFAULT_POLICY if policy is _UNSET else policy}

        def provider(owner):
            self.policy_calls.append(owner)
            if self._sequence is not None:
                index = min(len(self.policy_calls) - 1, len(self._sequence) - 1)
                current = self._sequence[index]
            else:
                current = self._state["policy"]
            if isinstance(current, BaseException):
                raise current
            return current

        def authorizer(host, port, current_policy):
            self.authorize_calls.append((host, port))
            return upstream.endpoint(host)

        options = dict(max_connections=3, header_timeout=2.0, io_timeout=2.0,
                       connect_timeout=2.0)
        options.update(broker_options)
        self.broker = git_broker.GitBroker(
            str(tmp_path / "broker.sock"),
            uid,
            OWNER,
            REPO,
            service=service,
            approved_update=approved_update,
            approved_read=approved_read,
            policy_provider=provider,
            authorizer=authorizer,
            tls_factory=(lambda: self.tls) if fake_tls else None,
            credential_dir=credential_dir,
            **options,
        )

    def set_policy(self, policy):
        self._state["policy"] = policy

    def __enter__(self):
        self.broker.__enter__()
        return self

    def __exit__(self, exc_type, exc, tb):
        self.broker.cancel()
        return False


# ================================================================== 固定口径


def test_fixed_local_endpoint_constants():
    assert git_broker.LOCAL_HOST == LOCAL_HOST
    assert git_broker.LOCAL_REPO_PATH == "/repo.git"
    assert git_broker.LOCAL_URL == "http://127.0.0.1:18080/repo.git"
    assert git_broker.SERVICES == ("git-upload-pack", "git-receive-pack")
    assert git_broker.CREDENTIAL_ENV == "TAFFY_GIT_CREDENTIAL_DIR"


@pytest.mark.parametrize(
    "remote,expected",
    [
        ("https://github.com/alice/demo.git", REPO),
        ("https://github.com/alice/demo", REPO),
        ("https://gitee.com/team/demo.git", "https://gitee.com/team/demo.git"),
        ("https://github.com/a.b/c-d_e.git", "https://github.com/a.b/c-d_e.git"),
    ],
)
def test_canonical_remote_accepts_only_canonical_https(remote, expected):
    assert git_broker.canonical_remote(remote) == expected


@pytest.mark.parametrize(
    "remote",
    [
        "",
        "http://github.com/alice/demo.git",
        "git@github.com:alice/demo.git",
        "ssh://github.com/alice/demo.git",
        "https://gitlab.com/alice/demo.git",
        "https://GitHub.com/alice/demo.git",
        "https://github.com:443/alice/demo.git",
        "https://user@github.com/alice/demo.git",
        "https://github.com/alice",
        "https://github.com/alice/demo/extra.git",
        "https://github.com/alice/demo.git?x=1",
        "https://github.com/alice/demo.git#frag",
        "https://github.com/alice/../demo.git",
        "https://github.com/-alice/demo.git",
        "https://github.com/alice/demo.git.git",
        " https://github.com/alice/demo.git",
    ],
)
def test_canonical_remote_rejects_ambiguous(remote):
    with pytest.raises(git_broker.BrokerError):
        git_broker.canonical_remote(remote)


def test_credential_path_is_owner_plus_url_digest(tmp_path):
    directory = str(tmp_path)
    import hashlib

    expected = "%d-%s" % (
        OWNER, hashlib.sha256(REPO.encode("ascii")).hexdigest())
    assert git_broker.credential_path(directory, OWNER, REPO) == os.path.join(
        directory, expected)
    assert git_broker.credential_path(directory, OWNER, "https://github.com/alice/demo") == (
        os.path.join(directory, expected))


@pytest.mark.parametrize(
    "overrides",
    [
        {"owner": 0},
        {"owner": True},
        {"owner": "7"},
        {"uid": -1},
        {"uid": True},
        {"uid": "1"},
        {"service": "upload-pack"},
        {"service": None},
        {"remote": "http://github.com/alice/demo.git"},
        {"remote": "https://example.com/alice/demo.git"},
        {"approved_update": (OLD, NEW, BRANCH)},
        {"service": "git-receive-pack", "approved_update": (OLD, "0" * 40, BRANCH)},
        {"service": "git-receive-pack", "approved_update": (OLD, NEW, "refs/heads/main")},
        {"service": "git-receive-pack", "approved_update": (OLD, NEW, "HEAD")},
        {"service": "git-receive-pack", "approved_update": ("1", NEW, BRANCH)},
        {"service": "git-receive-pack", "approved_update": (OLD, "A" * 40, BRANCH)},
        {"service": "git-receive-pack", "approved_update": (OLD, NEW)},
        {"policy_provider": 3},
        {"authorizer": "x"},
        {"connector": object()},
        {"tls_factory": 3},
        {"approved_read": 1},
        {"approved_read": "yes"},
        {"header_timeout": 0},
        {"connection_lifetime": 0},
        {"policy_refresh": 0},
        {"max_connections": 0},
        {"max_body_bytes": -1},
        {"credential_dir": "relative/dir"},
    ],
)
def test_constructor_rejects_bad_arguments(tmp_path, local_uid, overrides):
    kwargs = {
        "socket_path": str(tmp_path / "x.sock"),
        "uid": local_uid,
        "owner": OWNER,
        "remote": REPO,
    }
    kwargs.update(overrides)
    with pytest.raises(git_broker.BrokerError):
        git_broker.GitBroker(**kwargs)


def test_constructor_accepts_push_approval(tmp_path, local_uid):
    broker = git_broker.GitBroker(
        str(tmp_path / "x.sock"), local_uid, OWNER, REPO,
        service="git-receive-pack", approved_update=(OLD, NEW, BRANCH))
    assert broker.socket_path == str(tmp_path / "x.sock")


def test_approved_read_only_for_fetch(tmp_path, local_uid):
    """approved_read 只对 upload-pack 生效；推送凭据由 approved_update 决定。"""
    with pytest.raises(git_broker.BrokerError):
        git_broker.GitBroker(
            str(tmp_path / "x.sock"), local_uid, OWNER, REPO,
            service="git-receive-pack", approved_read=True)


# ================================================================== socket 边界


def test_socket_is_0600_private(tmp_path, local_uid):
    upstream = FakeUpstream(adv_response())
    try:
        with Harness(tmp_path, local_uid, upstream) as h:
            info = os.lstat(str(h.broker.socket_path))
            assert stat.S_ISSOCK(info.st_mode)
            assert stat.S_IMODE(info.st_mode) == 0o600
    finally:
        upstream.close()


def test_only_task_uid_can_use_socket(tmp_path, local_uid):
    upstream = FakeUpstream(adv_response())
    other = 1 if local_uid != 1 else 2
    try:
        try:
            wrong = Harness(tmp_path, other, upstream)
            wrong.broker.__enter__()
        except git_broker.BrokerError:
            pytest.skip("当前环境不能把 socket chown 给其它 uid")
        try:
            assert raw_request(wrong.broker, get_request()) == b""
        finally:
            wrong.broker.cancel()
    finally:
        upstream.close()


# ================================================================== 只读转发


def test_get_advertisement_relayed_with_rebuilt_headers(tmp_path, local_uid):
    upstream = FakeUpstream(adv_response())
    try:
        with Harness(tmp_path, local_uid, upstream) as h:
            resp = request(
                h.broker,
                get_request(extra_headers=(
                    b"User-Agent: git/2.43.0\r\n"
                    b"Git-Protocol: version=2\r\n"
                    b"Accept-Encoding: gzip\r\n"
                )),
            )
            assert resp.status == 200
            assert resp.body == adv_body()
            assert resp.headers["content-type"] == (
                "application/x-git-upload-pack-advertisement")
            assert "location" not in resp.headers
            assert wait_for(lambda: len(upstream.requests) == 1)
            method, target, headers, body = parse_upstream(upstream.requests[0])
            assert method == "GET"
            assert target == "/alice/demo.git/info/refs?service=git-upload-pack"
            assert headers["host"] == "github.com"
            assert headers["git-protocol"] == "version=2"
            assert headers["user-agent"] != "git/2.43.0"
            assert "authorization" not in headers
            assert body == b""
    finally:
        upstream.close()


def test_fetch_post_forwards_body_and_rebuilt_content_type(tmp_path, local_uid):
    body = pkt(b"want " + OLD.encode() + b"\n") + b"0000"
    upstream = FakeUpstream(result_response("git-upload-pack"))
    try:
        with Harness(tmp_path, local_uid, upstream) as h:
            resp = request(h.broker, post_request("git-upload-pack", body))
            assert resp.status == 200
            assert resp.body == b"0000"
            assert wait_for(lambda: len(upstream.requests) == 1)
            method, target, headers, sent = parse_upstream(upstream.requests[0])
            assert method == "POST"
            assert target == "/alice/demo.git/git-upload-pack"
            assert headers["content-type"] == "application/x-git-upload-pack-request"
            assert sent == body
    finally:
        upstream.close()


# ================================================================== 严格拒绝


@pytest.mark.parametrize(
    "payload",
    [
        # Host 不固定 / 重复 / 非法
        get_request(host="localhost:18080"),
        get_request(host="127.0.0.1"),
        get_request(extra_headers=b"Host: 127.0.0.1:18080\r\n"),
        # 绝对 URL / 协议相对 URL / 路径歧义
        b"GET http://127.0.0.1:18080/repo.git/info/refs?service=git-upload-pack "
        b"HTTP/1.1\r\nHost: 127.0.0.1:18080\r\n\r\n",
        b"GET //127.0.0.1:18080/repo.git/info/refs?service=git-upload-pack "
        b"HTTP/1.1\r\nHost: 127.0.0.1:18080\r\n\r\n",
        get_request(target="/other.git/info/refs?service=git-upload-pack"),
        get_request(target="/repo.git/info/refs?service=git-upload-pack&x=1"),
        get_request(target="/repo.git/info/refs"),
        get_request(target="/repo.git/info/refs?SERVICE=git-upload-pack"),
        # service 与 broker 不一致 / 方法旁路
        get_request("git-receive-pack"),
        post_request("git-receive-pack", target="/repo.git/git-receive-pack"),
        b"HEAD /repo.git/info/refs?service=git-upload-pack HTTP/1.1\r\n"
        b"Host: 127.0.0.1:18080\r\n\r\n",
        b"PUT /repo.git/info/refs?service=git-upload-pack HTTP/1.1\r\n"
        b"Host: 127.0.0.1:18080\r\n\r\n",
        # 版本 / 拆行 / 未知头 / GET 带正文
        b"GET /repo.git/info/refs?service=git-upload-pack HTTP/1.0\r\n"
        b"Host: 127.0.0.1:18080\r\n\r\n",
        b"GET /repo.git/info/refs?service=git-upload-pack HTTP/1.1\r\n"
        b"Host: 127.0.0.1:18080\r\n wrapped\r\n\r\n",
        get_request(extra_headers=b"Cookie: session=secret\r\n"),
        get_request(extra_headers=b"Content-Length: 0\r\n"),
        get_request(extra_headers=b"Transfer-Encoding: chunked\r\n"),
        get_request() + b"PIPELINED",
        # POST 的 MIME / chunked / 缺长度
        post_request("git-upload-pack", content_type="application/x-www-form-urlencoded"),
        post_request("git-upload-pack", include_type=False),
        post_request("git-upload-pack", include_length=False),
        post_request("git-upload-pack", extra_headers=b"Transfer-Encoding: chunked\r\n"),
    ],
)
def test_rejects_ambiguous_or_bypass_requests(tmp_path, local_uid, payload):
    upstream = FakeUpstream(adv_response())
    try:
        with Harness(tmp_path, local_uid, upstream) as h:
            resp = request(h.broker, payload)
            assert resp.status in (400, 403, 405), resp
            assert upstream.accepted == 0
    finally:
        upstream.close()


def test_client_authorization_is_rejected(tmp_path, local_uid):
    upstream = FakeUpstream(adv_response())
    try:
        with Harness(tmp_path, local_uid, upstream) as h:
            resp = request(
                h.broker,
                get_request(extra_headers=b"Authorization: Basic c2VjcmV0\r\n"),
            )
            assert resp.status == 403
            assert upstream.accepted == 0
    finally:
        upstream.close()


def test_oversized_declared_body_is_rejected_before_read(tmp_path, local_uid):
    upstream = FakeUpstream(adv_response())
    try:
        with Harness(tmp_path, local_uid, upstream, max_body_bytes=16) as h:
            payload = post_request("git-upload-pack", b"", content_length=999)
            resp = request(h.broker, payload)
            assert resp.status == 413
            assert upstream.accepted == 0
    finally:
        upstream.close()


def test_header_timeout_closes_partial_request(tmp_path, local_uid):
    upstream = FakeUpstream(adv_response())
    try:
        with Harness(tmp_path, local_uid, upstream, header_timeout=0.05) as h:
            client = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            try:
                client.settimeout(3.0)
                client.connect(str(h.broker.socket_path))
                client.sendall(
                    b"GET /repo.git/info/refs?service=git-upload-pack HTTP/1.1\r\n"
                    b"Host: 127.0.0.1:18080\r\n")
                assert read_until_close(client) == b""
            finally:
                client.close()
            assert upstream.accepted == 0
    finally:
        upstream.close()


# ================================================================== 策略复查


def test_policy_is_rechecked_on_every_request(tmp_path, local_uid):
    upstream = FakeUpstream(adv_response())
    try:
        with Harness(tmp_path, local_uid, upstream, policy=_Policy(git_local=False)) as h:
            assert request(h.broker, get_request()).status == 403
            assert upstream.accepted == 0
            h.set_policy(DEFAULT_POLICY)
            assert request(h.broker, get_request()).status == 200
            # 拒绝时只在入口查一次；成功请求在入口和转发前各复核一次。
            assert h.policy_calls == [OWNER, OWNER, OWNER]
    finally:
        upstream.close()


@pytest.mark.parametrize(
    "policy",
    [
        _Policy(git_local=False),
        _Policy(network="off"),
        _Policy(allowed_hosts=("gitee.com",)),
        _Policy(allowed_hosts=()),
        None,
        RuntimeError("策略查询失败"),
        KeyError("boom"),
    ],
)
def test_policy_denial_fails_closed(tmp_path, local_uid, policy):
    upstream = FakeUpstream(adv_response())
    try:
        with Harness(tmp_path, local_uid, upstream, policy=policy) as h:
            resp = request(h.broker, get_request())
            assert resp.status == 403
            assert upstream.accepted == 0
            assert h.policy_calls == [OWNER]
    finally:
        upstream.close()


def test_policy_rechecked_before_forwarding(tmp_path, local_uid):
    """入口允许、转发前复核已撤权：不得发起上游连接。"""
    upstream = FakeUpstream(adv_response())
    try:
        with Harness(
            tmp_path, local_uid, upstream,
            policy=[DEFAULT_POLICY, _Policy(git_local=False)],
        ) as h:
            resp = request(h.broker, get_request())
            assert resp.status == 403
            assert upstream.accepted == 0
            assert len(h.policy_calls) == 2
    finally:
        upstream.close()


def test_push_write_permission_rechecked_before_forwarding(tmp_path, local_uid):
    upstream = FakeUpstream(result_response("git-receive-pack"))
    directory, _path = make_credential(tmp_path)
    try:
        with Harness(
            tmp_path, local_uid, upstream,
            service="git-receive-pack",
            approved_update=(OLD, NEW, BRANCH),
            credential_dir=directory,
            policy=[ADMIN_POLICY, _Policy(is_admin=True, git_remote_write=False)],
        ) as h:
            resp = request(h.broker, post_request("git-receive-pack", push_body()))
            assert resp.status == 403
            assert upstream.accepted == 0
            assert len(h.policy_calls) == 2
    finally:
        upstream.close()


def test_policy_revoked_while_reading_response_is_enforced(tmp_path, local_uid):
    """长连接读响应期间周期复查策略；撤权后不向客户端转发任何正文。"""
    body = adv_body()
    head = (
        "HTTP/1.1 200 OK\r\n"
        "Content-Type: application/x-git-upload-pack-advertisement\r\n"
        "Content-Length: %d\r\n\r\n" % len(body)
    ).encode("ascii")
    upstream = FakeUpstream(parts=[(head + body[:5], 0.0), (body[5:], 0.3)])
    try:
        with Harness(
            tmp_path, local_uid, upstream,
            policy=[DEFAULT_POLICY, DEFAULT_POLICY, _Policy(git_local=False)],
            policy_refresh=0.05, connection_lifetime=2.0,
        ) as h:
            resp = request(h.broker, get_request(), timeout=3.0)
            assert resp.status == 403
            assert resp.body == b""
            assert upstream.accepted == 1
            assert len(h.policy_calls) >= 3
    finally:
        upstream.close()


# ================================================================== 上游 TLS


def test_tls_wraps_with_server_hostname(tmp_path, local_uid):
    upstream = FakeUpstream(adv_response())
    try:
        with Harness(tmp_path, local_uid, upstream) as h:
            assert request(h.broker, get_request()).status == 200
            assert h.tls.calls == ["github.com"]
            assert h.authorize_calls == [("github.com", 443)]
    finally:
        upstream.close()


def test_default_tls_factory_is_real_default_context(tmp_path, local_uid, monkeypatch):
    fake = FakeTLS()
    created = []

    def maker():
        created.append(True)
        return fake

    monkeypatch.setattr(ssl, "create_default_context", maker)
    upstream = FakeUpstream(adv_response())
    try:
        with Harness(tmp_path, local_uid, upstream, fake_tls=False) as h:
            assert request(h.broker, get_request()).status == 200
            assert created == [True]
            assert fake.calls == ["github.com"]
    finally:
        upstream.close()


def test_tls_verification_failure_returns_gateway_error(tmp_path, local_uid):
    upstream = FakeUpstream(close_immediately=True)
    try:
        with Harness(tmp_path, local_uid, upstream, fake_tls=False) as h:
            resp = request(h.broker, get_request(), timeout=10.0)
            assert resp.status == 502
            assert resp.body == b""
    finally:
        upstream.close()


# ------------------------------------------------------------ 上游错误不转发


def test_upstream_redirect_rejected_without_forwarding_location(tmp_path, local_uid):
    upstream = FakeUpstream(
        b"HTTP/1.1 302 Found\r\n"
        b"Location: https://evil.example/\r\n"
        b"Content-Length: 18\r\n\r\nSECRET-UPSTREAM-BODY")
    try:
        with Harness(tmp_path, local_uid, upstream) as h:
            resp = request(h.broker, get_request())
            assert resp.status == 502
            assert "location" not in resp.headers
            assert b"SECRET" not in resp.body
    finally:
        upstream.close()


def test_upstream_error_body_not_forwarded(tmp_path, local_uid):
    upstream = FakeUpstream(
        b"HTTP/1.1 404 Not Found\r\n"
        b"Content-Length: 18\r\n\r\nSECRET-UPSTREAM-BODY")
    try:
        with Harness(tmp_path, local_uid, upstream) as h:
            resp = request(h.broker, get_request())
            assert resp.status == 502
            assert b"SECRET" not in resp.body
    finally:
        upstream.close()


def test_upstream_wrong_content_type_rejected(tmp_path, local_uid):
    upstream = FakeUpstream(
        http_response(b"<html>hi</html>", service="git-upload-pack",
                      kind="advertisement", content_type="text/html"))
    try:
        with Harness(tmp_path, local_uid, upstream) as h:
            resp = request(h.broker, get_request())
            assert resp.status == 502
            assert b"<html>" not in resp.body
    finally:
        upstream.close()


@pytest.mark.parametrize(
    "options",
    [
        {"max_response_bytes": 8},
        {"max_bytes": 8},
    ],
)
def test_oversized_response_fails_closed(tmp_path, local_uid, options):
    upstream = FakeUpstream(adv_response())
    try:
        with Harness(tmp_path, local_uid, upstream, **options) as h:
            resp = request(h.broker, get_request())
            assert resp.status == 502
    finally:
        upstream.close()


# ================================================================== 凭据


def test_credential_file_gives_basic_authorization(tmp_path, local_uid):
    directory, _path = make_credential(tmp_path)
    upstream = FakeUpstream(adv_response())
    try:
        with Harness(
            tmp_path, local_uid, upstream, credential_dir=directory, approved_read=True
        ) as h:
            assert request(h.broker, get_request()).status == 200
            assert wait_for(lambda: len(upstream.requests) == 1)
            _method, _target, headers, _body = parse_upstream(upstream.requests[0])
            expected = "Basic " + base64.b64encode(
                b"x-access-token:tok-123").decode("ascii")
            assert headers["authorization"] == expected
    finally:
        upstream.close()


def test_credential_dir_from_explicit_environment(tmp_path, local_uid, monkeypatch):
    directory, _path = make_credential(tmp_path)
    monkeypatch.setenv(git_broker.CREDENTIAL_ENV, directory)
    upstream = FakeUpstream(adv_response())
    try:
        with Harness(tmp_path, local_uid, upstream, approved_read=True) as h:
            assert request(h.broker, get_request()).status == 200
            assert wait_for(lambda: len(upstream.requests) == 1)
            _method, _target, headers, _body = parse_upstream(upstream.requests[0])
            assert headers["authorization"].startswith("Basic ")
    finally:
        upstream.close()


def test_public_read_allowed_without_credential(tmp_path, local_uid):
    upstream = FakeUpstream(adv_response())
    try:
        with Harness(tmp_path, local_uid, upstream) as h:
            assert request(h.broker, get_request()).status == 200
            assert wait_for(lambda: len(upstream.requests) == 1)
            _method, _target, headers, _body = parse_upstream(upstream.requests[0])
            assert "authorization" not in headers
    finally:
        upstream.close()


def test_default_fetch_does_not_attach_credential(tmp_path, local_uid):
    """默认 approved_read=False：公开分支发现不读取、不附带任何凭据。"""
    directory, _path = make_credential(tmp_path)
    upstream = FakeUpstream(adv_response())
    try:
        with Harness(tmp_path, local_uid, upstream, credential_dir=directory) as h:
            assert request(h.broker, get_request()).status == 200
            assert wait_for(lambda: len(upstream.requests) == 1)
            _method, _target, headers, _body = parse_upstream(upstream.requests[0])
            assert "authorization" not in headers
    finally:
        upstream.close()


def test_unapproved_fetch_does_not_read_credential_file(tmp_path, local_uid):
    """未批准时连凭据文件都不打开：坏模式的文件也不能影响公开只读。"""
    directory, _path = make_credential(tmp_path, mode=0o644)
    upstream = FakeUpstream(adv_response())
    try:
        with Harness(tmp_path, local_uid, upstream, credential_dir=directory) as h:
            resp = request(h.broker, get_request())
            assert resp.status == 200
            assert wait_for(lambda: len(upstream.requests) == 1)
            _method, _target, headers, _body = parse_upstream(upstream.requests[0])
            assert "authorization" not in headers
    finally:
        upstream.close()


def test_approved_read_fetch_attaches_credential(tmp_path, local_uid):
    directory, _path = make_credential(tmp_path)
    upstream = FakeUpstream(adv_response())
    try:
        with Harness(
            tmp_path, local_uid, upstream,
            credential_dir=directory, approved_read=True,
        ) as h:
            assert request(h.broker, get_request()).status == 200
            assert wait_for(lambda: len(upstream.requests) == 1)
            _method, _target, headers, _body = parse_upstream(upstream.requests[0])
            expected = "Basic " + base64.b64encode(
                b"x-access-token:tok-123").decode("ascii")
            assert headers["authorization"] == expected
    finally:
        upstream.close()


def test_receive_advertisement_without_approval_does_not_use_credential(
        tmp_path, local_uid):
    """未批准的 receive 广告按匿名处理：不读取、不附带凭据。"""
    directory, _path = make_credential(tmp_path)
    upstream = FakeUpstream(adv_response("git-receive-pack"))
    try:
        with Harness(
            tmp_path, local_uid, upstream,
            service="git-receive-pack", credential_dir=directory,
        ) as h:
            assert request(h.broker, get_request("git-receive-pack")).status == 200
            assert wait_for(lambda: len(upstream.requests) == 1)
            _method, _target, headers, _body = parse_upstream(upstream.requests[0])
            assert "authorization" not in headers
    finally:
        upstream.close()


def test_receive_advertisement_with_approval_uses_credential(tmp_path, local_uid):
    directory, _path = make_credential(tmp_path)
    upstream = FakeUpstream(adv_response("git-receive-pack"))
    try:
        with Harness(
            tmp_path, local_uid, upstream,
            service="git-receive-pack", approved_update=(OLD, NEW, BRANCH),
            credential_dir=directory,
        ) as h:
            assert request(h.broker, get_request("git-receive-pack")).status == 200
            assert wait_for(lambda: len(upstream.requests) == 1)
            _method, _target, headers, _body = parse_upstream(upstream.requests[0])
            assert headers["authorization"].startswith("Basic ")
    finally:
        upstream.close()


def test_credential_file_symlink_is_rejected(tmp_path, local_uid):
    directory = tmp_path / "creds"
    directory.mkdir()
    target = directory / "secret-real"
    target.write_bytes(b"x-access-token:tok-123\n")
    os.chmod(target, 0o600)
    os.symlink(str(target), git_broker.credential_path(str(directory), OWNER, REPO))
    upstream = FakeUpstream(adv_response())
    try:
        with Harness(
            tmp_path, local_uid, upstream,
            credential_dir=str(directory), approved_read=True,
        ) as h:
            resp = request(h.broker, get_request())
            assert resp.status == 403
            assert upstream.accepted == 0
    finally:
        upstream.close()


@pytest.mark.parametrize(
    "text,mode",
    [
        ("x-access-token:tok-123\n", 0o644),
        ("x-access-token:tok-123\n", 0o400),
        ("no-colon-here\n", 0o600),
        ("\n", 0o600),
        ("user:\n", 0o600),
        ("\x00user:tok\n", 0o600),
    ],
)
def test_invalid_credential_file_fails_closed(tmp_path, local_uid, text, mode):
    directory = tmp_path / "creds"
    directory.mkdir()
    path = pathlib.Path(git_broker.credential_path(str(directory), OWNER, REPO))
    path.write_bytes(text.encode("utf-8"))
    os.chmod(path, mode)
    upstream = FakeUpstream(adv_response())
    try:
        with Harness(
            tmp_path, local_uid, upstream,
            credential_dir=str(directory), approved_read=True,
        ) as h:
            resp = request(h.broker, get_request())
            assert resp.status == 403
            assert upstream.accepted == 0
    finally:
        upstream.close()


def test_credential_not_logged(tmp_path, local_uid, caplog):
    caplog.set_level(logging.DEBUG, logger="deck.git_broker")
    directory, _path = make_credential(tmp_path)
    upstream = FakeUpstream(adv_response())
    try:
        with Harness(
            tmp_path, local_uid, upstream, credential_dir=directory, approved_read=True
        ) as h:
            assert request(h.broker, get_request()).status == 200
    finally:
        upstream.close()
    assert "tok-123" not in caplog.text
    assert "x-access-token" not in caplog.text


# ================================================================== 推送


def _push_harness(tmp_path, local_uid, upstream, *, policy=ADMIN_POLICY,
                  approved=(OLD, NEW, BRANCH), credential_dir=None, **options):
    directory = None
    if credential_dir is None:
        directory, _path = make_credential(tmp_path)
        credential_dir = directory
    return Harness(
        tmp_path,
        local_uid,
        upstream,
        service="git-receive-pack",
        approved_update=approved,
        policy=policy,
        credential_dir=credential_dir,
        **options,
    )


def test_receive_advertisement_allowed_without_write_permission(tmp_path, local_uid):
    upstream = FakeUpstream(adv_response("git-receive-pack"))
    try:
        with _push_harness(tmp_path, local_uid, upstream, policy=DEFAULT_POLICY) as h:
            resp = request(h.broker, get_request("git-receive-pack"))
            assert resp.status == 200
            assert resp.body == adv_body("git-receive-pack")
    finally:
        upstream.close()


def test_push_requires_admin_write_policy(tmp_path, local_uid):
    upstream = FakeUpstream(result_response("git-receive-pack"))
    try:
        with _push_harness(tmp_path, local_uid, upstream, policy=DEFAULT_POLICY) as h:
            resp = request(h.broker, post_request("git-receive-pack", push_body()))
            assert resp.status == 403
            assert upstream.accepted == 0
    finally:
        upstream.close()


def test_push_requires_remote_write_flag(tmp_path, local_uid):
    policy = _Policy(is_admin=True, git_remote_write=False)
    upstream = FakeUpstream(result_response("git-receive-pack"))
    try:
        with _push_harness(tmp_path, local_uid, upstream, policy=policy) as h:
            assert request(
                h.broker, post_request("git-receive-pack", push_body())).status == 403
            assert upstream.accepted == 0
    finally:
        upstream.close()


def test_push_requires_consumed_approval(tmp_path, local_uid):
    upstream = FakeUpstream(result_response("git-receive-pack"))
    try:
        with _push_harness(tmp_path, local_uid, upstream, approved=None) as h:
            assert request(
                h.broker, post_request("git-receive-pack", push_body())).status == 403
            assert upstream.accepted == 0
    finally:
        upstream.close()


def test_push_without_credential_is_rejected(tmp_path, local_uid):
    upstream = FakeUpstream(result_response("git-receive-pack"))
    try:
        with _push_harness(
            tmp_path, local_uid, upstream, credential_dir=str(tmp_path / "missing")
        ) as h:
            assert request(
                h.broker, post_request("git-receive-pack", push_body())).status == 403
            assert upstream.accepted == 0
    finally:
        upstream.close()


@pytest.mark.parametrize(
    "body",
    [
        push_body(old="3" * 40),
        push_body(new="4" * 40),
        push_body(ref="refs/heads/dev"),
        push_body(ref="refs/tags/v1"),
        push_body(new="0" * 40),
        pkt(("1" * 40 + " " + "2" * 40 + " refs/heads/main").encode())
        + pkt(("3" * 40 + " " + "4" * 40 + " refs/heads/main").encode()) + b"0000",
        pkt(("1" * 40 + " " + "2" * 40 + " refs/heads/main").encode()),
        b"not-a-pkt-line",
        b"",
    ],
)
def test_push_rejects_extra_updates_deletes_or_mismatch(tmp_path, local_uid, body):
    upstream = FakeUpstream(result_response("git-receive-pack"))
    try:
        with _push_harness(tmp_path, local_uid, upstream) as h:
            resp = request(h.broker, post_request("git-receive-pack", body))
            assert resp.status in (400, 403), resp
            assert upstream.accepted == 0
    finally:
        upstream.close()


def test_push_success_is_single_use(tmp_path, local_uid):
    def respond(raw):
        if raw.startswith(b"GET "):
            return adv_response("git-receive-pack")
        return result_response("git-receive-pack")

    upstream = FakeUpstream(respond)
    body = push_body()
    try:
        with _push_harness(tmp_path, local_uid, upstream) as h:
            assert request(h.broker, get_request("git-receive-pack")).status == 200
            first = request(h.broker, post_request("git-receive-pack", body))
            assert first.status == 200
            assert first.body == b"0000"
            assert wait_for(lambda: len(upstream.requests) == 2)
            posts = [raw for raw in upstream.requests if raw.startswith(b"POST ")]
            assert len(posts) == 1
            method, target, headers, sent = parse_upstream(posts[0])
            assert method == "POST"
            assert target == "/alice/demo.git/git-receive-pack"
            assert headers["content-type"] == "application/x-git-receive-pack-request"
            assert headers["authorization"].startswith("Basic ")
            assert sent == body

            second = request(h.broker, post_request("git-receive-pack", body))
            assert second.status == 403
            assert len([raw for raw in upstream.requests if raw.startswith(b"POST ")]) == 1
    finally:
        upstream.close()


# ================================================================== 真实 Git capabilities


def test_push_accepts_standard_git_capabilities(tmp_path, local_uid):
    """真实 git push：NUL 后以单个空格开头，再接空格分隔的 capabilities。"""
    body = push_body(caps=" report-status object-format=sha1")
    upstream = FakeUpstream(result_response("git-receive-pack"))
    try:
        with _push_harness(tmp_path, local_uid, upstream) as h:
            resp = request(h.broker, post_request("git-receive-pack", body))
            assert resp.status == 200
            assert wait_for(lambda: len(upstream.requests) == 1)
            _method, _target, headers, sent = parse_upstream(upstream.requests[0])
            assert headers["authorization"].startswith("Basic ")
            assert sent == body
    finally:
        upstream.close()


def test_push_accepts_agent_capability(tmp_path, local_uid):
    body = push_body(
        caps=" report-status agent=git/2.43.0 object-format=sha1 side-band-64k")
    upstream = FakeUpstream(result_response("git-receive-pack"))
    try:
        with _push_harness(tmp_path, local_uid, upstream) as h:
            resp = request(h.broker, post_request("git-receive-pack", body))
            assert resp.status == 200
            assert wait_for(lambda: len(upstream.requests) == 1)
    finally:
        upstream.close()


def test_push_accepts_capabilities_without_leading_space(tmp_path, local_uid):
    body = push_body(caps="report-status side-band-64k")
    upstream = FakeUpstream(result_response("git-receive-pack"))
    try:
        with _push_harness(tmp_path, local_uid, upstream) as h:
            assert request(
                h.broker, post_request("git-receive-pack", body)).status == 200
    finally:
        upstream.close()


@pytest.mark.parametrize(
    "caps",
    [
        "  report-status",                      # 双前导空格：空白滥用
        " report-status  object-format=sha1",   # 中间双空格
        " report-status ",                      # 尾随空格
        " foo/bar",                             # 带斜杠的普通 token 不放宽
        " agent=git/",                          # 缺版本号
        " agent=git/v2",                        # 版本不是数字开头
        " agent=git/../x",                      # 版本以点开头
        " report-status\tobject-format=sha1",   # 制表符
    ],
)
def test_push_rejects_malformed_capabilities(tmp_path, local_uid, caps):
    body = push_body(caps=caps)
    upstream = FakeUpstream(result_response("git-receive-pack"))
    try:
        with _push_harness(tmp_path, local_uid, upstream) as h:
            resp = request(h.broker, post_request("git-receive-pack", body))
            assert resp.status == 403, resp
            assert upstream.accepted == 0
    finally:
        upstream.close()


# ================================================================== 流式预算 / 生命周期


def _adv_head(body):
    return (
        "HTTP/1.1 200 OK\r\n"
        "Content-Type: application/x-git-upload-pack-advertisement\r\n"
        "Content-Length: %d\r\n\r\n" % len(body)
    ).encode("ascii")


def test_large_response_streamed_with_shared_budget(tmp_path, local_uid):
    body = b"0" * 200_000
    upstream = FakeUpstream(http_response(body, kind="advertisement"))
    try:
        with Harness(tmp_path, local_uid, upstream, max_bytes=300_000) as h:
            resp = request(h.broker, get_request(), timeout=10.0)
            assert resp.status == 200
            assert resp.body == body
            assert h.broker.bytes_total == len(body)
    finally:
        upstream.close()


def test_streaming_stops_at_shared_budget(tmp_path, local_uid):
    body = b"0" * 200_000
    upstream = FakeUpstream(http_response(body, kind="advertisement"))
    try:
        with Harness(tmp_path, local_uid, upstream, max_bytes=100_000) as h:
            resp = request(h.broker, get_request(), timeout=10.0)
            assert resp.status == 502
            assert h.broker.bytes_total <= 100_000
    finally:
        upstream.close()


def test_connection_absolute_lifetime_enforced(tmp_path, local_uid):
    body = adv_body()
    upstream = FakeUpstream(parts=[(_adv_head(body), 0.0), (body, 5.0)])
    try:
        with Harness(
            tmp_path, local_uid, upstream,
            connection_lifetime=0.2, policy_refresh=10.0, io_timeout=5.0,
        ) as h:
            started = time.monotonic()
            resp = request(h.broker, get_request(), timeout=5.0)
            elapsed = time.monotonic() - started
            assert resp.status == 502
            assert elapsed < 3.0
    finally:
        upstream.close()


def test_cancel_closes_inflight_connection_and_workers(tmp_path, local_uid):
    body = adv_body()
    upstream = FakeUpstream(parts=[(_adv_head(body), 0.0), (body, 5.0)])
    harness = Harness(
        tmp_path, local_uid, upstream, connection_lifetime=10.0, io_timeout=5.0,
        policy_refresh=10.0,
    )
    client = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    try:
        harness.broker.__enter__()
        client.settimeout(2.0)
        client.connect(str(harness.broker.socket_path))
        client.sendall(get_request())
        assert wait_for(lambda: upstream.accepted == 1, timeout=3.0)
        harness.broker.cancel()
        raw = read_until_close(client, timeout=2.0)
        assert raw == b"" or raw.startswith(b"HTTP/1.1 502"), raw
        assert wait_for(
            lambda: not any(
                thread.is_alive() and thread.name.startswith("git-broker-")
                for thread in threading.enumerate()),
            timeout=2.0,
        )
    finally:
        client.close()
        harness.broker.cancel()
        upstream.close()


# ================================================================== 无 Git 执行面


def test_module_does_not_execute_git():
    source = inspect.getsource(git_broker)
    tree = ast.parse(source)
    imported = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            imported.update(alias.name.split(".")[0] for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module:
            imported.add(node.module.split(".")[0])
    assert "subprocess" not in imported
    for token in ("os.system", "os.exec", "os.popen", "Popen", "subprocess"):
        assert token not in source
    assert "ssl.create_default_context" in source
    assert "server_hostname" in source
    assert "egress.authorize_target" in source
    assert "egress.connect_pinned" in source
