"""后台执行与联网权限：``GET/PATCH /api/admin/execution-policy``。

口径来自 ``docs/superpowers/specs/2026-12-20-execution.md`` 的 Task 2 最后一步：
后台用户管理里接全局开关、角色默认和个人覆盖；身份只认服务端账号库，普通用户
既读不到也改不了，配置错误只回 400/403，存储损坏或内部异常只回安全的 503。

测试办法跟 ``tests/test_memory_flow.py`` / ``tests/test_static_guard.py`` 一样：
用真实临时 SQLite、真实 ``auth.create_user`` / ``auth.register`` / token，按 ASGI
协议把现网 app 真跑一遍；不 mock 账号库，也不连外部网络。
"""
import asyncio
import importlib.util
import json
import os
import sys
import types

import pytest

from deck import auth, db, execution_policy

_MISSING = object()


def _import_app():
    """只为 import 期扫清两个与本任务无关的环境缺口（照其它用例的做法）：

    - app.py 顶层 ``import websockets``（语音代理的 WS 用），测试环境没装时补个空模块；
    - ``app.mount('/novnc', StaticFiles('/usr/share/novnc'))`` 在目录不存在时 import
      期就抛 RuntimeError（CI 没装 noVNC），这里让那一次存在性检查通过——测试不会
      请求 /novnc。
    """
    stubbed_ws = None
    if importlib.util.find_spec("websockets") is None:
        stubbed_ws = types.ModuleType("websockets")
        sys.modules["websockets"] = stubbed_ws
    real_isdir = os.path.isdir

    def _isdir(path):
        return True if str(path) == "/usr/share/novnc" else real_isdir(path)

    os.path.isdir = _isdir
    try:
        from deck.web import app as app_module
    finally:
        os.path.isdir = real_isdir
        if stubbed_ws is not None:                  # 别把桩留给别的测试
            sys.modules.pop("websockets", None)
    return app_module


web_app = _import_app()


# ---------------- 迷你 ASGI 客户端（不依赖 httpx / TestClient） ----------------

def _asgi_call(method, path, cookie="", body=b"", content_type="application/json"):
    """按 ASGI 协议真跑一次请求，返回 (状态码, 小写头字典, 响应体 bytes)。"""
    raw_path, _, query = path.partition("?")
    header_items = [(b"host", b"testserver")]
    if cookie:
        header_items.append((b"cookie", f"{auth.COOKIE_NAME}={cookie}".encode("latin-1")))
    if body:
        header_items.append((b"content-length", str(len(body)).encode("latin-1")))
        header_items.append((b"content-type", content_type.encode("latin-1")))
    scope = {
        "type": "http",
        "asgi": {"version": "3.0", "spec_version": "2.3"},
        "http_version": "1.1",
        "method": method,
        "scheme": "http",
        "path": raw_path,
        "raw_path": raw_path.encode("utf-8"),
        "query_string": query.encode("utf-8"),
        "root_path": "",
        "headers": header_items,
        "client": ("127.0.0.1", 51234),
        "server": ("testserver", 80),
    }
    messages = []

    async def run():
        response_complete = asyncio.Event()
        request_delivered = False

        async def receive():
            nonlocal request_delivered
            if request_delivered:
                await response_complete.wait()
                return {"type": "http.disconnect"}
            request_delivered = True
            return {"type": "http.request", "body": body, "more_body": False}

        async def send(message):
            messages.append(message)
            if message["type"] == "http.response.body" and not message.get("more_body", False):
                response_complete.set()

        try:
            # 真挂住时宁可失败也别把 CI 卡死
            await asyncio.wait_for(web_app.app(scope, receive, send), timeout=15)
        finally:
            response_complete.set()

    asyncio.run(run())
    start = next(m for m in messages if m["type"] == "http.response.start")
    payload = b"".join(
        m.get("body", b"") for m in messages if m["type"] == "http.response.body"
    )
    return start["status"], payload


