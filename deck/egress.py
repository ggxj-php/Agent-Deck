"""任务独占的 HTTPS 出口：策略校验、固定 IP、每任务 Unix socket 网关。

本模块是独立模块，不接入运行器、不读项目配置、不依赖服务端角色实现；调用方
（部署阶段的主服务）负责：

- 用服务端真实身份解析策略，通过 ``policy_provider`` 可信闭包按需提供；
- 在宿主上为任务建 ``EgressSession``（AF_UNIX socket 0600、chown 到沙箱 uid），
  把 socket 路径交给隔离环境里的 ``egress_bridge.py`` 回环代理；
- 取消 / 过期 / 撤权时调用 ``cancel()`` 或退出上下文。

边界（务必如实对外表述）：

- **不检查隧道内正文**。CONNECT 之后只是双向转发字节，只承诺目标域名与字节级
  限额，不承诺内容安全。
- 不记录请求头、正文或凭据；日志只出现拒绝类别和目标域名。
- 只接受 HTTPS 443 的 HTTP CONNECT；其他方法 / 协议 / 端口一律拒绝。
- 所有 DNS 答案（A 和 AAAA）先全部校验为全球单播公网地址，再从合法 A 里选一个
  固定下来；纯 IPv6 目标拒绝。连接只用数字 sockaddr，绝不第二次解析（防 DNS
  rebinding）。
- 每任务双向合计 100 MiB、3 个并发连接、每连接 30 秒，可被更小值覆盖（测试用）；
  任务取消、过期、策略撤销都会切断已有连接。DNS 等待默认 8 秒（冷解析实测可到
  5.05 秒，留出余量）；策略查询等待为 min(5 秒, DNS 等待)，显式传入更小的
  ``dns_timeout`` 时两者都按小值执行。
- 私有网络 / 命名空间层面的隔离（``PrivateNetwork=yes``、无默认路由、setpriv 降权）
  由部署侧 systemd 单元负责，不在本模块内假装实现。

环境变量（部署配置，不是模型参数）：

- ``TAFFY_EGRESS_BANNED_IPS``：逗号分隔的额外禁投递地址 / 网段（自有基础设施等）。

接口契约（由 ``tests/test_egress.py`` 验收）：

- ``authorize_target(host, port, policy) -> Endpoint``
- ``resolve_addresses(host, port)`` / ``connect_pinned(endpoint, timeout)`` /
  ``peer_uid(conn)``
- ``EgressSession(socket_path, uid, policy_provider, **limits)``
"""
import dataclasses
import ipaddress
import logging
import os
import re
import select
import socket
import stat
import struct
import threading
import time

logger = logging.getLogger(__name__)

# ---------------- 限额与固定口径 ----------------

MAX_TUNNEL_BYTES = 100 * 1024 * 1024
MAX_CONNECTIONS = 3
CONNECTION_LIFETIME = 30.0

# 协议边界：CONNECT 请求头有界
MAX_HEADER_BYTES = 8192
MAX_HEADER_LINES = 32
POLICY_REFRESH_SECONDS = 1.0
POLICY_TIMEOUT_SECONDS = 5.0
DNS_TIMEOUT_SECONDS = 8.0
HEADER_TIMEOUT_SECONDS = 5.0
CONNECT_TIMEOUT_SECONDS = 10.0

# 可信但可能阻塞的钩子（策略查询 / DNS / 授权）在后台线程里跑；超时后线程可能
# 还活着，所以全进程共享一个固定名额，避免超时调用无限增殖线程。
BOUNDED_CALL_LIMIT = 8
_BOUNDED_CALL_SLOTS = threading.BoundedSemaphore(BOUNDED_CALL_LIMIT)

# 自有域名：禁止自身及所有子域
BANNED_DOMAINS = ("taffy.icu",)
RESERVED_SUFFIXES = (".localhost", ".local", ".internal", ".home.arpa")

# 自有基础设施地址：即便解析结果看起来是公网也拒绝
OWNED_IPV4 = ("189.24.64.47", "206.187.214.154")

