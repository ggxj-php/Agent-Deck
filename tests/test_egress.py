"""任务出口（egress）的红测试：先落盘，由主会话代跑 ``pytest -q tests/test_egress.py``。

覆盖 Task 2「受控出口」里独立模块的验收点（不接入运行器、不碰生产）：

- ``deck/egress.py``：``authorize_target(host, port, policy) -> Endpoint`` 的严格
  ASCII 小写域规范化、仅显式允许完整域名 + 443、拒绝裸 IP / 通配 / 用户信息 /
  非 DNS 字符 / 自有域名 taffy.icu 及子域 / 内网 / 非全球地址 / IPv6 转换与特殊
  用途地址 / 自有 189.24.64.47、206.187.214.154（环境变量可再加，含 IPv6 黑名单）。
  双栈域名允许 A + 合法 AAAA 同时存在（PyPI / npm 需要），所有 A/AAAA 都必须是
  全球单播公网地址，且只从合法 A 里固定一个 IPv4；纯 IPv6 仍拒绝。所有 DNS 结果
  先全部校验再固定 IP，连接只用数字 sockaddr，绝不二次解析。
- ``EgressSession``：宿主侧任务专属 AF_UNIX socket（0600、chown 独立 uid）、
  SO_PEERCRED 验 uid、policy_provider() 实时刷新（异常即拒绝）、只接受严格有界
  的 HTTP CONNECT host:443、双向合计 100 MiB、每任务 3 并发、每连接 30 秒、任务
  取消 / 过期 / 撤权切断已有连接、限制头与 DNS 等待、不记录头/正文/凭据。
- ``deck/egress_bridge.py``：标准库最小独立脚本，固定 127.0.0.1:18080 →
  /run/taffy-egress.sock，不解析不决策策略，只设置 HTTPS_PROXY/https_proxy，
  子进程 argv 原样、不经 shell、透传 stdio 与退出码、退出回收，无宿主特权。

本文件只使用合成策略和 127.0.0.1 上的本地 socket，**不访问真实公网、真实用户、
付费 API**。systemd 命名空间级别的私网隔离（PrivateNetwork、无默认路由、setpriv
降权、桥接器不继承宿主特权）不在本文件里假装验证，它必须由独立的 systemd 集成
测试证明；这里只验证用户态策略、协议边界和本地 socket 行为。

下面是本文件验收的实现接口约定（实现必须满足；测试先于实现）：

``deck.egress``::

    resolve_addresses(host: str, port: int) -> list[(family, sockaddr)]
    peer_uid(conn) -> int                      # SO_PEERCRED，测试可替换
    authorize_target(host, port, policy) -> Endpoint
    connect_pinned(endpoint, timeout) -> socket # 数字 sockaddr，不二次解析
    Endpoint(host=..., port=..., address=..., family=..., sockaddr=...)
    EgressSession(socket_path, uid, policy_provider, *,
                  authorizer=authorize_target, max_connections=3,
                  max_bytes=100MiB, connection_lifetime=30.0,
                  policy_refresh=1.0, dns_timeout=8.0, header_timeout=5.0,
                  deadline=None)
        .socket_path  .bytes_total  .active_connections  .peak_connections
        .cancel()
    MAX_TUNNEL_BYTES == 100 * 1024 * 1024
    MAX_CONNECTIONS == 3
    CONNECTION_LIFETIME == 30.0
    DNS_TIMEOUT_SECONDS == 8.0                 # 冷解析实测 5.05s，留余量
    POLICY_TIMEOUT_SECONDS == 5.0              # 策略查询等待 min(5s, dns_timeout)

``deck.egress_bridge``::

    LISTEN_HOST == "127.0.0.1"
    LISTEN_PORT == 18080
    UPSTREAM_PATH == "/run/taffy-egress.sock"
    child_env(base=None, *, listen_host=LISTEN_HOST, listen_port=LISTEN_PORT) -> dict
    serve_connections(listener, upstream_path) -> None   # 阻塞 accept 循环
    main(argv=None, *, listen_host=LISTEN_HOST, listen_port=LISTEN_PORT,
         upstream=UPSTREAM_PATH) -> int

说明：``bytes_total`` 只统计 200 之后隧道内双向字节（不把 CONNECT 请求头算进
额度），这样 100 MiB 的「合计」口径可被精确断言。
"""
import ast
import dataclasses
import importlib.util
import logging
import os
import pathlib
import shutil
import socket
import stat
import struct
import sys
import tempfile
import threading
import time

import pytest

from deck import egress, egress_bridge
from deck.execution_policy import BASE_HOSTS

# 只用于合成 DNS 答案的、确实可全球路由的 IPv4（测试从不拨号）
PUBLIC_IP = "93.184.216.34"
PUBLIC_IP_2 = "1.1.1.1"
PUBLIC_IPV6 = "2606:4700:4700::1111"
OWNED_IP = "189.24.64.47"
OWNED_IP_2 = "206.187.214.154"
PEER_CRED_SIZE = struct.calcsize("3i")


# ---------------------------------------------------------------- 合成策略 / DNS


@dataclasses.dataclass(frozen=True)
class _Policy:
    """合成的 frozen 策略对象；生产上由 execution_policy 用服务端身份实时解析。"""

    network: str = "basic"
    allowed_hosts: tuple = ("example.com",)


def make_policy(network="basic", hosts=("example.com",)):
    return _Policy(network=network, allowed_hosts=tuple(hosts))


def v4(ip, port=443):
    return (socket.AF_INET, (ip, port))


def v6(ip, port=443):
    return (socket.AF_INET6, (ip, port, 0, 0))


def v4_mapped(ip, port=443):
    return (socket.AF_INET6, ("::ffff:" + ip, port, 0, 0))


def resolver_for(table):
    """合成解析器：记录每次查询，未登记的域名按 NXDOMAIN 抛 OSError。"""
    calls = []

    def resolve(host, port):
        calls.append((host, port))
        answers = table.get(host)
        if answers is None:
            raise OSError(-2, "Name or service not known")
        return list(answers)

    resolve.calls = calls
    return resolve


def install_resolver(monkeypatch, table):
    resolve = resolver_for(table)
    monkeypatch.setattr(egress, "resolve_addresses", resolve)
    return resolve


def install_any_resolver(monkeypatch, answers):
    """对任意域名都返回同一组合成答案：拒绝必须来自校验，而不是解析失败。"""
    calls = []

    def resolve(host, port):
        calls.append((host, port))
        return list(answers)

    resolve.calls = calls
    monkeypatch.setattr(egress, "resolve_addresses", resolve)
    return resolve


def state_provider(state, key="policy"):
    """可信闭包：按需返回当前策略；state["raise"] 时模拟查库异常。"""

    def provide():
        if state.get("raise"):
            raise RuntimeError("服务端身份/策略查询失败")
        return state[key]

    return provide


# ------------------------------------------------------------ 本地 socket 工具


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


