"""执行权限策略：谁能跑代码、能连哪些域名、能不能碰 Git。

口径来自 ``docs/superpowers/specs/2026-12-20-execution.md``：

- 身份和角色只认服务端账号库（``auth.find_by_id`` / ``auth.is_banned``），每次现查；
  模型 / 客户端传来的角色一律不接受，``resolve_policy`` 只收账号编号。
- 个人覆盖按 ``(user_id, role)`` 只作用于**当前角色**：个人覆盖 > 当前角色默认 >
  内置系统默认；全局停用联网优先于任何覆盖（包括管理员）。降级不携带另一个角色
  的覆盖，恢复原角色后该角色的覆盖重新生效。
- 账号不存在 / 被封 / 查库失败 / 配置损坏一律 ``PolicyDenied``；管理员专属能力
  （扩展联网 ``network='extended'``、``git_remote_write``）不能通过角色默认或个人
  覆盖授予普通账号，降级后残留的管理员覆盖不会泄漏给普通账号。
- 注册 / 后台建号只写 users 表，不复制任何个人覆盖；旧账号没有配置时等同新账号。
- 配置存本模块自建的独立 SQLite 表（不改注册 / 用户表），建表与默认行只在缺表时
  初始化一次；``resolve_policy`` 每次只按 ``(user_id, role)`` 查该用户当前角色的
  一行覆盖，不做全量扫描、不写库，避免出口反复查库 / 抢写锁。
- 全局、角色默认与个人覆盖的更新都在同一个 ``db.cursor()`` 事务里完成，要么全成
  要么全不改。

管理员配置接口：``admin_get(actor_id)`` / ``admin_update(actor_id, payload)``。
``payload`` 严格白名单（未知键直接 ``ValueError``）::

    {
      "network_enabled": bool,                  # 全局停网总开关
      "extended_hosts": [str],                  # 全量替换；小写精确域名、去重、≤100 条
      "role_defaults": {                        # 局部更新，只改给出的字段
          "user":  {"run_code": bool, "network": "off"|"basic",
                    "git_local": bool, "git_remote_write": false},
          "admin": {"run_code": bool, "network": "off"|"basic"|"extended",
                    "git_local": bool, "git_remote_write": bool},
      },
      "user_id": int,                           # 个人覆盖的目标账号（写到它当前角色）
      "override": {                             # 局部更新；null = 该项恢复继承
          "run_code": bool | null,
          "network": "off"|"basic"|"extended" | null,
          "git_local": bool | null,
          "git_remote_write": bool | null,
      },                                        # {} / null = 清空当前角色的全部覆盖
    }

返回快照与 ``admin_get`` 相同; 个人覆盖按 ``(user_id, role)`` 存储，快照只列出每个
账号**当前角色**的覆盖，并带 ``role`` / ``is_admin`` 便于区分角色::

    {"network_enabled": bool, "base_hosts": [str], "extended_hosts": [str],
     "role_defaults": {"user": {...}, "admin": {...}},
     "overrides": [{"user_id": int, "role": "user"|"admin", "is_admin": bool,
                    "values": {...}, "updated_at": float}]}

``git_remote_write`` 只表示"允许申请远端写"，真正的写远端仍需后续审批任务的一次性
授权；本模块不实现审批，也不能靠它直接写远端。快照绝不返回密码 / 密码哈希。
"""
import json
import re
import sqlite3
import threading
import time
from dataclasses import dataclass

from . import auth, db

