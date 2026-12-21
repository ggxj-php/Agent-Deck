"""沙箱内的最小回环桥：127.0.0.1:18080 → /run/taffy-egress.sock。

这个脚本由受信启动器在隔离环境里以::

    /usr/bin/python3 -I /opt/egress_bridge.py <固定的服务端 argv...>

启动（先经 setpriv 降到沙箱身份），只做三件事：

1. 在固定回环地址监听 TCP，把每个连接原样转发到宿主侧任务专属 AF_UNIX socket；
2. 给子进程设置 ``HTTPS_PROXY`` / ``https_proxy`` 指向这唯一的回环代理；
3. 运行启动器传入的服务端 argv，透传 stdio，回收子进程并把退出码交回。

明确边界：

- **不解析、不决策策略**：CONNECT 是否允许、目标域名、限额、撤权全在宿主侧
  ``deck/egress.py`` 的 EgressSession 里；这里连请求行长什么样都不看。
- **没有任何宿主特权**：不 setuid / setgid / chroot / mount / chown，不读凭据；
  即使被替换成普通用户脚本，最坏也只是回环转发。
- **不经 shell**：argv 原样传给 ``subprocess.Popen(..., shell=False)``，不拆词、
  不做命令替换。
- 只依赖标准库，可被 ``python3 -I`` 直接执行（无包上下文、无相对导入）。
"""
import os
import select
import socket
import subprocess
import sys
import threading

LISTEN_HOST = "127.0.0.1"
LISTEN_PORT = 18080
UPSTREAM_PATH = "/run/taffy-egress.sock"

ACCEPT_TIMEOUT = 0.2
UPSTREAM_TIMEOUT = 5.0
MAX_CONNECTIONS = 16
BUFFER_SIZE = 65536


def _close(sock):
    if sock is None:
        return
    try:
        sock.close()
    except OSError:
        pass


def child_env(base=None, *, listen_host=LISTEN_HOST, listen_port=LISTEN_PORT):
    """子进程环境：只把 HTTPS 代理指向固定回环地址，其余原样保留。"""
    env = dict(os.environ if base is None else base)
    proxy = "http://{}:{}".format(listen_host, listen_port)
    env["HTTPS_PROXY"] = proxy
    env["https_proxy"] = proxy
    return env


def _relay(client, upstream_path):
    """把一个 TCP 客户端和宿主出口 socket 对接，双向原样转发。"""
    upstream = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    try:
        upstream.settimeout(UPSTREAM_TIMEOUT)
        upstream.connect(upstream_path)
        upstream.settimeout(None)
        client.settimeout(None)
    except OSError:
        _close(upstream)
        _close(client)
        return
    try:
        while True:
            readable, _writable, _errors = select.select([client, upstream], [], [])
            if not readable:
                return
            for source in readable:
                target = upstream if source is client else client
                try:
                    data = source.recv(BUFFER_SIZE)
                except OSError:
                    return
                if not data:
                    return
                try:
                    target.sendall(data)
                except OSError:
                    return
    except (OSError, ValueError):
        return
    finally:
        _close(upstream)
        _close(client)


def serve_connections(listener, upstream_path):
    """阻塞 accept 循环；listener 被关闭（OSError）时返回。"""
    workers = set()
    guard = threading.Lock()

    def run(client):
        try:
            _relay(client, upstream_path)
        finally:
            with guard:
                workers.discard(threading.current_thread())

    while True:
        try:
            client, _addr = listener.accept()
        except socket.timeout:
            continue
        except OSError:
            return
        with guard:
            if len(workers) >= MAX_CONNECTIONS:
                _close(client)
                continue
        thread = threading.Thread(target=run, args=(client,), daemon=True)
        with guard:
            workers.add(thread)
        thread.start()


def main(argv=None, *, listen_host=LISTEN_HOST, listen_port=LISTEN_PORT,
         upstream=UPSTREAM_PATH):
    """起回环代理 → 运行服务端 argv → 返回子进程退出码。"""
    child_argv = list(sys.argv[1:] if argv is None else argv)
    if not child_argv:
        return 2

    listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    try:
        listener.bind((listen_host, listen_port))
        listener.listen(16)
        listener.settimeout(ACCEPT_TIMEOUT)
    except OSError:
        _close(listener)
        return 3

    env = child_env(os.environ, listen_host=listen_host, listen_port=listen_port)
    server = threading.Thread(
        target=serve_connections,
        args=(listener, upstream),
        name="egress-bridge",
        daemon=True,
    )
    server.start()
    try:
        process = subprocess.Popen(child_argv, env=env, shell=False)
        return process.wait()
    except OSError:
        return 127
    finally:
        _close(listener)
        server.join(1.0)


if __name__ == "__main__":
    raise SystemExit(main())