@pytest.fixture
def local_uid():
    return _real_peer_uid()


@pytest.fixture
def short_socket_dir():
    """AF_UNIX 路径上限 108 字节；测试机 TMPDIR 很长时用 /tmp 下的短目录。"""
    directory = tempfile.mkdtemp(prefix="eg-")
    try:
        yield pathlib.Path(directory)
    finally:
        shutil.rmtree(directory, ignore_errors=True)


def _stat_view_uid(tmp_path, uid):
    """proot 假 root 会把真实 uid 映射成 0；用探针文件取同一套 stat 视角。"""
    probe = tmp_path / "owner-probe"
    probe.write_text("", encoding="utf-8")
    try:
        os.chown(str(probe), uid, -1)
    except OSError as exc:  # pragma: no cover - 权限模型不支持时明确跳过
        pytest.skip(f"当前环境不允许 chown 到预期 uid：{exc}")
    return os.lstat(str(probe)).st_uid


def connect_to(path, timeout=3.0):
    client = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    client.settimeout(timeout)
    client.connect(str(path))
    return client


def read_head(sock, limit=8192):
    sock.settimeout(3.0)
    data = b""
    while b"\r\n\r\n" not in data and len(data) < limit:
        try:
            chunk = sock.recv(1024)
        except (ConnectionResetError, ConnectionAbortedError):
            # 对端拒绝后直接 RST 也是合法结果（不要求一定回 4xx）
            break
        if not chunk:
            break
        data += chunk
    return data


def recv_exact(sock, size, timeout=3.0):
    sock.settimeout(timeout)
    chunks = []
    remaining = size
    while remaining > 0:
        chunk = sock.recv(remaining)
        if not chunk:
            raise AssertionError(f"连接提前关闭：还差 {remaining} 字节")
        chunks.append(chunk)
        remaining -= len(chunk)
    return b"".join(chunks)


def read_all(sock, timeout=2.0):
    sock.settimeout(timeout)
    chunks = []
    while True:
        try:
            chunk = sock.recv(65536)
        except (socket.timeout, ConnectionResetError):
            break
        if not chunk:
            break
        chunks.append(chunk)
    return b"".join(chunks)


def wait_closed(sock, timeout=3.0):
    """等对端关闭（收到 EOF / RST）。超时返回 False。"""
    deadline = time.monotonic() + timeout
    while True:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return False
        sock.settimeout(remaining)
        try:
            if not sock.recv(4096):
                return True
        except ConnectionResetError:
            return True
        except socket.timeout:
            return False


def wait_for(predicate, timeout=3.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.02)
    return False


def connect_request(host=b"example.com"):
    return (
        b"CONNECT " + host + b":443 HTTP/1.1\r\n"
        b"Host: " + host + b":443\r\n\r\n"
    )


def open_tunnel(session, upstream, host=b"example.com"):
    """客户端发 CONNECT，断言 200，并接住固定 IP 对应的本地假上游。"""
    client = connect_to(session.socket_path)
    client.sendall(connect_request(host))
    head = read_head(client)
    assert head.startswith(b"HTTP/1.1 200"), head
    peer = upstream.accept()
    return client, peer


class TcpUpstream:
    """127.0.0.1 上的本地 TCP 监听，冒充一个已固定 IP 的 443 目标。"""

    def __init__(self):
        self.sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self.sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self.sock.bind(("127.0.0.1", 0))
        self.sock.listen(8)
        self.sock.settimeout(5.0)
        self.addr = self.sock.getsockname()

    def endpoint(self, host="example.com"):
        return egress.Endpoint(
            host=host,
            port=443,
            address="127.0.0.1",
            family=socket.AF_INET,
            sockaddr=self.addr,
        )

    def accept(self, timeout=5.0):
        self.sock.settimeout(timeout)
        conn, _ = self.sock.accept()
        conn.settimeout(5.0)
        return conn

    def close(self):
        try:
            self.sock.close()
        except OSError:
            pass


def fake_authorizer(upstream):
    """测试用授权器：只认策略里的显式域名，命中后返回本地假上游的固定地址。"""

    def authorize(host, port, policy_obj):
        network = getattr(policy_obj, "network", "off")
        if network not in ("basic", "extended"):
            raise egress.EgressDenied("出口已关闭")
        allowed = getattr(policy_obj, "allowed_hosts", ())
        if not isinstance(allowed, tuple) or host not in allowed:
            raise egress.EgressDenied("目标未显式授权")
        return upstream.endpoint(host)

    return authorize


def session_at(tmp_path, name, uid, provider, **kwargs):
    return egress.EgressSession(str(tmp_path / name), uid, provider, **kwargs)


def _tcp_listener():
    listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    listener.bind(("127.0.0.1", 0))
    listener.listen(8)
    listener.settimeout(0.2)
    return listener


def _unix_upstream(tmp_path):
    path = str(tmp_path / "upstream.sock")
    server = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    server.bind(path)
    server.listen(8)
    server.settimeout(5.0)
    return server, path


def _free_port():
    probe = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        probe.bind(("127.0.0.1", 0))
        return probe.getsockname()[1]
    finally:
        probe.close()


# --------------------------------------------------------------- 限额常量口径


def test_limit_constants_match_requirements():
    assert egress.MAX_TUNNEL_BYTES == 100 * 1024 * 1024
    assert egress.MAX_CONNECTIONS == 3
    assert egress.CONNECTION_LIFETIME == 30.0


def test_default_timeouts_contract():
    """默认 DNS 等待 8 秒（冷解析实测 5.05s）；策略查询上限 5 秒；其余限额不变。"""
    assert egress.DNS_TIMEOUT_SECONDS == 8.0
    assert egress.POLICY_TIMEOUT_SECONDS == 5.0
    assert egress.BOUNDED_CALL_LIMIT == 8
    assert egress.MAX_CONNECTIONS == 3
    assert egress.CONNECTION_LIFETIME == 30.0


# ------------------------------------------------------- authorize_target 严格性


def test_authorize_normalizes_and_pins(tmp_path, monkeypatch):
    resolve = install_resolver(
        monkeypatch,
        {"example.com": [v4(PUBLIC_IP), v4(PUBLIC_IP_2)]},
    )

    endpoint = egress.authorize_target("Example.COM", 443, make_policy())

    assert endpoint.host == "example.com"
    assert endpoint.port == 443
    assert endpoint.family == socket.AF_INET
    assert endpoint.address in (PUBLIC_IP, PUBLIC_IP_2)
    assert endpoint.sockaddr == (endpoint.address, 443)
    # 只解析一次、用规范化后的域名解析
    assert resolve.calls == [("example.com", 443)]