# 普通用户默认能访问的基础 HTTPS 域名（精确匹配，不含通配 / 端口 / 路径）。
#
# 口径来自 docs/superpowers/specs/2026-12-21-common-sites-design.md：保留原有 8 项，
# 按「常用网站」精确扩容到 80–120 个主机。这里只加完整 FQDN：
# - 不收通配符、协议、端口、路径，也不收任意子域；跳转 / 下载需要的每个主机单独列出；
# - 不收短链、通用代理、任意上传或任意云存储（只有明确属于某站点的下载主机）；
# - 自有基础设施（taffy.icu 及子域）只由宿主拦截，不在这里出现。
# 站点自身的内容限制（登录 / 地区 / 付费）不因为列入清单而解除。
BASE_HOSTS = (
    # 代码托管、包仓库（原有 8 项，顺序不变）
    "github.com",
    "api.github.com",
    "raw.githubusercontent.com",
    "codeload.github.com",
    "gitee.com",
    "pypi.org",
    "files.pythonhosted.org",
    "registry.npmjs.org",
    # 搜索引擎
    "baidu.com",
    "www.baidu.com",
    "bing.com",
    "www.bing.com",
    "cn.bing.com",
    "google.com",
    "www.google.com",
    "duckduckgo.com",
    "html.duckduckgo.com",
    "api.duckduckgo.com",
    "sogou.com",
    "www.sogou.com",
    # 中文社区 / 内容站
    "zhihu.com",
    "www.zhihu.com",
    "bilibili.com",
    "www.bilibili.com",
    "api.bilibili.com",          # B 站公开 API
    "csdn.net",
    "www.csdn.net",
    "blog.csdn.net",
    "juejin.cn",
    "cnblogs.com",
    "www.cnblogs.com",
    "jianshu.com",
    "www.jianshu.com",
    # 问答、百科与维基媒体
    "stackoverflow.com",
    "api.stackexchange.com",
    "baike.baidu.com",
    "zh.wikipedia.org",
    "en.wikipedia.org",
    "www.wikipedia.org",
    "wikipedia.org",
    "commons.wikimedia.org",
    "upload.wikimedia.org",
    # 模型仓库与镜像（含 HF LFS 下载主机）
    "huggingface.co",
    "cdn-lfs.huggingface.co",
    "cdn-lfs-us-1.huggingface.co",
    "cas-bridge.xethub.hf.co",
    "modelscope.cn",
    "www.modelscope.cn",
    "hf-mirror.com",
    "cdn-lfs.hf-mirror.com",
    # 国内开源镜像站
    "mirrors.tuna.tsinghua.edu.cn",
    "pypi.tuna.tsinghua.edu.cn",
    "mirrors.aliyun.com",
    "mirrors.ustc.edu.cn",
    "pypi.mirrors.ustc.edu.cn",
    "mirrors.cloud.tencent.com",
    "mirrors.huaweicloud.com",
    "repo.huaweicloud.com",
    "registry.npmmirror.com",
    # GitLab、GitHub Releases 等下载主机、前端 CDN
    "gitlab.com",
    "release-assets.githubusercontent.com",
    "objects.githubusercontent.com",
    "cdn.jsdelivr.net",
    "data.jsdelivr.com",
    "unpkg.com",
    "cdnjs.cloudflare.com",
    # 开发文档与教程
    "developer.mozilla.org",
    "www.python.org",
    "docs.python.org",
    "nodejs.org",
    "learn.microsoft.com",
    "docs.microsoft.com",
    "www.runoob.com",
    "runoob.com",
    # 学术检索
    "arxiv.org",
    "export.arxiv.org",
    "pubmed.ncbi.nlm.nih.gov",
    "www.ncbi.nlm.nih.gov",
    "api.crossref.org",
    "crossref.org",
    "api.openalex.org",
    "openalex.org",
    # 公共数据 / 天气 / 汇率 / 地理 / 测试接口
    "api.open-meteo.com",
    "open-meteo.com",
    "open.er-api.com",
    "api.frankfurter.app",
    "nominatim.openstreetmap.org",
    "www.openstreetmap.org",
    "jsonplaceholder.typicode.com",
    # 图片素材站（含图片 CDN）
    "unsplash.com",
    "api.unsplash.com",
    "images.unsplash.com",
    "pixabay.com",
    "cdn.pixabay.com",
    "www.pexels.com",
    "api.pexels.com",
    "images.pexels.com",
)

NETWORK_MODES = ("off", "basic", "extended")
ROLES = ("user", "admin")

MAX_EXTENDED_HOSTS = 100
MAX_HOST_LENGTH = 253

_OVERRIDE_FIELDS = ("run_code", "network", "git_local", "git_remote_write")

