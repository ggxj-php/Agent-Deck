"""Admin actions: fixed operations, bounded arguments and narrow responses."""

import json
import os
import re
import shutil
import subprocess
import time
from pathlib import Path

from . import db, db_backup, settings, usage

SERVICES = ("taffy-agent", "nginx", "systemd-resolved")
HOSTS = (
    "ping0.cc",
    "challenges.cloudflare.com",
    "brunhild.challenges.cloudflare.com",
    "api.deepseek.com",
    "www.taffy.icu",
)
# Each field: type or enum, default (None = required), optional range.
LIMIT = (int, 20, 1, 50)
SERVICE = (SERVICES, "taffy-agent")
LOGS = {
    "service": SERVICE,
    "minutes": (int, 60, 1, 1440),
    "keyword": (str, "", 0, 64),
    "limit": LIMIT,
}
ACTIONS = {
    "help": ("手册目录或章节；也可直接传顶层 help 参数", {"topic": (str, "index", 1, 40)}),
    "describe": ("查询一个 action 的参数、默认值、风险", {"name": (str, None, 1, 50)}),
    "stats.overview": ("用户、活跃、注册、会话总览", {"days": (int, 1, 1, 90)}),
    "stats.usage": ("当前服务进程的模型用量", {"minutes": (int, 10, 1, 60)}),
    "user.list": (
        "按 ID 游标列出账号，不返回邮箱和凭据",
        {"after": (int, 0, 0, 2**63 - 1), "limit": LIMIT},
    ),
    "user.get": ("查看指定账号状态", {"user_id": (int, None, 1, 2**63 - 1)}),
    "user.ban": (
        "临时封禁普通账号并撤销登录",
        {"user_id": (int, None, 1, 2**63 - 1), "minutes": (int, None, 1, 43200)},
    ),
    "user.unban": ("解封普通账号，不恢复旧令牌", {"user_id": (int, None, 1, 2**63 - 1)}),
    "user.update": (
        "修改普通账号后台备注",
        {"user_id": (int, None, 1, 2**63 - 1), "note": (str, None, 0, 200)},
    ),
    "system.health": ("主机负载、内存、运行时间、磁盘", {}),
    "system.disk": ("业务盘容量及 inode", {}),
    "system.processes": ("按常驻内存降序列出进程，不提供启动参数或环境变量", {"limit": LIMIT}),
    "kb.status": ("知识库就绪状态、块数、已加载向量和本机向量请求计数", {}),
    "service.status": ("固定服务状态和重启计数", {"service": SERVICE}),
    "service.restart": ("延迟重启聊天服务，会中断所有生成", {"service": (("taffy-agent",), None)}),
    "logs.search": ("检索最近 300 条日志，返回脱敏事件摘要", LOGS),
    "logs.errors": ("只看警告及错误事件摘要", LOGS),
    "network.dns": ("用系统解析器检查白名单域名 IPv4/IPv6", {"host": (HOSTS, None)}),
    "network.check": ("检查指定官方 HTTPS 端点连通性，不发密钥", {"host": (HOSTS, None)}),
    "model.list": ("当前模型和历史候选，不返回连接凭据", {}),
    "model.switch": ("切换聊天模型到现有历史候选", {"model": (str, None, 1, 128)}),
    "tool.list": ("查询普通工具组、启用状态和工具名", {}),
    "tool.toggle": (
        "调整一个普通工具组，全局生效",
        {"group": (str, None, 1, 40), "enabled": (bool, None)},
    ),
    "db.health": ("SQLite 连接和大小，不读取业务记录", {}),
    "db.list": ("备份元数据，不下发数据库", {}),
    "db.backup": ("在线备份，保留最近 5 份", {}),
    "audit.list": ("最近运维事件，不返回命令原文", {"limit": LIMIT}),
}
WRITES = {
    "user.ban",
    "user.unban",
    "user.update",
    "service.restart",
    "model.switch",
    "tool.toggle",
    "db.backup",
    "admin_bash",
}
BASH = (
    "一次性隔离 Bash，命令走标准输入",
    {"command": (str, None, 1, 2048), "timeout": (int, 15, 1, 30)},
)


def describe(name):
    desc, fields = BASH if name == "admin_bash" else ACTIONS[name]
    args = {}
    examples = {
        "name": "logs.search",
        "user_id": 42,
        "minutes": 30,
        "note": "人工复核",
        "host": "ping0.cc",
        "model": "<从 model.list 选择候选>",
        "group": "ultra",
        "service": "taffy-agent",
        "command": "id -u; pwd",
        "enabled": False,
    }
    sample = {}
    for k, (kind, default, *bounds) in fields.items():
        sample[k] = examples[k] if default is None else default
        info = {"choices": kind} if isinstance(kind, tuple) else {"type": kind.__name__}
        if bounds:
            info["range_or_length"] = bounds
        if default is None:
            info["required"] = True
        else:
            info["default"] = default
        args[k] = info
    return {
        "action": name,
        "description": desc,
        "approval": name in WRITES,
        "params": args,
        "example": sample if name == "admin_bash" else {"action": name, "params": sample},
    }