def test_off_and_unknown_network_denied(tmp_path, monkeypatch):
    install_resolver(monkeypatch, {"example.com": [v4(PUBLIC_IP)]})
    for network in ("off", "disabled", "", None):
        with pytest.raises(egress.EgressDenied):
            egress.authorize_target("example.com", 443, make_policy(network))
    # 缺字段 / 不是策略对象：一律拒绝，不猜默认值
    with pytest.raises(egress.EgressDenied):
        egress.authorize_target("example.com", 443, object())
    # allowed_hosts 不是 tuple/list（比如字符串）：不能按子串放行
    with pytest.raises(egress.EgressDenied):
        egress.authorize_target(
            "example.com",
            443,
            _Policy(network="basic", allowed_hosts="example.com"),
        )


def test_host_syntax_and_allowlist(tmp_path, monkeypatch):
    # 任意域名都解析成功：拒绝只能来自域名/端口校验本身
    install_any_resolver(monkeypatch, [v4(PUBLIC_IP)])
    bad_hosts = (
        "",
        " ",
        "example.com.",
        ".example.com",
        "example..com",
        "-bad.example.com",
        "bad-.example.com",
        "exa_mple.com",
        "user@example.com",
        "example.com:443",
        "*.example.com",
        "*",
        "sub/example.com",
        "exa mple.com",
        "example.com\n",
        "example.com\x00",
        "例子.com",
        "a" * 64 + ".com",
        ".".join(["a" * 63] * 4),
    )
    for host in bad_hosts:
        with pytest.raises(egress.EgressDenied):
            egress.authorize_target(host, 443, make_policy("extended", (host,)))

    for port in (80, 0, 444, 4443, "443", None, True):
        with pytest.raises(egress.EgressDenied):
            egress.authorize_target("example.com", port, make_policy())

    # 显式允许的是完整域名：子域/父域都不算
    install_resolver(
        monkeypatch,
        {
            "example.com": [v4(PUBLIC_IP)],
            "sub.example.com": [v4(PUBLIC_IP)],
            "other.example.com": [v4(PUBLIC_IP)],
        },
    )
    with pytest.raises(egress.EgressDenied):
        egress.authorize_target("sub.example.com", 443, make_policy())
    with pytest.raises(egress.EgressDenied):
        egress.authorize_target("example.com", 443, make_policy(hosts=("sub.example.com",)))
    endpoint = egress.authorize_target("example.com", 443, make_policy("extended"))
    assert endpoint.host == "example.com"


def test_bare_ip_and_ipv6_literals_denied(tmp_path, monkeypatch):
    install_any_resolver(monkeypatch, [v4(PUBLIC_IP)])
    literals = (
        PUBLIC_IP,
        "[2606:2800:220:1:248:1893:25c8:1946]",
        "2606:2800:220:1:248:1893:25c8:1946",
        "::ffff:" + PUBLIC_IP,
        "127.0.0.1",
        "::1",
    )
    for literal in literals:
        with pytest.raises(egress.EgressDenied):
            egress.authorize_target(literal, 443, make_policy("extended", (literal,)))


def test_扩容后基础清单仍只精确匹配并且内网自有地址拒绝(tmp_path, monkeypatch):
    """扩容只增加精确 FQDN：清单内主机放行，未列子域 / 内网 / 自有地址照旧拒绝。

    真实 ``BASE_HOSTS`` 直接当策略清单用，确保扩容后下游 443、全答案校验和
    内网 / 自有地址拦截没有被放松。
    """
    assert 80 <= len(BASE_HOSTS) == len(set(BASE_HOSTS)) <= 120

    # 清单里的主机精确放行；它下面未列入的子域仍是「未授权目标」
    for host in (
        "www.bilibili.com",
        "cas-bridge.xethub.hf.co",
        "release-assets.githubusercontent.com",
    ):
        unlisted = "evil." + host
        install_resolver(
            monkeypatch,
            {host: [v4(PUBLIC_IP)], unlisted: [v4(PUBLIC_IP)]},
        )
        assert egress.authorize_target(
            host, 443, make_policy("basic", BASE_HOSTS)
        ).host == host
        with pytest.raises(egress.EgressDenied):
            egress.authorize_target(unlisted, 443, make_policy("basic", BASE_HOSTS))

    # 内网 / 回环 / 链路本地地址即使被策略显式列入也不能连
    private = {
        "intranet.example.com": [v4("10.0.0.5")],
        "loopback.example.com": [v4("127.0.0.1")],
        "metadata.example.com": [v4("169.254.169.254")],
        "private-v6.example.com": [v6("fd00::5")],
    }
    install_resolver(monkeypatch, private)
    for host in private:
        with pytest.raises(egress.EgressDenied):
            egress.authorize_target(
                host, 443, make_policy("basic", BASE_HOSTS + (host,))
            )

    # 自有基础设施 taffy.icu 及其子域始终拒绝，不能靠基础清单或扩展混进来
    assert "taffy.icu" not in BASE_HOSTS
    assert not any(host.endswith(".taffy.icu") for host in BASE_HOSTS)
    owned = {"taffy.icu": [v4(PUBLIC_IP)], "www.taffy.icu": [v4(PUBLIC_IP)]}
    install_resolver(monkeypatch, owned)
    for host in owned:
        with pytest.raises(egress.EgressDenied):
            egress.authorize_target(
                host, 443, make_policy("extended", BASE_HOSTS + (host,))
            )


def test_taffy_icu_and_subdomains_denied(tmp_path, monkeypatch):
    hosts = ("taffy.icu", "www.taffy.icu", "api.taffy.icu")
    install_any_resolver(monkeypatch, [v4(PUBLIC_IP)])
    for host in hosts:
        with pytest.raises(egress.EgressDenied):
            egress.authorize_target(host, 443, make_policy("extended", hosts))


def test_mixed_dns_denied(tmp_path, monkeypatch):
    """任何一条 DNS 答案不合格，整个目标就拒绝；不能先连第一条合格的。

    双栈域名里 A 合法但 AAAA 是内网 / 转换 / 文档 / 保留地址时，同样整体拒绝。
    """
    table = {
        "mixed-loopback.example.com": [v4(PUBLIC_IP), v4("127.0.0.1")],
        "mixed-private.example.com": [v4(PUBLIC_IP), v4("10.0.0.5")],
        "mixed-metadata.example.com": [v4(PUBLIC_IP), v4("169.254.169.254")],
        "mixed-fakeip.example.com": [v4(PUBLIC_IP), v4("198.18.0.5")],
        "mixed-ula-v6.example.com": [v4(PUBLIC_IP), v6("fd00::5")],
        "mixed-link-v6.example.com": [v4(PUBLIC_IP), v6("fe80::5")],
        "mixed-doc-v6.example.com": [v4(PUBLIC_IP), v6("2001:db8::5")],
        "mixed-6to4.example.com": [v4(PUBLIC_IP), v6("2002:c000:0204::1")],
        "mixed-toredo.example.com": [
            v4(PUBLIC_IP),
            v6("2001:0000:4136:e378:8000:63bf:3fff:fdd2"),
        ],
        "mixed-nat64.example.com": [v4(PUBLIC_IP), v6("64:ff9b::1.2.3.4")],
        "mixed-mapped.example.com": [v4(PUBLIC_IP), v4_mapped(PUBLIC_IP)],
        "mixed-zero.example.com": [v4(PUBLIC_IP), v4("0.0.0.0")],
    }
    install_resolver(monkeypatch, table)
    for host in table:
        with pytest.raises(egress.EgressDenied):
            egress.authorize_target(host, 443, make_policy("basic", (host,)))