# 内置系统默认；数据库里的角色默认行初始值就是它，之后以后台配置为准。
_SYSTEM_DEFAULTS = {
    "user": {
        "run_code": True,
        "network": "basic",
        "git_local": True,
        "git_remote_write": False,
    },
    "admin": {
        "run_code": True,
        "network": "extended",
        "git_local": True,
        "git_remote_write": True,
    },
}

_SCHEMA = (
    """
    CREATE TABLE IF NOT EXISTS execution_policy_global (
        id              INTEGER PRIMARY KEY CHECK (id = 1),
        network_enabled INTEGER NOT NULL DEFAULT 1,
        extended_hosts  TEXT    NOT NULL DEFAULT '[]',
        updated_at      REAL    NOT NULL DEFAULT 0
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS execution_policy_roles (
        role             TEXT    PRIMARY KEY CHECK (role IN ('user', 'admin')),
        run_code         INTEGER NOT NULL CHECK (run_code IN (0, 1)),
        network          TEXT    NOT NULL CHECK (network IN ('off', 'basic', 'extended')),
        git_local        INTEGER NOT NULL CHECK (git_local IN (0, 1)),
        git_remote_write INTEGER NOT NULL CHECK (git_remote_write IN (0, 1)),
        updated_at       REAL    NOT NULL DEFAULT 0
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS execution_policy_overrides (
        user_id          INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
        role             TEXT    NOT NULL CHECK (role IN ('user', 'admin')),
        run_code         INTEGER,
        network          TEXT,
        git_local        INTEGER,
        git_remote_write INTEGER,
        updated_at       REAL    NOT NULL DEFAULT 0,
        PRIMARY KEY (user_id, role)
    )
    """,
)

_ALLOWED_PAYLOAD_KEYS = frozenset(
    {"network_enabled", "extended_hosts", "role_defaults", "user_id", "override"}
)

# 域名标签：字母数字开头结尾，中间允许连字符；不接受通配 / 端口 / 协议 / 中文。
_LABEL_RE = re.compile(r"^[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?$")

# 建表 / 默认行按库路径只初始化一次；之后解析走纯读查询，不再抢写锁。
_initialized = set()
_init_lock = threading.Lock()


class PolicyDenied(Exception):
    """身份失效、被封禁、无管理员权限或配置损坏：调用方不得回退到更宽权限。"""


@dataclass(frozen=True)
class Policy:
    """一次解析得到的、不可变的执行权限快照。"""

    owner: int
    is_admin: bool
    run_code: bool
    network: str                       # off / basic / extended
    allowed_hosts: tuple[str, ...]     # network == off 时为空
    git_local: bool
    git_remote_write: bool


# ---------------- 校验小工具 ----------------


def _clean_host(value):
    if not isinstance(value, str):
        raise ValueError("域名必须是字符串")
    host = value.strip().casefold()
    if not host:
        raise ValueError("域名不能为空")
    if len(host) > MAX_HOST_LENGTH:
        raise ValueError("域名太长")
    if host.startswith(".") or host.endswith("."):
        raise ValueError("域名不能以点开头或结尾")
    labels = host.split(".")
    if len(labels) < 2:
        raise ValueError("要写完整域名（至少两级）")
    if not all(_LABEL_RE.match(label) for label in labels):
        raise ValueError("域名含非法字符或通配符")
    if all(label.isdigit() for label in labels):
        raise ValueError("这里只接受域名，不接受 IP 地址")
    return host


def _clean_hosts(values):
    if not isinstance(values, (list, tuple)):
        raise ValueError("extended_hosts 必须是域名列表")
    if len(values) > MAX_EXTENDED_HOSTS:
        raise ValueError(f"扩展域名最多 {MAX_EXTENDED_HOSTS} 条")
    hosts = []
    for value in values:
        host = _clean_host(value)
        if host not in hosts:
            hosts.append(host)
    return tuple(hosts)


def _clean_network(value):
    if value not in NETWORK_MODES:
        raise ValueError("网络模式必须是 off / basic / extended")
    return value