# 明确的非全局 / 特殊用途网段。不单靠 ``is_global``：不同 Python 版本与不同
# 平台的特殊地址表不一致，这里用固定名单兜底（A 与 AAAA 分别维护）。
_BLOCKED_V4_CIDRS = (
    "0.0.0.0/8",
    "10.0.0.0/8",
    "100.64.0.0/10",
    "127.0.0.0/8",
    "169.254.0.0/16",
    "172.16.0.0/12",
    "192.0.0.0/24",
    "192.0.2.0/24",
    "192.88.99.0/24",
    "192.168.0.0/16",
    "198.18.0.0/15",
    "198.51.100.0/24",
    "203.0.113.0/24",
    "224.0.0.0/4",
    "240.0.0.0/4",
    "255.255.255.255/32",
) + tuple(ip + "/32" for ip in OWNED_IPV4)

_BLOCKED_V6_CIDRS = (
    "::/96",            # 未指定 / 回环 / 已废弃的 IPv4-compatible
    "::ffff:0:0/96",    # IPv4-mapped
    "64:ff9b::/96",     # NAT64 已知前缀
    "64:ff9b:1::/48",   # NAT64 本地前缀
    "100::/64",         # 丢弃专用
    "2001::/32",        # Teredo
    "2001:2::/48",      # 基准测试
    "2001:10::/28",     # 旧 ORCHID
    "2001:20::/28",     # ORCHIDv2
    "2001:db8::/32",    # 文档
    "2002::/16",        # 6to4
    "3fff::/20",        # 文档（RFC 9637）
    "5f00::/16",        # SRv6 SID
    "fc00::/7",         # ULA
    "fe80::/10",        # 链路本地
    "fec0::/10",        # 已废弃的站点本地
    "ff00::/8",         # 组播
)

_BLOCKED_V4_NETS = tuple(ipaddress.ip_network(cidr) for cidr in _BLOCKED_V4_CIDRS)
_BLOCKED_V6_NETS = tuple(ipaddress.ip_network(cidr) for cidr in _BLOCKED_V6_CIDRS)

_LABEL_RE = re.compile(r"[a-z0-9-]+")
_CONNECT_LINE_RE = re.compile(rb"CONNECT ([^:\s]+):443 HTTP/1\.1")
_PEER_CRED_STRUCT = struct.Struct("3i")


class EgressDenied(RuntimeError):
    """目标、策略或协议不合法：拒绝且不发起任何连接。"""


@dataclasses.dataclass(frozen=True)
class Endpoint:
    """已授权并固定下来的目标。``address`` 是数字 IPv4，``sockaddr`` 可直接连。"""

    host: str
    port: int
    address: str
    family: int
    sockaddr: tuple


# ------------------------------------------------------------ 域名 / 策略校验


def _domain_banned(host):
    return any(host == domain or host.endswith("." + domain) for domain in BANNED_DOMAINS)


def _normalize_host(host):
    """严格 ASCII 小写域规范化；只接受完整 DNS 域名，绝不接受裸 IP。"""
    if not isinstance(host, str):
        raise EgressDenied("主机名不是字符串")
    if not host or len(host) > 253:
        raise EgressDenied("主机名长度不合法")
    try:
        raw = host.encode("ascii")
    except UnicodeEncodeError:
        raise EgressDenied("主机名必须是 ASCII") from None
    if raw != raw.strip():
        raise EgressDenied("主机名不能带空白")
    lowered = raw.lower().decode("ascii")
    if lowered.endswith("."):
        raise EgressDenied("主机名不能带尾点")
    labels = lowered.split(".")
    if len(labels) < 2:
        raise EgressDenied("必须是完整域名")
    for label in labels:
        if not label or len(label) > 63:
            raise EgressDenied("域名标签长度不合法")
        if label[0] == "-" or label[-1] == "-":
            raise EgressDenied("域名标签不能以连字符开头或结尾")
        if _LABEL_RE.fullmatch(label) is None:
            raise EgressDenied("域名含非 DNS 字符")
    try:
        ipaddress.ip_address(lowered)
    except ValueError:
        pass
    else:
        raise EgressDenied("不接受裸 IP")
    if lowered == "localhost" or lowered.endswith(RESERVED_SUFFIXES):
        raise EgressDenied("不接受本机 / 内网保留域名")
    if _domain_banned(lowered):
        raise EgressDenied("不接受自有域名")
    return lowered