def test_dual_stack_public_aaaa_allowed_pins_ipv4(tmp_path, monkeypatch):
    """PyPI / npm 这类双栈域名：A + 合法 AAAA 都必须通过校验，最终只固定 IPv4。"""
    host = "dual.example.com"
    install_resolver(monkeypatch, {host: [v4(PUBLIC_IP), v6(PUBLIC_IPV6)]})
    endpoint = egress.authorize_target(host, 443, make_policy("basic", (host,)))
    assert endpoint.family == socket.AF_INET
    assert endpoint.address == PUBLIC_IP
    assert endpoint.sockaddr == (PUBLIC_IP, 443)


def test_pure_ipv6_still_denied(tmp_path, monkeypatch):
    """只有 AAAA、没有 A 的域名仍然拒绝：出口只固定 IPv4。"""
    host = "v6only.example.com"
    install_resolver(monkeypatch, {host: [v6(PUBLIC_IPV6)]})
    with pytest.raises(egress.EgressDenied):
        egress.authorize_target(host, 443, make_policy("extended", (host,)))


def test_config_banned_ipv6_denied(tmp_path, monkeypatch):
    """环境配置的 IPv6 黑名单也要生效；未配置时同一双栈目标可固定 IPv4。"""
    host = "dual-banned.example.com"
    monkeypatch.setenv("TAFFY_EGRESS_BANNED_IPS", PUBLIC_IPV6)
    install_resolver(monkeypatch, {host: [v4(PUBLIC_IP), v6(PUBLIC_IPV6)]})
    with pytest.raises(egress.EgressDenied):
        egress.authorize_target(host, 443, make_policy("basic", (host,)))

    monkeypatch.delenv("TAFFY_EGRESS_BANNED_IPS")
    install_resolver(monkeypatch, {host: [v4(PUBLIC_IP), v6(PUBLIC_IPV6)]})
    endpoint = egress.authorize_target(host, 443, make_policy("basic", (host,)))
    assert endpoint.address == PUBLIC_IP


def test_ipv6_and_owned_hosts_denied(tmp_path, monkeypatch):
    table = {
        "v6.example.com": [v6("2606:2800:220:1:248:1893:25c8:1946")],
        "mapped.example.com": [v4_mapped(PUBLIC_IP)],
        "owned1.example.com": [v4(OWNED_IP)],
        "owned2.example.com": [v4(OWNED_IP_2)],
    }
    install_resolver(monkeypatch, table)
    for host in table:
        with pytest.raises(egress.EgressDenied):
            egress.authorize_target(host, 443, make_policy("extended", (host,)))

    # 环境可追加禁地址（部署侧配置），必须是逗号分隔的 IP
    monkeypatch.setenv("TAFFY_EGRESS_BANNED_IPS", "8.8.4.4, 2606:4700::1")
    install_resolver(monkeypatch, {"extra.example.com": [v4("8.8.4.4")]})
    with pytest.raises(egress.EgressDenied):
        egress.authorize_target("extra.example.com", 443, make_policy("basic", ("extra.example.com",)))

    # 未配置时同一地址正常放行，证明拒绝来自环境禁名单
    monkeypatch.delenv("TAFFY_EGRESS_BANNED_IPS")
    install_resolver(monkeypatch, {"extra.example.com": [v4("8.8.4.4")]})
    endpoint = egress.authorize_target("extra.example.com", 443, make_policy("basic", ("extra.example.com",)))
    assert endpoint.address == "8.8.4.4"


def test_special_purpose_addresses_denied(tmp_path, monkeypatch):
    special = (
        "0.0.0.0",
        "10.0.0.1",
        "100.64.0.1",
        "127.0.0.1",
        "169.254.169.254",
        "172.16.0.1",
        "192.168.1.1",
        "192.0.0.1",
        "198.18.0.1",
        "198.51.100.7",
        "203.0.113.7",
        "224.0.0.1",
        "240.0.0.1",
        "255.255.255.255",
    )
    table = {}
    for index, ip in enumerate(special):
        host = f"sp{index}.example.com"
        table[host] = [v4(ip)]
    install_resolver(monkeypatch, table)
    for host in table:
        with pytest.raises(egress.EgressDenied):
            egress.authorize_target(host, 443, make_policy("extended", (host,)))


def test_connect_uses_pinned_numeric_sockaddr(tmp_path, monkeypatch):
    """授权后只按数字 sockaddr 连接；socket.getaddrinfo 再被调用就失败。"""
    upstream = TcpUpstream()
    endpoint = upstream.endpoint()

    def no_second_resolution(*args, **kwargs):
        raise AssertionError("固定 IP 后不允许再次解析 DNS")

    monkeypatch.setattr(socket, "getaddrinfo", no_second_resolution)
    try:
        conn = egress.connect_pinned(endpoint, timeout=2.0)
        assert endpoint.sockaddr == upstream.addr
        peer = upstream.accept()
        conn.sendall(b"ping")
        assert recv_exact(peer, 4) == b"ping"
        conn.close()
        peer.close()
    finally:
        upstream.close()


def test_direct_connection_denied(tmp_path, local_uid, monkeypatch):
    install_any_resolver(monkeypatch, [v4(PUBLIC_IP)])

    # 1) 授权入口不接受裸 IP（直连语义），即使策略显式列了它
    for literal in (PUBLIC_IP, "[2606:2800:220:1:248:1893:25c8:1946]", "::ffff:" + PUBLIC_IP):
        with pytest.raises(egress.EgressDenied):
            egress.authorize_target(literal, 443, make_policy("extended", (literal,)))

    # 2) 网关只接受 CONNECT：GET / 与 SOCKS 之类直连协议一律拒绝，且不拨上游
    upstream = TcpUpstream()
    try:
        with session_at(
            tmp_path,
            "direct.sock",
            local_uid,
            state_provider({"policy": make_policy()}),
            authorizer=fake_authorizer(upstream),
            header_timeout=0.5,
            connection_lifetime=5.0,
        ) as session:
            for raw in (
                b"GET / HTTP/1.1\r\nHost: example.com\r\n\r\n",
                b"POST / HTTP/1.1\r\nHost: example.com\r\nContent-Length: 0\r\n\r\n",
                b"\x05\x01\x00",
            ):
                client = connect_to(session.socket_path)
                try:
                    client.sendall(raw)
                except OSError:
                    pass
                head = read_head(client)
                assert not head.startswith(b"HTTP/1.1 200"), head
                client.close()
        upstream.sock.settimeout(0.2)
        with pytest.raises(socket.timeout):
            upstream.sock.accept()
    finally:
        upstream.close()