def _db_bool(value, field):
    """数据库里的 0/1 整数转 bool；其它值说明配置被改坏了。"""
    if isinstance(value, bool) or not isinstance(value, int) or value not in (0, 1):
        raise ValueError(f"{field} 不是合法的 0/1")
    return bool(value)


def _check_role_constraints(role, values):
    """角色默认的安全硬限制：普通账号不能拿到管理员专属能力。"""
    if role == "user":
        if values.get("network") == "extended":
            raise ValueError("普通用户角色默认不能开启扩展联网")
        if values.get("git_remote_write"):
            raise ValueError("普通用户角色默认不能开启远端写")


def _validate_role_patch(role, patch):
    if not isinstance(patch, dict) or not patch:
        raise ValueError(f"角色 {role} 的默认配置必须是非空对象")
    unknown = set(patch) - set(_OVERRIDE_FIELDS)
    if unknown:
        raise ValueError(f"角色 {role} 有未知配置项：{sorted(unknown)}")
    cleaned = {}
    for field, value in patch.items():
        if field == "network":
            cleaned[field] = _clean_network(value)
        else:
            if not isinstance(value, bool):
                raise ValueError(f"角色 {role} 的 {field} 必须是布尔值")
            cleaned[field] = value
    _check_role_constraints(role, cleaned)
    return cleaned


def _validate_override_patch(patch):
    if not isinstance(patch, dict):
        raise ValueError("override 必须是对象（{} 表示清空当前角色全部覆盖）")
    unknown = set(patch) - set(_OVERRIDE_FIELDS)
    if unknown:
        raise ValueError(f"个人覆盖有未知配置项：{sorted(unknown)}")
    cleaned = {}
    for field, value in patch.items():
        if value is None:
            cleaned[field] = None
        elif field == "network":
            cleaned[field] = _clean_network(value)
        else:
            if not isinstance(value, bool):
                raise ValueError(f"个人覆盖的 {field} 必须是布尔值或 null")
            cleaned[field] = value
    return cleaned


def _check_override_role(patch, target_is_admin):
    if target_is_admin:
        return
    if patch.get("network") == "extended":
        raise ValueError("普通用户的个人覆盖不能开启扩展联网")
    if patch.get("git_remote_write") is True:
        raise ValueError("普通用户的个人覆盖不能开启远端写")


# ---------------- 存储 ----------------

def _seed(conn):
    """补全局行和两个角色的默认行；只在初始化时跑，解析路径不写库。"""
    now = time.time()
    conn.execute(
        "INSERT OR IGNORE INTO execution_policy_global "
        "(id, network_enabled, extended_hosts, updated_at) VALUES (1, 1, '[]', ?)",
        (now,),
    )
    for role, defaults in _SYSTEM_DEFAULTS.items():
        conn.execute(
            "INSERT OR IGNORE INTO execution_policy_roles "
            "(role, run_code, network, git_local, git_remote_write, updated_at) "
            "VALUES (?, ?, ?, ?, ?, ?)",
            (role, int(defaults["run_code"]), defaults["network"],
             int(defaults["git_local"]), int(defaults["git_remote_write"]), now),
        )


def _initialize():
    """建表 + 补默认行；按库路径只跑一次（缺表时由读路径重试再次调用）。"""
    path = db.DB_PATH
    if path in _initialized:
        return
    with _init_lock:
        if path in _initialized:
            return
        with db.cursor() as conn:
            for statement in _SCHEMA:
                conn.execute(statement)
            _seed(conn)
        _initialized.add(path)


def _parse_extended_hosts(raw):
    try:
        data = json.loads(raw)
    except (TypeError, ValueError) as exc:
        raise ValueError("extended_hosts 不是合法 JSON") from exc
    if not isinstance(data, list):
        raise ValueError("extended_hosts 必须是列表")
    return _clean_hosts(data)


def _role_record_from_row(row):
    return {
        "run_code": _db_bool(row["run_code"], "run_code"),
        "network": _clean_network(row["network"]),
        "git_local": _db_bool(row["git_local"], "git_local"),
        "git_remote_write": _db_bool(row["git_remote_write"], "git_remote_write"),
    }


