"""Bounded host diagnostics for one isolated Bash invocation. Never bind host logs."""

import hashlib
import hmac
import json
import os
import re
import secrets
import stat
import time
from pathlib import Path
from urllib.parse import unquote

NGINX = Path("/var/log/nginx")
_MAX_BYTES = 1024 * 1024
_ACCESS = re.compile(
    r'^(\S+) \S+ \S+ \[([\d]{2}/[a-zA-Z]{3}/[\d:]{13} [+-]\d{4})\] "([A-Z]+) ([^ ]+) HTTP/[\d.]+" (\d{3}) \d+(?: "[^"]*" "([^"]*)")?'
)
_ERROR = re.compile(
    r"^(\d{4}/\d\d/\d\d \d\d:\d\d:\d\d) \[(emerg|alert|crit|error|warn|notice|info|debug)\]"
)
_PATHS = (
    "/.env",
    "/.git",
    "/wp-login.php",
    "/wp-admin",
    "/xmlrpc.php",
    "/phpmyadmin",
    "/actuator",
    "/cgi-bin",
    "/vendor/phpunit",
    "/server-status",
    "/admin",
    "/api",
    "/login",
    "/robots.txt",
    "/favicon.ico",
    "/static",
)
_AGENTS = (
    "zgrab",
    "masscan",
    "nuclei",
    "nikto",
    "sqlmap",
    "gobuster",
    "dirbuster",
    "wpscan",
    "python-requests",
    "curl",
    "go-http-client",
    "googlebot",
    "bingbot",
    "mozilla",
)
_ERRORS = (
    "upstream timed out",
    "connect() failed",
    "connection refused",
    "no such file",
    "permission denied",
    "upstream prematurely closed",
    "client intended to send too large body",
    "ssl_do_handshake() failed",
    "limiting requests",
    "client closed connection",
    "no live upstreams",
)


def _host(name):
    from . import ops_actions

    return ops_actions.execute(
        name,
        ops_actions.validate(
            name, {"limit": 50} if name in ("logs.search", "system.processes") else {}
        ),
    )


def _route(raw):
    path = unquote(raw.split("?", 1)[0]).lower()
    if path == "/":
        return "/"
    return next((k for k in _PATHS if path == k or path.startswith(k + "/")), "other")


def _nginx(kind, salt):
    fd = os.open(NGINX / (kind + ".log"), os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, "rb") as f:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            raise ValueError
        start = max(0, st.st_size - _MAX_BYTES)
        f.seek(start)
        data = f.read(_MAX_BYTES)
    lines = data.split(b"\n")
    if start:
        lines = lines[1:]
    if lines and not lines[-1]:
        lines.pop()
    sample = lines[-2000:]
    rows = []
    for raw in sample:
        if len(raw) > 16384:
            continue
        line = raw.decode(errors="replace")
        if kind == "access":
            m = _ACCESS.match(line)
            if not m:
                continue
            ip, ts, method, uri, status, ua = m.groups()
            peer = hmac.new(salt, ip.encode(), hashlib.sha256).hexdigest()[:12]
            method = (
                method
                if method
                in ("GET", "POST", "HEAD", "OPTIONS", "PUT", "DELETE", "PATCH", "CONNECT", "TRACE")
                else "OTHER"
            )
            agent = next((tag for tag in _AGENTS if tag in (ua or "").lower()), "other")
            rows.append(f"{peer} [{ts}] {method} {_route(uri)} {status} {agent}")
        else:
            m = _ERROR.match(line)
            if not m:
                continue
            event = next((tag for tag in _ERRORS if tag in line.lower()), "other")
            rows.append(f"{m[1]} [{m[2]}] {event}")
    return "".join(r + "\n" for r in rows), {
        "parsed": len(rows),
        "sampled": len(sample),
        "truncated": bool(start or len(lines) > 2000),
    }


def populate(root):
    root = Path(root)
    salt = secrets.token_bytes(32)
    status = {"captured_at": int(time.time()), "sources": {}}
    for folder in ("ops", "var/log/nginx"):
        path = root / folder
        path.mkdir(parents=True, exist_ok=True)
        while path != root:
            path.chmod(0o755)
            path = path.parent

    def save(rel, text):
        file = root / rel
        file.write_text(text, encoding="utf8")
        file.chmod(0o444)

    for path, source in [
        ("var/log/nginx/access.log", "access"),
        ("var/log/nginx/error.log", "error"),
        ("var/log/taffy-agent.log", "logs.search"),
        ("ops/health.json", "system.health"),
        ("ops/processes.json", "system.processes"),
    ]:
        try:
            if source in ("access", "error"):
                text, info = _nginx(source, salt)
            elif source == "logs.search":
                logs = _host(source)["matched_sample"]
                text = "".join(
                    f"{r['time']} priority={r['priority']} {' '.join(r['events'])}\n" for r in logs
                )
                info = {"parsed": len(logs), "minutes": 60, "limit": 50}
            else:
                data = _host(source)
                if source == "system.processes":
                    for row in data:
                        if not re.fullmatch(r"[A-Za-z0-9_.+-]{1,32}", row["name"]):
                            row["name"] = "other"
                text = json.dumps(data, indent=2) + "\n"
                info = {"available": True}
            save(path, text)
            status["sources"]["/" + path] = info
        except Exception:
            status["sources"]["/" + path] = "unavailable"
    save("ops/status.json", json.dumps(status, indent=2) + "\n")