# ------------------------------------------------------------- EgressSession 外壳


def test_socket_created_0600_and_chowned(tmp_path, local_uid):
    path = tmp_path / "egress.sock"
    with session_at(tmp_path, "egress.sock", local_uid, state_provider({"policy": make_policy()})):
        info = os.lstat(str(path))
        assert stat.S_ISSOCK(info.st_mode)
        assert stat.S_IMODE(info.st_mode) == 0o600
        assert info.st_uid == _stat_view_uid(tmp_path, local_uid)
    assert not os.path.exists(str(path))


def test_socket_path_refuses_existing_non_socket(tmp_path, local_uid):
    path = tmp_path / "egress.sock"
    path.write_text("not a socket", encoding="utf-8")
    with pytest.raises(egress.EgressDenied):
        with session_at(tmp_path, "egress.sock", local_uid, state_provider({"policy": make_policy()})):
            pass
    assert path.read_text(encoding="utf-8") == "not a socket"

    target = tmp_path / "link-target"
    target.write_text("", encoding="utf-8")
    link = tmp_path / "egress-link.sock"
    link.symlink_to(target)
    with pytest.raises(egress.EgressDenied):
        with session_at(tmp_path, "egress-link.sock", local_uid, state_provider({"policy": make_policy()})):
            pass


def test_uid_and_provider_validation(tmp_path, local_uid):
    bad_uids = (None, -1, True, "0", 1.5)
    for index, bad_uid in enumerate(bad_uids):
        with pytest.raises(egress.EgressDenied):
            with session_at(
                tmp_path, f"bad-uid-{index}.sock", bad_uid, state_provider({"policy": make_policy()})
            ):
                pass
    for index, bad_provider in enumerate((None, 1, "policy")):
        with pytest.raises(egress.EgressDenied):
            with session_at(tmp_path, f"bad-provider-{index}.sock", local_uid, bad_provider):
                pass


def test_peer_uid_mismatch_denied(tmp_path, local_uid, monkeypatch):
    """SO_PEERCRED 里的 uid 与任务 uid 不一致：直接拒绝（RST 或 403 均可），
    不建上下游、不触发授权、不计任何字节。"""
    monkeypatch.setattr(egress, "peer_uid", lambda conn: local_uid + 1)
    authorized = []

    def must_not_authorize(host, port, policy_obj):
        authorized.append(host)
        raise egress.EgressDenied("uid 不符时不应走到授权")

    upstream = TcpUpstream()
    try:
        with session_at(
            tmp_path,
            "uid.sock",
            local_uid,
            state_provider({"policy": make_policy()}),
            authorizer=must_not_authorize,
            header_timeout=0.5,
            connection_lifetime=5.0,
        ) as session:
            client = connect_to(session.socket_path)
            client.sendall(connect_request())
            head = read_head(client)
            # 允许两种拒绝形态：无响应直接断开（RST/EOF），或明确的 403
            assert not head.startswith(b"HTTP/1.1 200"), head
            if head:
                assert head.startswith(b"HTTP/1.1 403"), head
            client.close()
            assert wait_for(lambda: session.active_connections == 0)
            assert session.peak_connections == 0
            assert session.bytes_total == 0
            assert authorized == [], "uid 不符时不得进入授权 / 上游连接"
            upstream.sock.settimeout(0.2)
            with pytest.raises(socket.timeout):
                upstream.sock.accept()
    finally:
        upstream.close()


# --------------------------------------------------------------- 正常隧道 / 计量


def test_connect_tunnel_forwards_bytes_and_meters(tmp_path, local_uid):
    upstream = TcpUpstream()
    try:
        with session_at(
            tmp_path,
            "tunnel.sock",
            local_uid,
            state_provider({"policy": make_policy()}),
            authorizer=fake_authorizer(upstream),
            connection_lifetime=5.0,
            policy_refresh=0.2,
        ) as session:
            client, peer = open_tunnel(session, upstream)

            # 隧道内容原样双向转发，不解析正文（假装是 TLS 记录/二进制）
            payload = b"\x16\x03\x01" + bytes(range(64))
            client.sendall(payload)
            assert recv_exact(peer, len(payload)) == payload
            reply = b"\x17\x03\x03" + b"x" * 32
            peer.sendall(reply)
            assert recv_exact(client, len(reply)) == reply
            assert wait_for(lambda: session.bytes_total == len(payload) + len(reply))

            client.close()
            peer.close()
    finally:
        upstream.close()


# ------------------------------------------------------------- 协议边界 / 畸形


def test_malformed_connect_requests(tmp_path, local_uid):
    upstream = TcpUpstream()
    try:
        with session_at(
            tmp_path,
            "malformed.sock",
            local_uid,
            state_provider({"policy": make_policy()}),
            authorizer=fake_authorizer(upstream),
            header_timeout=0.5,
            connection_lifetime=5.0,
        ) as session:
            bad_requests = (
                b"CONNECT example.com:80 HTTP/1.1\r\n\r\n",
                b"CONNECT example.com:4430 HTTP/1.1\r\n\r\n",
                b"CONNECT example.com:0443 HTTP/1.1\r\n\r\n",
                b"CONNECT example.com:443 HTTP/2.0\r\n\r\n",
                b"CONNECT example.com:443\r\n\r\n",
                b"CONNECT  example.com:443 HTTP/1.1\r\n\r\n",
                b"CONNECT example.com:443 HTTP/1.1 extra\r\n\r\n",
                b"CONNECT user@example.com:443 HTTP/1.1\r\n\r\n",
                b"CONNECT https://example.com:443 HTTP/1.1\r\n\r\n",
                b"CONNECT /path HTTP/1.1\r\n\r\n",
                b"CONNECT example.com:443 HTTP/1.1\r\nContent-Length: 4\r\n\r\nbody",
                b"\x00\x01\x02\x03 not http at all",
            )
            for raw in bad_requests:
                client = connect_to(session.socket_path)
                try:
                    client.sendall(raw)
                except OSError:
                    pass
                head = read_head(client)
                assert not head.startswith(b"HTTP/1.1 200"), (raw, head)
                client.close()
        upstream.sock.settimeout(0.2)
        with pytest.raises(socket.timeout):
            upstream.sock.accept()
    finally:
        upstream.close()