def _policy_network(policy):
    try:
        network = policy.network
    except Exception:
        raise EgressDenied("策略缺少可用的 network") from None
    if network not in ("basic", "extended"):
        raise EgressDenied("出口网络未授权")
    return network


def _policy_allowed_hosts(policy):
    try:
        allowed = policy.allowed_hosts
    except Exception:
        raise EgressDenied("策略缺少可用的 allowed_hosts") from None
    if not isinstance(allowed, (tuple, list)):
        raise EgressDenied("allowed_hosts 必须是域名元组")
    hosts = set()
    for entry in allowed:
        if not isinstance(entry, str):
            continue
        try:
            hosts.add(_normalize_host(entry))
        except EgressDenied:
            # 配置里写错的条目丢弃，绝不因此扩大授权
            continue
    return hosts


# ------------------------------------------------------------------ DNS / 地址


def resolve_addresses(host, port):
    """唯一的 DNS 入口（测试替换它）。返回 [(family, sockaddr), ...]。"""
    infos = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    return [(info[0], info[4]) for info in infos]


def _address_denied(addr):
    if not addr.is_global:
        return True
    blocked = _BLOCKED_V4_NETS if addr.version == 4 else _BLOCKED_V6_NETS
    if any(addr in net for net in blocked):
        return True
    configured = os.environ.get("TAFFY_EGRESS_BANNED_IPS", "")
    for part in configured.split(","):
        part = part.strip()
        if not part:
            continue
        try:
            net = ipaddress.ip_network(part, strict=False)
        except ValueError:
            continue
        if net.version == addr.version and addr in net:
            return True
    return False


def _checked_answer(answer):
    try:
        family, sockaddr = answer
    except (TypeError, ValueError):
        raise EgressDenied("DNS 答案格式不合法") from None
    if family not in (socket.AF_INET, socket.AF_INET6):
        raise EgressDenied("只接受 A / AAAA 全局单播地址")
    if not isinstance(sockaddr, tuple) or not sockaddr:
        raise EgressDenied("DNS 答案缺少 sockaddr")
    try:
        addr = ipaddress.ip_address(sockaddr[0])
    except (TypeError, ValueError):
        raise EgressDenied("DNS 答案不是 IP 地址") from None
    if (family == socket.AF_INET) != (addr.version == 4):
        raise EgressDenied("DNS 地址族与答案不一致")
    if addr.version == 6 and (
        addr.ipv4_mapped is not None
        or addr.sixtofour is not None
        or addr.teredo is not None
    ):
        raise EgressDenied("不接受 IPv6 转换地址")
    if _address_denied(addr):
        raise EgressDenied("解析地址不在允许的公网范围")
    return addr


def authorize_target(host, port, policy):
    """校验目标与策略并固定一个全局 IPv4；任何一条 DNS 答案不合格就整体拒绝。"""
    host = _normalize_host(host)
    if type(port) is not int or port != 443:
        raise EgressDenied("只允许 HTTPS 443")
    _policy_network(policy)
    allowed = _policy_allowed_hosts(policy)
    if host not in allowed:
        raise EgressDenied("目标域名未显式授权")
    try:
        answers = resolve_addresses(host, 443)
    except OSError as exc:
        raise EgressDenied("域名解析失败") from exc
    if not isinstance(answers, (tuple, list)) or not answers:
        raise EgressDenied("域名没有可用地址")
    checked = [_checked_answer(answer) for answer in answers]
    ipv4 = [addr for addr in checked if addr.version == 4]
    if not ipv4:
        # 所有答案都合法但只有 AAAA：出口只固定 IPv4，拒绝纯 IPv6 目标
        raise EgressDenied("只有 IPv6 地址，无法固定 IPv4")
    chosen = sorted(ipv4, key=int)[0]
    return Endpoint(
        host=host,
        port=443,
        address=str(chosen),
        family=socket.AF_INET,
        sockaddr=(str(chosen), 443),
    )


def connect_pinned(endpoint, timeout):
    """只按已固定的数字 sockaddr 连接，不做第二次 DNS 解析。"""
    sock = socket.socket(endpoint.family, socket.SOCK_STREAM)
    try:
        sock.settimeout(timeout)
        sock.connect(endpoint.sockaddr)
    except OSError:
        sock.close()
        raise
    return sock