def _json(body):
    if not body:
        return None
    try:
        return json.loads(body.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        return None


# ---------------- 夹具：真实临时库 + 真实账号 ----------------

@pytest.fixture(autouse=True)
def fresh_db(tmp_path, monkeypatch):
    """每条用例一个真实临时库；密码哈希换成固定串，省掉几百毫秒 bcrypt。"""
    monkeypatch.setattr(db, "DB_PATH", str(tmp_path / "execution-admin.db"))
    monkeypatch.setattr(db, "_ready", False)
    monkeypatch.setattr(auth, "hash_password", lambda password: "test$" + password)
    db.init()
    yield
    monkeypatch.setattr(db, "_ready", False)


def make_user(name="someone", is_admin=False):
    user, err = auth.create_user(name, "password123", is_admin=is_admin)
    assert not err, err
    return user


def make_admin(name="boss"):
    return make_user(name, is_admin=True)


def register_invitee(name, inviter):
    user, err = auth.register(name, "password123", inviter["invite_code"])
    assert not err, err
    return user


def token_of(user):
    """真实登录 token（库里只存哈希，resolve_token 能认出来）。"""
    return auth.issue_token(user["id"])


def call(method, path, token=None, payload=_MISSING, raw=None):
    """直接过 ASGI：body 既可以是 Python 对象，也可以是原始 bytes。"""
    body = b""
    if raw is not None:
        body = raw if isinstance(raw, bytes) else raw.encode("utf-8")
    elif payload is not _MISSING:
        body = json.dumps(payload).encode("utf-8")
    status, response = _asgi_call(method, path, cookie=token or "", body=body)
    return status, _json(response), response


def get_policy(admin=None, token=None, user=None):
    """管理员读策略；不传管理员就现造一个。"""
    if token is None:
        actor = admin or make_admin()
        token = token_of(actor)
    return call("GET", "/api/admin/execution-policy", token=token)


def patch_policy(actor_or_token, payload):
    token = actor_or_token
    if not isinstance(actor_or_token, str):
        token = token_of(actor_or_token)
    return call("PATCH", "/api/admin/execution-policy", token=token, payload=payload)


def exec_sql(statement, params=()):
    with db.cursor() as conn:
        conn.execute(statement, params)


# ---------------- 鉴权：未登录 / 普通用户 / 管理员 ----------------

def test_未登录不能读写执行权限():
    status, data, _ = call("GET", "/api/admin/execution-policy")
    assert status == 401
    assert data and data.get("detail")

    status, data, _ = call(
        "PATCH", "/api/admin/execution-policy",
        payload={"network_enabled": False},
    )
    assert status == 401


def test_普通用户读不到也改不了执行权限():
    admin = make_admin()
    normal = make_user("member")
    token = token_of(normal)

    before = execution_policy.admin_get(admin["id"])

    status, _data, _ = call("GET", "/api/admin/execution-policy", token=token)
    assert status == 403

    status, _data, _ = call(
        "PATCH", "/api/admin/execution-policy",
        token=token,
        payload={"network_enabled": False},
    )
    assert status == 403

    # 被拒绝的请求不能留下任何改动
    assert execution_policy.admin_get(admin["id"]) == before
    assert before["network_enabled"] is True


def test_管理员被降级后立即失去接口权限():
    admin = make_admin()
    token = token_of(admin)
    assert call("GET", "/api/admin/execution-policy", token=token)[0] == 200

    exec_sql("UPDATE users SET is_admin = 0 WHERE id = ?", (admin["id"],))
    assert call("GET", "/api/admin/execution-policy", token=token)[0] == 403
    assert call(
        "PATCH", "/api/admin/execution-policy",
        token=token, payload={"network_enabled": False},
    )[0] == 403


def test_管理员被删除后登录态失效():
    admin = make_admin()
    token = token_of(admin)
    exec_sql("DELETE FROM users WHERE id = ?", (admin["id"],))
    # 账号没了，登录中间件先当未登录处理
    status, _data, _ = call("GET", "/api/admin/execution-policy", token=token)
    assert status in (401, 403)


# ---------------- 管理员读配置 ----------------

def test_管理员读取默认执行策略快照():
    status, data, _ = get_policy()
    assert status == 200
    assert set(data) == {
        "network_enabled", "base_hosts", "extended_hosts",
        "role_defaults", "overrides",
    }
    assert data["network_enabled"] is True
    assert data["extended_hosts"] == []
    assert data["base_hosts"] == list(execution_policy.BASE_HOSTS)
    assert data["role_defaults"] == {
        "user": {
            "run_code": True, "network": "basic",
            "git_local": True, "git_remote_write": False,
        },
        "admin": {
            "run_code": True, "network": "extended",
            "git_local": True, "git_remote_write": True,
        },
    }
    assert data["overrides"] == []


def test_策略快照不返回密码或哈希():
    admin = make_admin()
    status, data, raw = get_policy(admin)
    assert status == 200
    dumped = raw.decode("utf-8")
    assert "password" not in dumped
    assert "password_hash" not in dumped
    assert "test$password123" not in dumped


# ---------------- 角色默认：改完立即影响解析 ----------------

def test_管理员修改普通用户角色默认并立即生效():
    admin = make_admin()
    normal = make_user("member")
    token = token_of(admin)

    status, data, _ = call(
        "PATCH", "/api/admin/execution-policy", token=token,
        payload={"role_defaults": {"user": {"network": "off", "run_code": False}}},
    )
    assert status == 200
    assert data["role_defaults"]["user"]["network"] == "off"
    assert data["role_defaults"]["user"]["run_code"] is False
    # 没提交的字段保持不变
    assert data["role_defaults"]["user"]["git_local"] is True
    assert data["role_defaults"]["admin"] == {
        "run_code": True, "network": "extended",
        "git_local": True, "git_remote_write": True,
    }

    policy = execution_policy.resolve_policy(normal["id"])
    assert policy.network == "off"
    assert policy.allowed_hosts == ()
    assert policy.run_code is False
    # 管理员自己不受普通用户默认影响
    admin_policy = execution_policy.resolve_policy(admin["id"])
    assert admin_policy.network == "extended"
    assert admin_policy.run_code is True


def test_角色升降级由服务端账号库决定():
    admin = make_admin()
    normal = make_user("member")

    exec_sql("UPDATE users SET is_admin = 1 WHERE id = ?", (normal["id"],))
    promoted = execution_policy.resolve_policy(normal["id"])
    assert promoted.is_admin is True
    assert promoted.network == "extended"

    # 管理员才能给这个账号加扩展联网的个人覆盖
    status, _data, _ = patch_policy(admin, {
        "user_id": normal["id"],
        "override": {"network": "extended", "git_remote_write": True},
    })
    assert status == 200
    assert execution_policy.resolve_policy(normal["id"]).git_remote_write is True

    # 降级后残留的管理员覆盖立即失效（回落到普通用户角色默认）
    exec_sql("UPDATE users SET is_admin = 0 WHERE id = ?", (normal["id"],))
    demoted = execution_policy.resolve_policy(normal["id"])
    assert demoted.is_admin is False
    assert demoted.network == "basic"
    assert demoted.git_remote_write is False

    # 个人覆盖按角色分开存：再升回管理员，原来那份管理员覆盖重新生效
    exec_sql("UPDATE users SET is_admin = 1 WHERE id = ?", (normal["id"],))
    again = execution_policy.resolve_policy(normal["id"])
    assert again.network == "extended"
    assert again.git_remote_write is True


# ---------------- 个人覆盖与恢复继承 ----------------

def test_个人覆盖优先于角色默认且可恢复继承():
    admin = make_admin()
    normal = make_user("member")
    token = token_of(admin)

    status, data, _ = call(
        "PATCH", "/api/admin/execution-policy", token=token,
        payload={"user_id": normal["id"], "override": {
            "run_code": False, "network": "off", "git_local": False,
        }},
    )
    assert status == 200
    assert len(data["overrides"]) == 1
    assert data["overrides"][0]["user_id"] == normal["id"]
    assert data["overrides"][0]["is_admin"] is False
    assert data["overrides"][0]["values"] == {
        "run_code": False, "network": "off", "git_local": False,
    }
    policy = execution_policy.resolve_policy(normal["id"])
    assert policy.run_code is False
    assert policy.network == "off"
    assert policy.git_local is False

    # 单项恢复继承：只传 null 的那一项回到角色默认，其它覆盖保留
    status, data, _ = call(
        "PATCH", "/api/admin/execution-policy", token=token,
        payload={"user_id": normal["id"], "override": {"network": None}},
    )
    assert status == 200
    assert data["overrides"][0]["values"] == {
        "run_code": False, "git_local": False,
    }
    policy = execution_policy.resolve_policy(normal["id"])
    assert policy.network == "basic"
    assert policy.run_code is False

    # 清空全部覆盖：全部回到角色默认
    status, data, _ = call(
        "PATCH", "/api/admin/execution-policy", token=token,
        payload={"user_id": normal["id"], "override": {}},
    )
    assert status == 200
    assert data["overrides"] == []
    policy = execution_policy.resolve_policy(normal["id"])
    assert policy.run_code is True
    assert policy.network == "basic"
    assert policy.git_local is True


def test_新注册账号继承当时的角色默认且不写个人覆盖():
    admin = make_admin()
    patch_policy(admin, {"role_defaults": {"user": {"git_local": False}}})
    newcomer = register_invitee("newbie", admin)

    policy = execution_policy.resolve_policy(newcomer["id"])
    assert policy.git_local is False
    assert policy.is_admin is False

    status, data, _ = get_policy(admin)
    assert status == 200
    assert data["overrides"] == []
    with db.cursor() as conn:
        count = conn.execute(
            "SELECT COUNT(*) FROM execution_policy_overrides"
        ).fetchone()[0]
    assert count == 0


# ---------------- 扩展域名 / 全局联网开关 ----------------

def test_扩展域名逐行规范化且只对管理员生效():
    admin = make_admin()
    normal = make_user("member")

    status, data, _ = patch_policy(admin, {"extended_hosts": [
        "Example.COM", "api.anthropic.com", "example.com",
    ]})
    assert status == 200
    assert data["extended_hosts"] == ["example.com", "api.anthropic.com"]

    admin_policy = execution_policy.resolve_policy(admin["id"])
    assert "example.com" in admin_policy.allowed_hosts
    normal_policy = execution_policy.resolve_policy(normal["id"])
    assert normal_policy.network == "basic"
    assert "example.com" not in normal_policy.allowed_hosts


def test_联网总开关关闭后所有人都被强制断网():
    admin = make_admin()
    normal = make_user("member")
    patch_policy(admin, {"user_id": normal["id"], "override": {"network": "basic"}})

    status, data, _ = patch_policy(admin, {"network_enabled": False})
    assert status == 200
    assert data["network_enabled"] is False
    for user in (admin, normal):
        policy = execution_policy.resolve_policy(user["id"])
        assert policy.network == "off"
        assert policy.allowed_hosts == ()
        # 停网只关网络，代码执行和本地 Git 不受影响
        assert policy.run_code is True
        assert policy.git_local is True

    status, data, _ = patch_policy(admin, {"network_enabled": True})
    assert status == 200
    assert data["network_enabled"] is True


# ---------------- 非法配置：一律 400，且不改动任何状态 ----------------

def test_请求体必须是严格的JSON对象():
    admin = make_admin()
    token = token_of(admin)
    before = execution_policy.admin_get(admin["id"])

    for raw in (b"", b"{", b"null", b"[]", b'"x"', b"123", b"true"):
        status, _data, _ = call(
            "PATCH", "/api/admin/execution-policy", token=token, raw=raw,
        )
        assert status == 400, raw

    assert execution_policy.admin_get(admin["id"]) == before


def test_未知字段和不合法取值一律拒绝():
    admin = make_admin()
    normal = make_user("member")
    before = execution_policy.admin_get(admin["id"])

    cases = {
        "未知顶层字段": {"bogus": 1},
        "冒充操作者编号": {"actor_id": admin["id"], "network_enabled": False},
        "空载荷": {},
        "开关不是布尔": {"network_enabled": "false"},
        "开关是整数": {"network_enabled": 0},
        "域名不是列表": {"extended_hosts": "example.com"},
        "通配域名": {"extended_hosts": ["*.example.com"]},
        "带协议": {"extended_hosts": ["https://example.com"]},
        "带端口": {"extended_hosts": ["example.com:443"]},
        "IP 地址": {"extended_hosts": ["127.0.0.1"]},
        "单标签域名": {"extended_hosts": ["localhost"]},
        "普通用户默认开扩展联网": {"role_defaults": {"user": {"network": "extended"}}},
        "普通用户默认开远端写": {"role_defaults": {"user": {"git_remote_write": True}}},
        "未知角色": {"role_defaults": {"guest": {"run_code": False}}},
        "覆盖缺用户": {"override": {"run_code": False}},
        "覆盖缺内容": {"user_id": normal["id"]},
        "用户编号不是整数": {"user_id": "1", "override": {"run_code": False}},
        "用户编号是布尔": {"user_id": True, "override": {"run_code": False}},
        "目标用户不存在": {"user_id": 99999, "override": {"run_code": False}},
        "普通用户覆盖开扩展联网": {
            "user_id": normal["id"], "override": {"network": "extended"},
        },
        "普通用户覆盖开远端写": {
            "user_id": normal["id"], "override": {"git_remote_write": True},
        },
        "覆盖字段未知": {
            "user_id": normal["id"], "override": {"host": "github.com"},
        },
    }
    token = token_of(admin)
    for label, payload in cases.items():
        status, data, _ = call(
            "PATCH", "/api/admin/execution-policy", token=token, payload=payload,
        )
        assert status == 400, label
        assert data and data.get("detail"), label

    assert execution_policy.admin_get(admin["id"]) == before


def test_一次提交里有一项不合法就整批不生效():
    admin = make_admin()
    normal = make_user("member")
    token = token_of(admin)
    before = execution_policy.admin_get(admin["id"])

    # 前两项合法、最后一项越权：要么全成要么全不改
    status, _data, _ = call(
        "PATCH", "/api/admin/execution-policy", token=token,
        payload={
            "network_enabled": False,
            "extended_hosts": ["api.anthropic.com"],
            "user_id": normal["id"],
            "override": {"network": "extended"},
        },
    )
    assert status == 400
    assert execution_policy.admin_get(admin["id"]) == before


# ---------------- 故障：安全的 503，不泄漏内部异常 ----------------

def test_策略存储损坏时返回安全503():
    admin = make_admin()
    token = token_of(admin)
    # 先正常读一次，把策略表建出来（本模块自己建表，db.init 不管它）
    assert execution_policy.admin_get(admin["id"])["network_enabled"] is True
    exec_sql("UPDATE execution_policy_global SET network_enabled = 2 WHERE id = 1")

    status, data, raw = call("GET", "/api/admin/execution-policy", token=token)
    assert status == 503
    detail = (data or {}).get("detail") or ""
    assert detail
    dumped = raw.decode("utf-8")
    for leak in ("损坏", "sqlite", "Traceback", "execution_policy_global"):
        assert leak not in dumped

    # 改角色默认时也会读快照：配置坏着就整体失败，不能只写一半
    exec_sql("DELETE FROM execution_policy_roles WHERE role = 'user'")
    status, _data, _ = call(
        "PATCH", "/api/admin/execution-policy", token=token,
        payload={"role_defaults": {"user": {"network": "off"}}},
    )
    assert status == 503


def test_内部异常只回安全503不泄漏原文(monkeypatch):
    admin = make_admin()
    token = token_of(admin)

    def boom(_actor_id):
        raise RuntimeError("secret db path /root/private/x.db")

    monkeypatch.setattr(execution_policy, "admin_get", boom)
    status, data, raw = call("GET", "/api/admin/execution-policy", token=token)
    assert status == 503
    dumped = raw.decode("utf-8")
    assert "secret db path" not in dumped
    assert "RuntimeError" not in dumped
    assert (data or {}).get("detail")


def test_配置读取偶发失败不会把权限放宽(monkeypatch):
    """存储层异常时接口拒绝，而不是回一份「默认全开」的快照。"""
    admin = make_admin()
    token = token_of(admin)

    def boom(_conn):
        raise RuntimeError("db down")

    monkeypatch.setattr(execution_policy, "_read_global", boom)
    status, data, _ = call("GET", "/api/admin/execution-policy", token=token)
    assert status == 503
    assert (data or {}).get("detail")


# ---------------- 后台页面静态守卫 ----------------

def _read(*parts):
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    with open(os.path.join(root, *parts), encoding="utf-8") as fp:
        return fp.read()


def test_用户管理页有可折叠的执行与联网权限区():
    html = _read("deck", "web", "static", "admin.html")
    assert "执行与联网权限" in html
    for element_id in (
        "exec-policy-panel",
        "exec-policy-toggle",
        "exec-policy-body",
        "ep-network-enabled",
        "ep-user-run-code",
        "ep-user-git-local",
        "ep-user-network",
        "ep-admin-run-code",
        "ep-admin-git-local",
        "ep-admin-git-remote-write",
        "ep-admin-network",
        "ep-base-hosts",
        "ep-extended-hosts",
        "ep-save-global",
        "ep-global-msg",
        "user-policy-modal",
        "user-policy-body",
        "user-policy-save",
        "user-policy-reset",
    ):
        assert f'id="{element_id}"' in html, element_id
    # 建用户区上方；折叠区默认收起
    assert html.index('id="exec-policy-panel"') < html.index('id="user-create"')
    # 提示新注册继承角色默认，远端写仍需审批
    assert "新注册" in html
    assert "继承" in html
    assert "仍需审批" in html


def test_后台脚本接真实接口并给用户行加个人设置():
    js = _read("deck", "web", "static", "admin.js")
    html = _read("deck", "web", "static", "admin.html")
    assert "/api/admin/execution-policy" in js
    assert "'PATCH'" in js
    assert "个人设置" in js
    assert "userPolicyId" in js
    assert "恢复继承" in js
    # 改过前端脚本就要换缓存版本号，免得用户拿到旧的 admin.js
    assert "/static/admin.js?v=" in html
    assert "admin.js?v=20261226-memory-model" in html