def test_header_limits(tmp_path, local_uid):
    upstream = TcpUpstream()
    try:
        with session_at(
            tmp_path,
            "headers.sock",
            local_uid,
            state_provider({"policy": make_policy()}),
            authorizer=fake_authorizer(upstream),
            header_timeout=0.3,
            connection_lifetime=5.0,
        ) as session:
            cases = (
                # 超大单头
                b"CONNECT example.com:443 HTTP/1.1\r\nX-Big: " + b"a" * 9000 + b"\r\n\r\n",
                # 头行数过多
                b"CONNECT example.com:443 HTTP/1.1\r\n"
                + b"".join(b"X-A: 1\r\n" for _ in range(40))
                + b"\r\n",
                # 一直不出现空行
                b"CONNECT example.com:443 HTTP/1.1\r\nHost: example.com",
            )
            for raw in cases:
                client = connect_to(session.socket_path)
                try:
                    client.sendall(raw)
                except OSError:
                    pass
                head = read_head(client)
                assert not head.startswith(b"HTTP/1.1 200"), (raw[:40], head)
                client.close()
        upstream.sock.settimeout(0.2)
        with pytest.raises(socket.timeout):
            upstream.sock.accept()
    finally:
        upstream.close()


def test_header_read_deadline_is_absolute(tmp_path, local_uid):
    """请求头读取用绝对 deadline：慢速滴字节不能在每次 recv 时重新续满超时。"""
    upstream = TcpUpstream()
    try:
        with session_at(
            tmp_path,
            "drip.sock",
            local_uid,
            state_provider({"policy": make_policy()}),
            authorizer=fake_authorizer(upstream),
            header_timeout=0.2,
            connection_lifetime=5.0,
        ) as session:
            client = connect_to(session.socket_path, timeout=5.0)
            started = time.monotonic()
            detected = None
            try:
                client.sendall(b"CONNECT example.com:443 HTTP/1.1\r\nX-Drip: ")
                for _ in range(16):
                    time.sleep(0.1)
                    client.sendall(b"a")
            except OSError:
                detected = time.monotonic() - started
            head = read_head(client)
            if detected is None:
                detected = time.monotonic() - started
            assert not head.startswith(b"HTTP/1.1 200"), head
            assert detected < 1.2, detected
            client.close()
        upstream.sock.settimeout(0.2)
        with pytest.raises(socket.timeout):
            upstream.sock.accept()
    finally:
        upstream.close()


# ------------------------------------------------------- 限额 / 并发 / 撤权 / 取消


def test_limit_and_revoke(tmp_path, local_uid):
    internal = b"A" * 64
    upstream = TcpUpstream()
    state = {"policy": make_policy()}
    try:
        with session_at(
            tmp_path,
            "limit.sock",
            local_uid,
            state_provider(state),
            authorizer=fake_authorizer(upstream),
            max_bytes=16,
            policy_refresh=0.05,
            connection_lifetime=5.0,
        ) as session:
            client, peer = open_tunnel(session, upstream)
            try:
                client.sendall(internal)
            except OSError:
                pass
            forwarded = read_all(peer)
            assert forwarded == b"A" * 16
            assert session.bytes_total == 16
            assert wait_closed(client)

            # 撤权后新连接立即拒绝
            state["policy"] = make_policy("off")
            client2 = connect_to(session.socket_path)
            client2.sendall(connect_request())
            head = read_head(client2)
            assert not head.startswith(b"HTTP/1.1 200"), head
            client2.close()
            peer.close()
    finally:
        upstream.close()


def test_connection_cap(tmp_path, local_uid):
    upstream = TcpUpstream()
    try:
        with session_at(
            tmp_path,
            "cap.sock",
            local_uid,
            state_provider({"policy": make_policy()}),
            authorizer=fake_authorizer(upstream),
            max_connections=1,
            connection_lifetime=5.0,
            policy_refresh=0.2,
        ) as session:
            client1, peer1 = open_tunnel(session, upstream)
            assert session.peak_connections == 1

            client2 = connect_to(session.socket_path)
            client2.sendall(connect_request())
            head = read_head(client2)
            assert head.startswith(b"HTTP/1.1 503"), head
            client2.close()

            client1.close()
            peer1.close()
            assert wait_for(lambda: session.active_connections == 0)

            client3, peer3 = open_tunnel(session, upstream)
            client3.close()
            peer3.close()
    finally:
        upstream.close()


def test_concurrent_total_limit(short_socket_dir, local_uid):
    """并发连接共享同一个任务总额度：两个连接同时灌数据，合计转发不超过上限。"""
    upstream = TcpUpstream()
    try:
        with session_at(
            short_socket_dir,
            "s.sock",
            local_uid,
            state_provider({"policy": make_policy()}),
            authorizer=fake_authorizer(upstream),
            max_bytes=16,
            max_connections=2,
            policy_refresh=0.2,
            connection_lifetime=5.0,
        ) as session:
            clients = []
            peers = []
            for _ in range(2):
                client, peer = open_tunnel(session, upstream)
                clients.append(client)
                peers.append(peer)
            for client in clients:
                try:
                    client.sendall(b"B" * 64)
                except OSError:
                    pass
            forwarded = [read_all(peer, timeout=2.0) for peer in peers]
            total = sum(len(chunk) for chunk in forwarded)
            assert total == 16, [len(chunk) for chunk in forwarded]
            assert session.bytes_total == 16
            for client in clients:
                client.close()
            for peer in peers:
                peer.close()
    finally:
        upstream.close()


def test_concurrent_admission_respects_cap(tmp_path, local_uid):
    """并发 CONNECT 的准入必须是原子的：max_connections=1 时只能成功一个。"""
    upstream = TcpUpstream()
    try:
        with session_at(
            tmp_path,
            "admit.sock",
            local_uid,
            state_provider({"policy": make_policy()}),
            authorizer=fake_authorizer(upstream),
            max_connections=1,
            policy_refresh=0.2,
            connection_lifetime=5.0,
        ) as session:
            guard = threading.Lock()
            clients = []
            results = []

            def attempt():
                client = connect_to(session.socket_path)
                try:
                    client.sendall(connect_request())
                    head = read_head(client)
                except OSError:
                    head = b""
                with guard:
                    clients.append(client)
                    results.append(head)

            threads = [threading.Thread(target=attempt) for _ in range(6)]
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join(5.0)
            assert all(not thread.is_alive() for thread in threads)
            established = [head for head in results if head.startswith(b"HTTP/1.1 200")]
            refused = [head for head in results if not head.startswith(b"HTTP/1.1 200")]
            assert len(established) == 1, results
            assert session.peak_connections == 1
            for head in refused:
                assert head.startswith(b"HTTP/1.1 503"), head
            for client in clients:
                client.close()
    finally:
        upstream.close()


def test_connection_lifetime(tmp_path, local_uid):
    upstream = TcpUpstream()
    try:
        with session_at(
            tmp_path,
            "lifetime.sock",
            local_uid,
            state_provider({"policy": make_policy()}),
            authorizer=fake_authorizer(upstream),
            connection_lifetime=0.25,
            policy_refresh=0.05,
        ) as session:
            client, peer = open_tunnel(session, upstream)
            assert wait_closed(peer, 2.0)
            assert wait_closed(client, 2.0)
            assert wait_for(lambda: session.active_connections == 0, 2.0)
    finally:
        upstream.close()