def peer_uid(conn):
    """读 AF_UNIX 对端的 (pid, uid, gid) 里的 uid。"""
    raw = conn.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, _PEER_CRED_STRUCT.size)
    _pid, uid, _gid = _PEER_CRED_STRUCT.unpack(raw)
    return uid


# ---------------------------------------------------------------- 会话网关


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


class EgressSession:
    """宿主侧任务专属出口会话。

    在 ``socket_path`` 建 AF_UNIX socket（0600、chown 到 ``uid``），只接受该 uid
    的对端；每个 CONNECT 都实时向 ``policy_provider()`` 取策略再授权。``authorizer``
    仅供测试注入，生产恒为 :func:`authorize_target`。
    """

    def __init__(
        self,
        socket_path,
        uid,
        policy_provider,
        *,
        authorizer=None,
        max_connections=MAX_CONNECTIONS,
        max_bytes=MAX_TUNNEL_BYTES,
        connection_lifetime=CONNECTION_LIFETIME,
        policy_refresh=POLICY_REFRESH_SECONDS,
        dns_timeout=DNS_TIMEOUT_SECONDS,
        header_timeout=HEADER_TIMEOUT_SECONDS,
        deadline=None,
    ):
        if type(uid) is not int or uid < 0:
            raise EgressDenied("任务 uid 不合法")
        if not callable(policy_provider):
            raise EgressDenied("policy_provider 必须是可信闭包")
        if authorizer is not None and not callable(authorizer):
            raise EgressDenied("authorizer 不可调用")
        for name, value, minimum in (
            ("max_connections", max_connections, 1),
            ("max_bytes", max_bytes, 0),
            ("connection_lifetime", connection_lifetime, 0.001),
            ("policy_refresh", policy_refresh, 0.001),
            ("dns_timeout", dns_timeout, 0.001),
            ("header_timeout", header_timeout, 0.001),
        ):
            if isinstance(value, bool) or not isinstance(value, (int, float)) or value < minimum:
                raise EgressDenied(f"{name} 不合法")
        if deadline is not None and (
            isinstance(deadline, bool) or not isinstance(deadline, (int, float))
        ):
            raise EgressDenied("deadline 不合法")
        self.socket_path = os.fspath(socket_path)
        self.uid = uid
        self.policy_provider = policy_provider
        self.authorizer = authorizer if authorizer is not None else authorize_target
        self.max_connections = int(max_connections)
        self.max_bytes = int(max_bytes)
        self.connection_lifetime = float(connection_lifetime)
        self.policy_refresh = float(policy_refresh)
        self.dns_timeout = float(dns_timeout)
        self.header_timeout = float(header_timeout)
        self.deadline = None if deadline is None else float(deadline)

        self._lock = threading.RLock()
        self._stop = threading.Event()
        self._closed = False
        self._listener = None
        self._owns_socket = False
        self._accept_thread = None
        self._conns = set()
        self._active = 0
        self._pending = 0
        self._peak = 0
        self._bytes_total = 0
        self._workers = 0

    # -------- 生命周期 --------

    def __enter__(self):
        with self._lock:
            if self._closed:
                raise EgressDenied("出口会话已取消")
        self._open_listener()
        thread = threading.Thread(target=self._accept_loop, name="egress-accept", daemon=True)
        self._accept_thread = thread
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
            raise EgressDenied("出口 socket 路径不可用") from exc
        else:
            if stat.S_ISLNK(info.st_mode) or not stat.S_ISSOCK(info.st_mode):
                raise EgressDenied("出口 socket 路径已被非 socket 文件占用")
            try:
                os.unlink(path)
            except OSError as exc:
                raise EgressDenied("清理旧出口 socket 失败") from exc
        listener = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        try:
            listener.bind(path)
            os.chmod(path, 0o600)
            os.chown(path, self.uid, -1)
            listener.listen(16)
            listener.settimeout(0.2)
        except OSError as exc:
            listener.close()
            try:
                os.unlink(path)
            except OSError:
                pass
            raise EgressDenied("创建任务出口 socket 失败") from exc
        self._listener = listener
        self._owns_socket = True

    def cancel(self):
        with self._lock:
            if self._closed:
                return
            self._closed = True
            pairs = list(self._conns)
        self._stop.set()
        listener = self._listener
        if listener is not None:
            try:
                listener.close()
            except OSError:
                pass
        for client, upstream in pairs:
            _close_quiet(client)
            _close_quiet(upstream)
        if self._owns_socket:
            self._owns_socket = False
            try:
                os.unlink(self.socket_path)
            except OSError:
                pass
        thread = self._accept_thread
        if thread is not None and thread is not threading.current_thread():
            thread.join(1.0)

    # -------- 只读观测（测试/日志用） --------

    @property
    def active_connections(self):
        with self._lock:
            return self._active

    @property
    def peak_connections(self):
        with self._lock:
            return self._peak

    @property
    def bytes_total(self):
        with self._lock:
            return self._bytes_total

    # -------- accept / 线程限额 --------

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
                if self._workers >= self.max_connections + 8:
                    _close_quiet(conn)
                    continue
                self._workers += 1
            thread = threading.Thread(
                target=self._run_worker,
                args=(conn,),
                name="egress-conn",
                daemon=True,
            )
            thread.start()

    def _run_worker(self, conn):
        try:
            self._handle(conn)
        finally:
            with self._lock:
                self._workers -= 1
            _close_quiet(conn)

    # -------- 单个连接 --------

    def _handle(self, conn):
        upstream = None
        registered = False
        reserved = False
        try:
            try:
                if peer_uid(conn) != self.uid:
                    return
            except OSError:
                return
            conn.settimeout(self.header_timeout)
            head = self._read_head(conn)
            if head is None:
                return
            host = self._parse_connect(head)
            if host is None:
                self._respond(conn, 400, "Bad Request")
                return
            with self._lock:
                if self._closed:
                    return
                if self._active + self._pending >= self.max_connections:
                    self._respond(conn, 503, "Service Unavailable")
                    return
                self._pending += 1
                reserved = True
            try:
                try:
                    policy = self._call_bounded(
                        self.policy_provider,
                        "策略查询超时",
                        min(POLICY_TIMEOUT_SECONDS, self.dns_timeout),
                    )
                    endpoint = self._call_bounded(
                        lambda: self.authorizer(host, 443, policy),
                        "DNS 等待超时",
                        self.dns_timeout,
                    )
                    upstream = connect_pinned(
                        endpoint,
                        timeout=min(CONNECT_TIMEOUT_SECONDS, self.connection_lifetime),
                    )
                except EgressDenied:
                    self._respond(conn, 403, "Forbidden")
                    return
                except Exception:
                    self._respond(conn, 502, "Bad Gateway")
                    return
                # 同一把锁里原子置换 pending -> active；任何失败/关闭路径由 finally
                # 释放 pending，绝不允许两个连接同时看到空余名额。
                with self._lock:
                    self._pending -= 1
                    reserved = False
                    if self._closed:
                        return
                    self._active += 1
                    registered = True
                    self._peak = max(self._peak, self._active)
                    self._conns.add((conn, upstream))
            finally:
                if reserved:
                    with self._lock:
                        self._pending -= 1
            try:
                conn.settimeout(self.connection_lifetime)
                upstream.settimeout(self.connection_lifetime)
            except OSError:
                pass
            conn.sendall(b"HTTP/1.1 200 Connection Established\r\n\r\n")
            self._relay(conn, upstream, endpoint.host)
        except OSError:
            pass
        except Exception:  # pragma: no cover - 保底：任何意外都只影响本连接
            logger.debug("egress connection failed", exc_info=True)
        finally:
            if upstream is not None:
                with self._lock:
                    self._conns.discard((conn, upstream))
                    if registered:
                        self._active -= 1
                _close_quiet(upstream)

    def _read_head(self, conn):
        # 绝对 deadline：慢速滴字节不能靠每次 recv 重新续满超时。
        deadline = time.monotonic() + self.header_timeout
        data = b""
        while b"\r\n\r\n" not in data:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return None
            conn.settimeout(remaining)
            chunk = conn.recv(4096)
            if not chunk:
                return None
            data += chunk
            if len(data) > MAX_HEADER_BYTES:
                return None
        head, _sep, extra = data.partition(b"\r\n\r\n")
        if extra:
            # CONNECT 不允许携带正文 / 提前管道数据
            return None
        return head

    def _parse_connect(self, head):
        lines = head.split(b"\r\n")
        if not lines:
            return None
        match = _CONNECT_LINE_RE.fullmatch(lines[0])
        if match is None:
            return None
        headers = lines[1:]
        if len(headers) > MAX_HEADER_LINES:
            return None
        for line in headers:
            if not line or line[:1] in (b" ", b"\t"):
                return None
            name, sep, _value = line.partition(b":")
            if not sep or not name:
                return None
            lowered = name.strip().lower()
            if lowered in (b"content-length", b"transfer-encoding"):
                return None
        try:
            host = match.group(1).decode("ascii")
        except UnicodeDecodeError:
            return None
        try:
            return _normalize_host(host)
        except EgressDenied:
            return None

    def _relay(self, client, upstream, host):
        deadline = time.monotonic() + self.connection_lifetime
        last_check = time.monotonic()
        while True:
            if self._stop.is_set() or self._closed:
                return
            now = time.monotonic()
            if now >= deadline:
                return
            if self.deadline is not None and now >= self.deadline:
                return
            if now - last_check >= self.policy_refresh:
                last_check = now
                try:
                    policy = self.policy_provider()
                except Exception:
                    return
                if not self._still_authorized(host, policy):
                    return
            wait = min(self.policy_refresh, max(0.0, deadline - now), 0.25)
            if self.deadline is not None:
                wait = min(wait, max(0.0, self.deadline - now))
            try:
                readable, _writable, _errors = select.select(
                    [client, upstream], [], [], wait
                )
            except (OSError, ValueError):
                return
            if not readable:
                continue
            for source in readable:
                target = upstream if source is client else client
                try:
                    data = source.recv(65536)
                except OSError:
                    return
                if not data:
                    return
                with self._lock:
                    remaining = self.max_bytes - self._bytes_total
                    allowed = min(len(data), remaining) if remaining > 0 else 0
                    if allowed > 0:
                        # 同锁预扣：并发连接共享任务总额度，不能各自看到旧余额
                        self._bytes_total += allowed
                if allowed <= 0:
                    return
                try:
                    target.sendall(data[:allowed])
                except OSError:
                    # 已预扣不退款：异常路径也按保守计量，绝不放大额度
                    return
                if allowed < len(data):
                    return

    def _still_authorized(self, host, policy):
        """已建立连接的实时复核：只看策略（域名授权 / 网络开关），不重复解析。"""
        try:
            network = policy.network
        except Exception:
            return False
        if network not in ("basic", "extended"):
            return False
        if _domain_banned(host):
            return False
        try:
            allowed = policy.allowed_hosts
        except Exception:
            return False
        if not isinstance(allowed, (tuple, list)):
            return False
        for entry in allowed:
            if not isinstance(entry, str):
                continue
            try:
                if _normalize_host(entry) == host:
                    return True
            except EgressDenied:
                continue
        return False

    def _call_bounded(self, fn, what, timeout):
        """在后台线程里调用可信但可能阻塞的钩子；超时即拒绝。

        线程名额全进程共享且非阻塞获取：超时后仍活着的调用最多
        ``BOUNDED_CALL_LIMIT`` 个，满了就直接拒绝而不是继续增殖线程。
        """
        if not _BOUNDED_CALL_SLOTS.acquire(blocking=False):
            raise EgressDenied("后台调用额度已满")
        box = {}

        def target():
            try:
                box["value"] = fn()
            except BaseException as exc:  # noqa: BLE001 - 原样带回给调用方
                box["error"] = exc
            finally:
                _BOUNDED_CALL_SLOTS.release()

        thread = threading.Thread(target=target, name="egress-call", daemon=True)
        try:
            thread.start()
        except BaseException:
            _BOUNDED_CALL_SLOTS.release()
            raise
        thread.join(timeout)
        if thread.is_alive():
            raise EgressDenied(what)
        if "error" in box:
            exc = box["error"]
            if isinstance(exc, EgressDenied):
                raise exc
            raise EgressDenied(str(exc) or type(exc).__name__) from exc
        return box.get("value")

    def _respond(self, conn, code, reason):
        body = (
            "HTTP/1.1 {} {}\r\n"
            "Content-Length: 0\r\n"
            "Connection: close\r\n"
            "\r\n"
        ).format(code, reason).encode("ascii")
        try:
            conn.sendall(body)
        except OSError:
            pass