def _override_value(field, raw):
    if field == "network":
        return _clean_network(raw)
    return _db_bool(raw, field)


def _override_values_from_row(row, user_id, role):
    values = {}
    try:
        for field in _OVERRIDE_FIELDS:
            raw = row[field]
            if raw is not None:
                values[field] = _override_value(field, raw)
    except ValueError as exc:
        raise PolicyDenied(
            f"执行策略配置损坏：个人覆盖（用户 {user_id} / {role}：{exc}）"
        ) from exc
    return values


def _read_global(conn):
    row = conn.execute(
        "SELECT network_enabled, extended_hosts FROM execution_policy_global WHERE id = 1"
    ).fetchone()
    try:
        if row is None:
            raise ValueError("缺少全局配置行")
        return {
            "network_enabled": _db_bool(row["network_enabled"], "network_enabled"),
            "extended_hosts": _parse_extended_hosts(row["extended_hosts"]),
        }
    except ValueError as exc:
        raise PolicyDenied(f"执行策略配置损坏：全局设置（{exc}）") from exc


def _read_role(conn, role):
    row = conn.execute(
        "SELECT run_code, network, git_local, git_remote_write "
        "FROM execution_policy_roles WHERE role = ?",
        (role,),
    ).fetchone()
    try:
        if row is None:
            raise ValueError("缺少角色默认行")
        values = _role_record_from_row(row)
        _check_role_constraints(role, values)
        return values
    except ValueError as exc:
        raise PolicyDenied(f"执行策略配置损坏：角色默认（{role}：{exc}）") from exc


def _read_override(conn, user_id, role):
    """只查这一行当前角色的覆盖；没有配置返回空 dict。"""
    row = conn.execute(
        "SELECT run_code, network, git_local, git_remote_write "
        "FROM execution_policy_overrides WHERE user_id = ? AND role = ?",
        (user_id, role),
    ).fetchone()
    if row is None:
        return {}
    return _override_values_from_row(row, user_id, role)


def _snapshot(conn):
    """管理员快照：全局 + 两个角色默认 + 各账号**当前角色**的覆盖。"""
    global_state = _read_global(conn)
    role_defaults = {role: _read_role(conn, role) for role in ROLES}
    rows = conn.execute(
        "SELECT o.user_id, o.role, o.run_code, o.network, o.git_local, "
        "o.git_remote_write, o.updated_at, u.is_admin "
        "FROM execution_policy_overrides o JOIN users u ON u.id = o.user_id "
        "WHERE o.role = CASE WHEN u.is_admin = 1 THEN 'admin' ELSE 'user' END "
        "ORDER BY o.user_id"
    ).fetchall()
    overrides = []
    for row in rows:
        user_id = int(row["user_id"])
        role = row["role"]
        overrides.append({
            "user_id": user_id,
            "role": role,
            "is_admin": bool(row["is_admin"]),
            "values": _override_values_from_row(row, user_id, role),
            "updated_at": float(row["updated_at"] or 0),
        })
    return {
        "network_enabled": global_state["network_enabled"],
        "base_hosts": list(BASE_HOSTS),
        "extended_hosts": list(global_state["extended_hosts"]),
        "role_defaults": role_defaults,
        "overrides": overrides,
    }


def _with_read_retry(loader):
    """跑一次纯读加载；只有缺表（旧库 / 表被删）才重新初始化一次并重试。"""
    try:
        _initialize()
        with db.cursor() as conn:
            return loader(conn)
    except PolicyDenied:
        raise
    except sqlite3.OperationalError as exc:
        if "no such table" not in str(exc).lower():
            raise PolicyDenied("执行策略配置读取失败") from exc
        _initialized.discard(db.DB_PATH)
        try:
            _initialize()
            with db.cursor() as conn:
                return loader(conn)
        except PolicyDenied:
            raise
        except Exception as exc2:                 # noqa: BLE001
            raise PolicyDenied("执行策略配置读取失败") from exc2
    except Exception as exc:                       # noqa: BLE001
        raise PolicyDenied("执行策略配置读取失败") from exc