def test_policy_revocation_cuts_existing_tunnel(tmp_path, local_uid):
    upstream = TcpUpstream()
    state = {"policy": make_policy()}
    try:
        with session_at(
            tmp_path,
            "revoke.sock",
            local_uid,
            state_provider(state),
            authorizer=fake_authorizer(upstream),
            policy_refresh=0.05,
            connection_lifetime=5.0,
        ) as session:
            client, peer = open_tunnel(session, upstream)
            state["policy"] = make_policy("off")
            assert wait_closed(peer, 3.0)
            assert wait_closed(client, 3.0)
            assert wait_for(lambda: session.active_connections == 0)
    finally:
        upstream.close()


def test_provider_exception_cuts_existing_tunnel(short_socket_dir, local_uid):
    upstream = TcpUpstream()
    state = {"policy": make_policy()}
    try:
        with session_at(
            short_socket_dir,
            "p.sock",
            local_uid,
            state_provider(state),
            authorizer=fake_authorizer(upstream),
            policy_refresh=0.05,
            connection_lifetime=5.0,
        ) as session:
            client, peer = open_tunnel(session, upstream)
            state["raise"] = True
            assert wait_closed(peer, 3.0)
            assert wait_closed(client, 3.0)
            # 抛异常期间的新连接也拒绝
            client2 = connect_to(session.socket_path)
            client2.sendall(connect_request())
            head = read_head(client2)
            assert not head.startswith(b"HTTP/1.1 200"), head
            client2.close()
    finally:
        upstream.close()


def test_cancel_and_expiry_cut_tunnels(tmp_path, local_uid):
    upstream = TcpUpstream()
    path = tmp_path / "cancel.sock"
    session = egress.EgressSession(
        str(path),
        local_uid,
        state_provider({"policy": make_policy()}),
        authorizer=fake_authorizer(upstream),
        connection_lifetime=10.0,
        policy_refresh=0.2,
    )
    session.__enter__()
    try:
        client, peer = open_tunnel(session, upstream)
        session.cancel()
        assert wait_closed(client, 2.0)
        assert wait_closed(peer, 2.0)
        assert not os.path.exists(str(path))
    finally:
        session.__exit__(None, None, None)

    # 任务过期：deadline 到点后切断已有连接
    upstream2 = TcpUpstream()
    try:
        with session_at(
            tmp_path,
            "deadline.sock",
            local_uid,
            state_provider({"policy": make_policy()}),
            authorizer=fake_authorizer(upstream2),
            connection_lifetime=10.0,
            policy_refresh=0.2,
            deadline=time.monotonic() + 0.3,
        ) as live_session:
            client, peer = open_tunnel(live_session, upstream2)
            assert wait_closed(peer, 2.0)
            assert wait_closed(client, 2.0)
    finally:
        upstream2.close()


def test_dns_wait_is_bounded(tmp_path, local_uid, monkeypatch):
    """DNS 卡住时必须按 dns_timeout 快速拒绝，不能拖到解析自然结束。"""

    def slow_resolve(host, port):
        time.sleep(0.5)
        raise OSError(-2, "slow resolver")

    monkeypatch.setattr(egress, "resolve_addresses", slow_resolve)
    with session_at(
        tmp_path,
        "dns.sock",
        local_uid,
        state_provider({"policy": make_policy()}),
        dns_timeout=0.05,
        header_timeout=1.0,
    ) as session:
        client = connect_to(session.socket_path)
        started = time.monotonic()
        client.sendall(connect_request())
        head = read_head(client)
        elapsed = time.monotonic() - started
        assert elapsed < 0.4, elapsed
        assert not head.startswith(b"HTTP/1.1 200"), head
        client.close()


def test_policy_wait_capped_by_min(tmp_path, local_uid, monkeypatch):
    """策略查询等待 = min(5s, dns_timeout)：显式小超时优先，5 秒上限仍生效。"""

    def slow_provider():
        time.sleep(0.5)
        return make_policy()

    upstream = TcpUpstream()
    try:
        # 1) 显式传入更小的 dns_timeout：策略等待必须跟着变小
        with session_at(
            tmp_path,
            "policy-min.sock",
            local_uid,
            slow_provider,
            authorizer=fake_authorizer(upstream),
            dns_timeout=0.1,
            header_timeout=1.0,
        ) as session:
            client = connect_to(session.socket_path)
            started = time.monotonic()
            client.sendall(connect_request())
            head = read_head(client)
            elapsed = time.monotonic() - started
            client.close()
            assert not head.startswith(b"HTTP/1.1 200"), head
            assert elapsed < 0.5, elapsed

        # 2) 5 秒上限：dns_timeout 很大时也要被上限截断。为免测试等 5 秒，把上限
        #    常量调小，验证实现是动态取 min(POLICY_TIMEOUT_SECONDS, dns_timeout)，
        #    而不是只看 dns_timeout。
        monkeypatch.setattr(egress, "POLICY_TIMEOUT_SECONDS", 0.05, raising=False)
        with session_at(
            tmp_path,
            "policy-cap.sock",
            local_uid,
            slow_provider,
            authorizer=fake_authorizer(upstream),
            dns_timeout=5.0,
            header_timeout=1.0,
        ) as session:
            client = connect_to(session.socket_path)
            started = time.monotonic()
            client.sendall(connect_request())
            head = read_head(client)
            elapsed = time.monotonic() - started
            client.close()
            assert not head.startswith(b"HTTP/1.1 200"), head
            assert elapsed < 0.4, elapsed
    finally:
        upstream.close()


def test_policy_provider_is_live(tmp_path, local_uid):
    """provider 每次 CONNECT 都重新取策略：先离线拒绝，授权后同一会话可用。"""
    upstream = TcpUpstream()
    state = {"policy": make_policy("off")}
    try:
        with session_at(
            tmp_path,
            "live.sock",
            local_uid,
            state_provider(state),
            authorizer=fake_authorizer(upstream),
            connection_lifetime=5.0,
            policy_refresh=0.2,
        ) as session:
            client = connect_to(session.socket_path)
            client.sendall(connect_request())
            assert not read_head(client).startswith(b"HTTP/1.1 200")
            client.close()

            state["policy"] = make_policy()
            client2, peer2 = open_tunnel(session, upstream)
            client2.close()
            peer2.close()
    finally:
        upstream.close()


# --------------------------------------------------------------- 不记录敏感内容