def validate(name, params):
    fields = (BASH if name == "admin_bash" else ACTIONS[name])[1]
    if not isinstance(params, dict) or params.keys() - fields.keys():
        raise ValueError
    result = {}
    for k, (kind, default, *bounds) in fields.items():
        v = params.get(k, default)
        if isinstance(kind, tuple):
            if v not in kind:
                raise ValueError
        elif type(v) is not kind:
            raise ValueError
        if isinstance(v, str) and (
            not v.isprintable() or (k == "command" and len(v.encode()) > 3000)
        ):
            raise ValueError
        if bounds and not bounds[0] <= (len(v) if isinstance(v, str) else v) <= bounds[1]:
            raise ValueError
        result[k] = v
    if name == "tool.toggle":
        from .tools import TOOL_GROUPS

        if result["group"] not in TOOL_GROUPS:
            raise ValueError
    if name == "model.switch" and result["model"] not in settings.model_history():
        raise ValueError
    if name in ("user.ban", "user.unban", "user.update"):
        with db.cursor() as c:
            if not c.execute(
                "SELECT 1 FROM users WHERE id=? AND is_admin=0", (result["user_id"],)
            ).fetchone():
                raise ValueError
    return result


def _fixed(argv):
    return subprocess.run(
        argv,
        stdin=subprocess.DEVNULL,
        capture_output=True,
        timeout=6,
        check=True,
        env={"LC_ALL": "C", "PATH": "/usr/bin:/bin", "SYSTEMD_PAGER": "cat"},
        text=True,
        errors="replace",
    ).stdout


# Never send raw journal text (which can include prompts, cookies and even initial passwords).
_EVENTS = re.compile(
    r"(?i)\b(?:[45]\d\d|timeout|timed out|error|warning|failed|oom|killed|exception|traceback|rate_limit|connection refused|network is unreachable|started|stopped|starting|stopping|bad gateway|permission denied|database is locked|out of memory|no space left on device|dns|upstream|uvicorn|sqlite|nginx|websocket|model|usage|browser|bge|quota|memory|embed|git|worker)\b"
)


def _logs(p, errors):
    output = _fixed(
        [
            "/usr/bin/journalctl",
            "--no-pager",
            "--quiet",
            "-r",
            "-n",
            "300",
            "--output=json",
            "--output-fields=MESSAGE,PRIORITY",
            "-u",
            p["service"] + ".service",
            "--since",
            f"{p['minutes']} minutes ago",
        ]
    )
    rows = []
    for line in output.splitlines():
        row = json.loads(line)
        msg = row.get("MESSAGE")
        if not isinstance(msg, str) or p["keyword"].casefold() not in msg.casefold():
            continue
        tags = list(dict.fromkeys(t.lower() for t in _EVENTS.findall(msg)))[:8]
        priority = int(row.get("PRIORITY", 6))
        if (
            errors
            and priority > 4
            and not any(
                t
                not in (
                    "usage",
                    "started",
                    "starting",
                    "stopped",
                    "stopping",
                    "uvicorn",
                    "model",
                    "browser",
                    "bge",
                    "git",
                    "nginx",
                    "worker",
                    "memory",
                    "dns",
                    "websocket",
                    "sqlite",
                    "embed",
                    "upstream",
                )
                for t in tags
            )
        ):
            continue
        rows.append(
            {
                "time": int(row["__REALTIME_TIMESTAMP"]) // 1000000,
                "priority": priority,
                "events": tags or ["matched"],
            }
        )
        if len(rows) >= p["limit"]:
            break
    return {
        "service": p["service"],
        "minutes": p["minutes"],
        "matched_sample": rows,
        "raw_logs": False,
    }


def _disk():
    path = Path(db.DB_PATH).parent
    d = shutil.disk_usage(path)
    fs = os.statvfs(path)
    return {
        "total_bytes": d.total,
        "free_bytes": d.free,
        "used_pct": round(100 * d.used / d.total, 1),
        "free_inodes": fs.f_favail,
    }


def _users(name, p):
    with db.cursor() as c:
        columns = "id,name,is_admin,disabled,ban_until,created_at,last_active"
        if name == "user.list":
            rows = c.execute(
                f"SELECT {columns} FROM users WHERE id>? ORDER BY id LIMIT ?",
                (p["after"], p["limit"]),
            )
            return [dict(r) for r in rows]
        uid = p["user_id"]
        if name == "user.get":
            row = c.execute(f"SELECT {columns} FROM users WHERE id=?", (uid,)).fetchone()
            return dict(row) if row else {"found": False}
        if name == "user.update":
            result = c.execute(
                "UPDATE users SET note=? WHERE id=? AND is_admin=0", (p["note"], uid)
            )
        else:
            ban = name == "user.ban"
            until = time.time() + p["minutes"] * 60 if ban else 0
            result = c.execute(
                "UPDATE users SET disabled=?,ban_until=? WHERE id=? AND is_admin=0",
                (int(ban), until, uid),
            )
            if ban:
                c.execute("DELETE FROM auth_tokens WHERE user_id=?", (uid,))
        if result.rowcount != 1:
            raise ValueError
        return {"user_id": uid, "updated": True}