# ---------------- 身份 ----------------

def _require_user(owner):
    if isinstance(owner, bool) or not isinstance(owner, int) or owner <= 0:
        raise PolicyDenied("缺少有效的服务端账号身份")
    try:
        user = auth.find_by_id(owner)
    except Exception as exc:                     # noqa: BLE001
        raise PolicyDenied("账号库读取失败") from exc
    if not user:
        raise PolicyDenied("账号不存在或已被删除")
    try:
        banned = auth.is_banned(user)
    except Exception as exc:                     # noqa: BLE001
        raise PolicyDenied("账号状态读取失败") from exc
    if banned:
        raise PolicyDenied("账号已被封禁")
    return user


def _require_admin(actor_id):
    user = _require_user(actor_id)
    if not user.get("is_admin"):
        raise PolicyDenied("要管理员权限")
    return user


# ---------------- 对外接口 ----------------

def _allowed_hosts(network, extended_hosts):
    if network == "off":
        return ()
    if network == "basic":
        return BASE_HOSTS
    hosts = []
    for host in BASE_HOSTS + extended_hosts:
        if host not in hosts:
            hosts.append(host)
    return tuple(hosts)


def resolve_policy(owner):
    """按服务端真实账号实时解析执行权限；任何异常都拒绝而不是放行。"""
    user = _require_user(owner)
    is_admin = bool(user.get("is_admin"))
    role = "admin" if is_admin else "user"
    user_id = int(user["id"])

    def load(conn):
        return (
            _read_global(conn),
            _read_role(conn, role),
            _read_override(conn, user_id, role),
        )

    global_state, defaults, override = _with_read_retry(load)

    def pick(field):
        return override[field] if field in override else defaults[field]

    run_code = pick("run_code")
    network = pick("network")
    git_local = pick("git_local")
    git_remote_write = pick("git_remote_write")

    # 覆盖按当前角色写入；这里再兜底一次，防止历史脏数据 / 手工改库越权。
    if not is_admin:
        if network == "extended":
            network = defaults["network"]
        if git_remote_write:
            git_remote_write = defaults["git_remote_write"]

    # 全局停用联网优先于任何个人覆盖 / 角色默认 / 管理员权限。
    if not global_state["network_enabled"]:
        network = "off"

    return Policy(
        owner=user_id,
        is_admin=is_admin,
        run_code=run_code,
        network=network,
        allowed_hosts=_allowed_hosts(network, global_state["extended_hosts"]),
        git_local=git_local,
        git_remote_write=git_remote_write,
    )


def admin_get(actor_id):
    """管理员读全局 / 角色默认 / 各账号当前角色个人覆盖快照（不含密码）。"""
    _require_admin(actor_id)
    return _with_read_retry(_snapshot)


def _normalize_payload(payload):
    if not isinstance(payload, dict):
        raise ValueError("配置载荷必须是对象")
    if not payload:
        raise ValueError("没有要更新的配置")
    unknown = set(payload) - _ALLOWED_PAYLOAD_KEYS
    if unknown:
        raise ValueError(f"未知配置项：{sorted(unknown)}")

    changes = {
        "network_enabled": None,
        "extended_hosts": None,
        "role_defaults": {},
        "user_id": None,
        "override": None,
    }
    if "network_enabled" in payload:
        value = payload["network_enabled"]
        if not isinstance(value, bool):
            raise ValueError("network_enabled 必须是布尔值")
        changes["network_enabled"] = value

    if "extended_hosts" in payload:
        changes["extended_hosts"] = _clean_hosts(payload["extended_hosts"])

    if "role_defaults" in payload:
        roles = payload["role_defaults"]
        if not isinstance(roles, dict) or not roles:
            raise ValueError("role_defaults 必须是非空对象")
        unknown_roles = set(roles) - set(ROLES)
        if unknown_roles:
            raise ValueError(f"未知角色：{sorted(unknown_roles)}")
        for role, patch in roles.items():
            changes["role_defaults"][role] = _validate_role_patch(role, patch)

    if "user_id" in payload:
        user_id = payload["user_id"]
        if isinstance(user_id, bool) or not isinstance(user_id, int) or user_id <= 0:
            raise ValueError("user_id 必须是正整数账号编号")
        changes["user_id"] = user_id

    if "override" in payload:
        patch = payload["override"]
        # 显式 null 与 {} 等价：清空目标账号当前角色的全部覆盖。
        changes["override"] = {} if patch is None else _validate_override_patch(patch)

    if changes["user_id"] is None and "override" in payload:
        raise ValueError("给个人覆盖时必须同时给 user_id")
    if changes["user_id"] is not None and "override" not in payload:
        raise ValueError("给了 user_id 就要同时给 override")
    return changes