def test_headers_and_payload_not_logged(tmp_path, local_uid, caplog):
    caplog.set_level(logging.DEBUG, logger="deck.egress")
    secret_header = "Basic c2VjcmV0LXRva2VuLTEyMw=="
    secret_payload = b"secret-body-should-never-be-logged"
    upstream = TcpUpstream()
    try:
        with session_at(
            tmp_path,
            "nolog.sock",
            local_uid,
            state_provider({"policy": make_policy()}),
            authorizer=fake_authorizer(upstream),
            connection_lifetime=5.0,
            policy_refresh=0.2,
        ) as session:
            # 被拒绝的请求带着认证头：也不能把头部写进日志
            denied = connect_to(session.socket_path)
            denied.sendall(
                b"CONNECT blocked.example.com:443 HTTP/1.1\r\n"
                b"Proxy-Authorization: " + secret_header.encode("ascii") + b"\r\n\r\n"
            )
            assert not read_head(denied).startswith(b"HTTP/1.1 200")
            denied.close()

            # 已建立隧道里的正文也不能写进日志
            client, peer = open_tunnel(session, upstream)
            client.sendall(secret_payload)
            assert recv_exact(peer, len(secret_payload)) == secret_payload
            client.close()
            peer.close()
    finally:
        upstream.close()

    logged = caplog.text
    assert "c2VjcmV0LXRva2VuLTEyMw" not in logged
    assert secret_payload.decode("ascii") not in logged
    assert "Proxy-Authorization: Basic" not in logged


# ------------------------------------------------------------- egress_bridge.py


def test_bridge_fixed_defaults():
    assert egress_bridge.LISTEN_HOST == "127.0.0.1"
    assert egress_bridge.LISTEN_PORT == 18080
    assert egress_bridge.UPSTREAM_PATH == "/run/taffy-egress.sock"


def test_bridge_child_env():
    env = egress_bridge.child_env(
        {"PATH": "/usr/bin", "HOME": "/tmp"},
        listen_host=egress_bridge.LISTEN_HOST,
        listen_port=18080,
    )
    assert env["HTTPS_PROXY"] == "http://127.0.0.1:18080"
    assert env["https_proxy"] == "http://127.0.0.1:18080"
    assert env["PATH"] == "/usr/bin"
    assert env["HOME"] == "/tmp"


def test_bridge_child_argv_verbatim_and_exit_code(tmp_path, capfd):
    port = _free_port()
    child = [
        sys.executable,
        "-c",
        (
            "import os, sys\n"
            "print(os.environ.get('HTTPS_PROXY'))\n"
            "print(os.environ.get('https_proxy'))\n"
            "print(repr(sys.argv[1:]))\n"
            "sys.exit(7)\n"
        ),
        "a b",
        "$(echo pwned)",
    ]
    code = egress_bridge.main(
        child,
        listen_host="127.0.0.1",
        listen_port=port,
        upstream=str(tmp_path / "missing.sock"),
    )
    captured = capfd.readouterr()
    assert code == 7
    assert captured.out.count(f"http://127.0.0.1:{port}") == 2
    # 两个参数原样到达子进程：不按 shell 拆词、不做命令替换
    assert "['a b', '$(echo pwned)']" in captured.out


def test_bridge_without_child_argv():
    assert egress_bridge.main([]) == 2


def test_bridge_relays_without_parsing_and_disconnect(tmp_path):
    upstream_server, upstream_path = _unix_upstream(tmp_path)
    listener = _tcp_listener()
    worker = threading.Thread(
        target=egress_bridge.serve_connections,
        args=(listener, upstream_path),
        daemon=True,
    )
    worker.start()
    try:
        client = socket.create_connection(listener.getsockname(), timeout=3.0)
        client.settimeout(3.0)
        up_conn, _ = upstream_server.accept()
        up_conn.settimeout(3.0)

        raw = b"CONNECT example.com:443 HTTP/1.1\r\nHost: example.com:443\r\n\r\nbinary\x00\xff"
        client.sendall(raw)
        assert recv_exact(up_conn, len(raw)) == raw  # 桥不解析、不改写

        reply = b"HTTP/1.1 200 Connection Established\r\n\r\n"
        up_conn.sendall(reply)
        assert recv_exact(client, len(reply)) == reply

        # 上游（网关）断开 → 客户端被断开，桥本身不退出
        up_conn.close()
        assert wait_closed(client)

        # 压根不是 HTTP 的字节也原样转发：证明桥不决策策略
        client2 = socket.create_connection(listener.getsockname(), timeout=3.0)
        client2.settimeout(3.0)
        up2, _ = upstream_server.accept()
        up2.settimeout(3.0)
        weird = b"\x05\x01\x00totally-not-connect"
        client2.sendall(weird)
        assert recv_exact(up2, len(weird)) == weird
        client2.close()
        assert wait_closed(up2)
    finally:
        listener.close()
        upstream_server.close()
        worker.join(3.0)
    assert not worker.is_alive()


def test_bridge_to_session_roundtrip(tmp_path, local_uid):
    """桥接器只转发；CONNECT 判定、限额和固定 IP 都在宿主出口会话里。"""
    upstream = TcpUpstream()
    listener = _tcp_listener()
    session_path = tmp_path / "egress.sock"
    try:
        with egress.EgressSession(
            str(session_path),
            local_uid,
            state_provider({"policy": make_policy()}),
            authorizer=fake_authorizer(upstream),
            connection_lifetime=5.0,
            policy_refresh=0.2,
        ) as session:
            worker = threading.Thread(
                target=egress_bridge.serve_connections,
                args=(listener, session.socket_path),
                daemon=True,
            )
            worker.start()
            try:
                client = socket.create_connection(listener.getsockname(), timeout=3.0)
                client.settimeout(3.0)
                client.sendall(connect_request())
                assert read_head(client).startswith(b"HTTP/1.1 200")
                peer = upstream.accept()

                client.sendall(b"hello")
                assert recv_exact(peer, 5) == b"hello"
                peer.sendall(b"world")
                assert recv_exact(client, 5) == b"world"

                client.close()
                peer.close()
            finally:
                listener.close()
                worker.join(3.0)
            assert not worker.is_alive()
    finally:
        upstream.close()


def test_bridge_is_standalone_stdlib_script():
    """/opt/egress_bridge.py 用 /usr/bin/python3 -I 直跑：无相对导入、仅标准库、
    不调用任何提权 / 宿主特权系统调用。"""
    path = os.path.join(os.path.dirname(egress_bridge.__file__), "egress_bridge.py")
    with open(path, encoding="utf-8") as handle:
        source = handle.read()

    spec = importlib.util.spec_from_file_location("taffy_egress_bridge_standalone", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    assert callable(module.main)

    tree = ast.parse(source)
    allowed = {
        "collections",
        "contextlib",
        "errno",
        "os",
        "select",
        "selectors",
        "signal",
        "socket",
        "subprocess",
        "sys",
        "threading",
        "time",
        "types",
    }
    roots = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            roots.update(alias.name.split(".")[0] for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            assert node.level == 0, "egress_bridge.py 必须能被 -I 直跑，不能有相对导入"
            if node.module:
                roots.add(node.module.split(".")[0])
    assert roots <= allowed, roots - allowed

    forbidden = {
        "setuid",
        "setgid",
        "seteuid",
        "setegid",
        "setreuid",
        "setregid",
        "chroot",
        "chown",
        "mount",
        "sethostname",
        "setns",
        "unshare",
    }
    for node in ast.walk(tree):
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute):
            assert node.func.attr not in forbidden, node.func.attr