def execute(name, p):
    from . import tools

    if name == "describe":
        return describe(p["name"])
    if name.startswith("user."):
        return _users(name, p)
    if name == "stats.usage":
        return usage.stats(p["minutes"])
    if name == "stats.overview":
        cutoff = time.time() - 86400 * p["days"]
        with db.cursor() as c:
            return dict(
                c.execute(
                    "SELECT COUNT(*) users,COUNT(CASE WHEN last_active>=? THEN 1 END) active,COUNT(CASE WHEN created_at>=? THEN 1 END) registered,(SELECT COUNT(*) FROM sessions) sessions FROM users",
                    (cutoff, cutoff),
                ).fetchone()
            )
    if name == "system.disk":
        return _disk()
    if name == "system.processes":
        raw = _fixed(["/usr/bin/ps", "-eo", "pid=,rss=,pcpu=,comm=", "--sort=-rss"])
        rows = []
        for line in raw.splitlines()[: p["limit"]]:
            pid, rss, cpu, comm = line.split(None, 3)
            rows.append(
                {"pid": int(pid), "rss_kib": int(rss), "cpu_pct": float(cpu), "name": comm[:32]}
            )
        return rows
    if name == "kb.status":
        from . import kb
        from .kb import local_bge

        data = kb.stats()
        return {
            **{key: data.get(key) for key in ("ready", "generation", "chunks", "vectors")},
            "has_error": bool(data.get("error")),
            "local_counters": local_bge.progress(),
        }
    if name == "system.health":
        info = Path("/proc/meminfo").read_text().splitlines()
        return {
            "load_1_5_15": os.getloadavg(),
            "logical_cpus": os.cpu_count(),
            "uptime_s": int(float(Path("/proc/uptime").read_text().split()[0])),
            "memory_kib": {
                r.split(":")[0]: int(r.split()[1])
                for r in info
                if r.startswith(("MemAvailable:", "MemTotal:", "SwapFree:", "SwapTotal:"))
            },
            "disk": _disk(),
        }
    if name == "service.status":
        out = _fixed(
            [
                "/usr/bin/systemctl",
                "show",
                p["service"] + ".service",
                "-p",
                "LoadState,ActiveState,SubState,MainPID,NRestarts,MemoryCurrent,Result",
            ]
        )
        return dict(line.split("=", 1) for line in out.splitlines() if "=" in line)
    if name == "service.restart":
        _fixed(
            [
                "/usr/bin/systemd-run",
                "--quiet",
                "--collect",
                "--on-active=10s",
                "/usr/bin/systemctl",
                "restart",
                "taffy-agent.service",
            ]
        )
        return {"scheduled_seconds": 10, "verified": False}
    if name.startswith("logs."):
        return _logs(p, name == "logs.errors")
    if name == "network.dns":
        out = _fixed(["/usr/bin/getent", "hosts", p["host"]])
        return {
            "host": p["host"],
            "addresses": list(dict.fromkeys(line.split()[0] for line in out.splitlines()))[:10],
        }
    if name == "network.check":
        out = _fixed(
            [
                "/usr/bin/curl",
                "-q",
                "-sI",
                "--max-time",
                "4",
                "--proto",
                "=https",
                "-o",
                "/dev/null",
                "-w",
                "%{http_code} %{time_total}",
                "https://" + p["host"] + "/",
            ]
        )
        status, secs = out.split()
        return {"host": p["host"], "http": int(status), "seconds": float(secs)}
    if name == "model.list":
        return {
            "chat": settings.chat_model(),
            "vision": settings.vision_model(),
            "candidates": settings.model_history(),
            "vectors": settings.embed_backend(),
            "vector_switch": settings.embed_switch(),
        }
    if name == "model.switch":
        settings.update_models(p["model"], settings.vision_model(), settings.translate_model())
        return {"chat": settings.chat_model()}
    if name == "tool.list":
        return {
            k: {"enabled": k in tools.enabled_groups(), "tools": v["tools"]}
            for k, v in tools.TOOL_GROUPS.items()
        }
    if name == "tool.toggle":
        groups = tools.enabled_groups()
        (groups.add if p["enabled"] else groups.discard)(p["group"])
        settings.set_tool_groups(sorted(groups))
        return {"enabled": sorted(tools.enabled_groups())}
    if name == "db.health":
        h = db.health()
        return {
            "ok": h["ok"],
            "table_count": len(h.get("tables", [])),
            "bytes": os.path.getsize(db.DB_PATH),
        }
    if name == "db.list":
        return db_backup.list_backups()[:10]
    if name == "db.backup":
        return {"backup": os.path.basename(db_backup.backup_now(reason="fishops"))}
    if name == "audit.list":
        with db.cursor() as c:
            return [
                dict(r)
                for r in c.execute(
                    "SELECT id,created,actor,action,status,target FROM fishops_audit ORDER BY id DESC LIMIT ?",
                    (p["limit"],),
                )
            ]
    raise ValueError