def _write_override(conn, user_id, role, values, now):
    conn.execute(
        "DELETE FROM execution_policy_overrides WHERE user_id = ? AND role = ?",
        (user_id, role),
    )
    if not values:
        return
    conn.execute(
        "INSERT INTO execution_policy_overrides "
        "(user_id, role, run_code, network, git_local, git_remote_write, updated_at) "
        "VALUES (?, ?, ?, ?, ?, ?, ?)",
        (
            user_id,
            role,
            None if "run_code" not in values else int(values["run_code"]),
            values.get("network"),
            None if "git_local" not in values else int(values["git_local"]),
            None if "git_remote_write" not in values else int(values["git_remote_write"]),
            now,
        ),
    )


def admin_update(actor_id, payload):
    """管理员更新全局开关 / 角色默认 / 个人覆盖；校验通过后一个事务写完。"""
    _require_admin(actor_id)
    changes = _normalize_payload(payload)

    _initialize()
    now = time.time()
    with db.cursor() as conn:
        # 先把要合并的现状和真实角色读完，再统一写；任何异常由 db.cursor 回滚。
        role_rows = {
            role: _read_role(conn, role) for role in changes["role_defaults"]
        }
        target_role = None
        current_override = {}
        if changes["user_id"] is not None:
            try:
                row = conn.execute(
                    "SELECT is_admin FROM users WHERE id = ?", (changes["user_id"],)
                ).fetchone()
            except sqlite3.Error as exc:
                raise PolicyDenied("目标账号读取失败") from exc
            if row is None:
                raise ValueError("目标用户不存在")
            target_role = "admin" if row["is_admin"] else "user"
            _check_override_role(changes["override"], target_role == "admin")
            current_override = _read_override(conn, changes["user_id"], target_role)

        if changes["network_enabled"] is not None:
            conn.execute(
                "UPDATE execution_policy_global SET network_enabled = ?, updated_at = ? "
                "WHERE id = 1",
                (int(changes["network_enabled"]), now),
            )
        if changes["extended_hosts"] is not None:
            conn.execute(
                "UPDATE execution_policy_global SET extended_hosts = ?, updated_at = ? "
                "WHERE id = 1",
                (json.dumps(list(changes["extended_hosts"])), now),
            )

        for role, patch in changes["role_defaults"].items():
            merged = dict(role_rows[role])
            merged.update(patch)
            conn.execute(
                "UPDATE execution_policy_roles SET run_code = ?, network = ?, "
                "git_local = ?, git_remote_write = ?, updated_at = ? WHERE role = ?",
                (
                    int(merged["run_code"]),
                    merged["network"],
                    int(merged["git_local"]),
                    int(merged["git_remote_write"]),
                    now,
                    role,
                ),
            )

        if changes["user_id"] is not None:
            if changes["override"]:
                for field, value in changes["override"].items():
                    if value is None:
                        current_override.pop(field, None)
                    else:
                        current_override[field] = value
            else:
                # override 为空对象 = 清空该账号当前角色的全部覆盖；其它角色保留。
                current_override = {}
            _write_override(conn, changes["user_id"], target_role, current_override, now)

        snapshot = _snapshot(conn)

    return snapshot


__all__ = [
    "BASE_HOSTS",
    "MAX_EXTENDED_HOSTS",
    "NETWORK_MODES",
    "Policy",
    "PolicyDenied",
    "ROLES",
    "admin_get",
    "admin_update",
    "resolve_policy",
]
