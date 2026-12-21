"""网页会话 Git 一次性确认：受鉴权 REST + 本人明确同意 / 拒绝 + 浏览器端紧凑卡片。

验收口径（task-45，依赖已完成的 task-44 审批状态机）：

- ``GET /api/sessions/{session_id}/git-approvals`` 只返回**当前登录账号、当前会话**
  仍待确认的公开摘要；跨账号 / 跨会话一律 404，未登录 401，响应 no-store，不含凭据。
- ``POST /api/sessions/{session_id}/git-approvals/{approval_id}`` 只处理登录本人的
  待确认记录；请求体必须是严格 JSON ``{"approved": <bool>}``（1 / "true" / null /
  多字段 / 非 JSON 一律 400）；还必须带自定义同源请求头 ``X-Git-Approval: 1`` 且
  ``Origin`` 与本站一致（挡跨站表单 / 简单请求，跨站 403）。批准后进入 approved，
  只能被重新执行的操作一次性消费；重复批准 / 已拒绝 / 过期都失败。
- 审批决定入口不注册为模型工具：模型既看不到也传不了 approved。
- 浏览器端只在**有待办**时于输入区上方显示紧凑卡片；动作、项目、远端（醒目）、
  目标提交、分支、文件、剩余有效期都用 textContent 渲染；点「同意一次 / 拒绝」
  才 POST；成功后明确提示「要让助手再次执行同一操作」；不自动发送任何模型消息；
  切会话 / 离线 / 过期立即清掉；旧会话迟到的回包不能画到新会话上。

所有用例只用临时真实账号库 / 会话 / 审批：不联网、不执行 Git、不调用模型。
"""
import asyncio
import importlib
import importlib.util
import json
import mimetypes
import os
import re
import sys
import types
from pathlib import Path
from urllib.parse import urlsplit

import pytest

from deck import auth, db, git_approval, store

HEAD = "1" * 40
TARGET = "2" * 40
WORKTREE = "3" * 64
REMOTE = "https://github.com/alice/demo.git"
STATIC_DIR = (Path(__file__).resolve().parents[1] / "deck" / "web" / "static").resolve()
INDEX_HTML = STATIC_DIR / "index.html"
FAKE_ORIGIN = "http://git-web.test"

SUMMARY_KEYS = {
    "approval_id",
    "operation_digest",
    "status",
    "action",
    "path",
    "remote",
    "branch",
    "head",
    "target",
    "worktree_digest",
    "files",
    "expires_in",
}


# ---------------- 导入 web app（照 tests/test_memory_flow.py 的做法） ----------------


def _import_web_app():
    """只为 import 期扫清两个与本任务无关的环境缺口，运行行为一点不改：

    - app.py 顶层 ``import websockets``（语音代理的 WS 用），测试环境没装时补空模块；
    - ``app.mount('/novnc', StaticFiles('/usr/share/novnc'))`` 在目录不存在时 import
      期就抛 RuntimeError；这里让那一次存在性检查通过（测试不会请求 /novnc）。
    """
    if "deck.web.app" in sys.modules:
        return sys.modules["deck.web.app"]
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
        if stubbed_ws is not None:
            sys.modules.pop("websockets", None)
    return app_module


web_app = _import_web_app()


# ---------------- 迷你 ASGI 客户端（不依赖 httpx / TestClient） ----------------


def _asgi_call(method, path, headers=None, body=b""):
    """按 ASGI 协议真跑一次请求，返回 (状态码, 小写头字典, 响应体)。"""
    raw_path, _, query = path.partition("?")
    header_items = [(b"host", b"testserver")]
    for key, value in (headers or {}).items():
        header_items.append((key.lower().encode("latin-1"), str(value).encode("latin-1")))
    if body:
        header_items.append((b"content-length", str(len(body)).encode("latin-1")))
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
            await asyncio.wait_for(web_app.app(scope, receive, send), timeout=15)
        finally:
            response_complete.set()

    asyncio.run(run())
    start = next(m for m in messages if m["type"] == "http.response.start")
    payload = b"".join(
        m.get("body", b"") for m in messages if m["type"] == "http.response.body"
    )
    response_headers = {
        key.decode("latin-1").lower(): value.decode("latin-1")
        for key, value in start.get("headers", [])
    }
    return start["status"], response_headers, payload


def _call(method, path, user=None, payload=None, headers=None,
          origin="http://testserver", raw_body=None):
    """带真实登录 cookie 调接口；POST 默认带同源 Origin 和 X-Git-Approval: 1。"""
    request_headers = dict(headers or {})
    if user is not None:
        request_headers["cookie"] = (
            f"{auth.COOKIE_NAME}={auth.issue_token(user['id'])}")
    body = b""
    if method == "POST":
        request_headers.setdefault("content-type", "application/json")
        request_headers.setdefault("x-git-approval", "1")
        if origin is not None:
            request_headers.setdefault("origin", origin)
        if raw_body is not None:
            body = raw_body
        else:
            body = json.dumps(
                {"approved": True} if payload is None else payload,
                ensure_ascii=False).encode("utf-8")
    status, response_headers, raw = _asgi_call(method, path, request_headers, body)
    try:
        data = json.loads(raw) if raw else None
    except ValueError:
        data = None
    return status, response_headers, data


# ---------------- fixtures / 真实账号与会话 ----------------


@pytest.fixture(autouse=True)
def fresh_db(tmp_path, monkeypatch):
    """每个用例一个真实临时库 + 空的内存审批状态（reload 模拟单进程重启）。"""
    # 公网 Origin 是发布配置：默认用例必须按「未配置」跑，需要时用例自己 setenv
    monkeypatch.delenv("TAFFY_PUBLIC_ORIGIN", raising=False)
    monkeypatch.setattr(db, "DB_PATH", str(tmp_path / "git-approval-web.db"))
    monkeypatch.setattr(db, "_ready", False)
    monkeypatch.setattr(auth, "hash_password", lambda password: "test$" + password)
    importlib.reload(git_approval)
    db.init()
    yield
    importlib.reload(git_approval)
    monkeypatch.setattr(db, "_ready", False)


def make_user(name, is_admin=False):
    user, err = auth.create_user(name, "password123", is_admin=is_admin)
    assert not err, err
    return user


def make_session(user):
    return store.create(user["id"])["id"]


def admin_with_session(name="boss"):
    user = make_user(name, is_admin=True)
    return user, make_session(user)


def push_operation(**overrides):
    fields = {
        "action": "push",
        "path": "demo/demo-project",
        "remote": REMOTE,
        "branch": "main",
        "head": HEAD,
        "target": TARGET,
        "worktree_digest": WORKTREE,
        "files": ("README.md", "src/app.py"),
    }
    fields.update(overrides)
    return git_approval.Operation(**fields)


def pull_operation(**overrides):
    return push_operation(action="pull", **overrides)


def approve_url(session_id, approval_id):
    return f"/api/sessions/{session_id}/git-approvals/{approval_id}"


def list_url(session_id):
    return f"/api/sessions/{session_id}/git-approvals"


# ---------------- REST：登录归属 / 会话归属 / 跨用户跨会话 ----------------


def test_未登录访问审批接口一律401():
    admin, session = admin_with_session()
    summary = git_approval.request_approval(admin["id"], session, push_operation())

    assert _call("GET", list_url(session))[0] == 401
    status, _headers, data = _call("POST", approve_url(session, summary["approval_id"]))
    assert status == 401
    assert data and "detail" in data

    assert _call("GET", list_url(session),
                 headers={"cookie": f"{auth.COOKIE_NAME}=forged"})[0] == 401
    assert _call("POST", approve_url(session, summary["approval_id"]),
                 headers={"cookie": f"{auth.COOKIE_NAME}=forged"})[0] == 401


def test_跨账号和跨会话都当不存在():
    admin, admin_session = admin_with_session()
    bob = make_user("bob")
    bob_session = make_session(bob)
    summary = git_approval.request_approval(
        admin["id"], admin_session, push_operation())

    # 别人的会话：GET / POST 都不认（404，不泄露存在性）
    assert _call("GET", list_url(admin_session), user=bob)[0] == 404
    assert _call("POST", approve_url(admin_session, summary["approval_id"]),
                 user=bob)[0] == 404
    # 自己的会话 + 别人的审批编号：同样 404，且审批仍待确认
    status, _headers, _data = _call(
        "POST", approve_url(bob_session, summary["approval_id"]), user=bob)
    assert status == 404
    pending = git_approval.pending_approvals(admin["id"], admin_session)
    assert [item["approval_id"] for item in pending] == [summary["approval_id"]]
    # 反过来 admin 也拿不到 bob 的会话
    assert _call("GET", list_url(bob_session), user=admin)[0] == 404


def test_只列出本人当前会话的待确认审批且不含凭据():
    admin, session = admin_with_session()
    bob = make_user("bob")
    bob_session = make_session(bob)
    operation = push_operation()
    summary = git_approval.request_approval(admin["id"], session, operation)
    # 同账号另一个会话里的审批，不能出现在当前会话
    other_session = make_session(admin)
    git_approval.request_approval(
        admin["id"], other_session, push_operation(branch="dev"))

    status, headers, data = _call("GET", list_url(session), user=admin)
    assert status == 200
    assert "no-store" in headers.get("cache-control", "").lower()
    assert data["session_id"] == session
    assert len(data["approvals"]) == 1
    item = data["approvals"][0]
    assert set(item) == SUMMARY_KEYS
    assert item["approval_id"] == summary["approval_id"]
    assert item["status"] == "pending"
    assert item["action"] == "push"
    assert item["path"] == "demo/demo-project"
    assert item["remote"] == REMOTE
    assert item["branch"] == "main"
    assert item["head"] == HEAD
    assert item["target"] == TARGET
    assert item["files"] == ["README.md", "src/app.py"]
    assert 0 < item["expires_in"] <= git_approval.APPROVAL_TTL_SECONDS

    dumped = json.dumps(data, ensure_ascii=False).lower()
    for token in ("password", "credential", "secret", "@"):
        assert token not in dumped

    # 别的账号自己的会话是空的，且互相看不到
    status, _headers, other = _call("GET", list_url(bob_session), user=bob)
    assert status == 200 and other["approvals"] == []


# ---------------- POST：严格 JSON 布尔 / 同源自定义头 ----------------


@pytest.mark.parametrize(
    "raw_body",
    [
        b'{"approved": 1}',
        b'{"approved": 0}',
        b'{"approved": "true"}',
        b'{"approved": null}',
        b'{"approved": true, "owner": 2}',
        b'{"approved": true, "session_id": "other"}',
        b'{"approved": tru',
        b"null",
        b"[]",
        b"",
    ],
)
def test_非严格布尔请求体一律400且不改变状态(raw_body):
    admin, session = admin_with_session()
    summary = git_approval.request_approval(
        admin["id"], session, push_operation())

    status, _headers, data = _call(
        "POST", approve_url(session, summary["approval_id"]),
        user=admin, raw_body=raw_body)
    assert status == 400, (raw_body, status, data)
    # 非法请求不能顺手把审批批了
    pending = git_approval.pending_approvals(admin["id"], session)
    assert [item["approval_id"] for item in pending] == [summary["approval_id"]]


def test_缺自定义头或跨站来源一律拒绝():
    admin, session = admin_with_session()
    summary = git_approval.request_approval(
        admin["id"], session, push_operation())
    url = approve_url(session, summary["approval_id"])

    status, _headers, _data = _call(
        "POST", url, user=admin, headers={"x-git-approval": ""})
    assert status == 400
    status, _headers, _data = _call(
        "POST", url, user=admin, origin="https://evil.example")
    assert status == 403
    status, _headers, _data = _call(
        "POST", url, user=admin, origin="http://testserver.evil.example")
    assert status == 403
    status, _headers, _data = _call("POST", url, user=admin, origin=None)
    assert status == 403

    # 被拒绝的跨站请求没有产生任何副作用
    assert len(git_approval.pending_approvals(admin["id"], session)) == 1
    assert git_approval.consume_approval(
        admin["id"], session,
        git_approval.operation_digest(push_operation())) is False


def test_未配置公网Origin时用请求自身scheme和Host且不采信转发头():
    """没配置 TAFFY_PUBLIC_ORIGIN：只认 request.url.scheme + Host，转发头一律忽略。"""
    admin, session = admin_with_session()
    operation = push_operation()
    summary = git_approval.request_approval(admin["id"], session, operation)
    url = approve_url(session, summary["approval_id"])

    # 攻击者常见手法：伪造 X-Forwarded-Host / X-Forwarded-Proto 想冒充本站
    status, _headers, data = _call(
        "POST", url, user=admin, origin="http://testserver",
        headers={"x-forwarded-host": "evil.example",
                 "x-forwarded-proto": "https"})
    assert status == 200, data          # 转发头被忽略，真实 Host 仍然匹配
    _status, _headers, listing = _call("GET", list_url(session), user=admin)
    assert listing["approvals"] == []

    # 反向伪造：Origin 是外站，但转发头声称来自 testserver，也不能放行
    other = git_approval.request_approval(
        admin["id"], session, push_operation(branch="dev"))
    status, _headers, _data = _call(
        "POST", approve_url(session, other["approval_id"]), user=admin,
        origin="https://evil.example",
        headers={"x-forwarded-host": "testserver",
                 "x-forwarded-proto": "http"})
    assert status == 403
    assert len(git_approval.pending_approvals(admin["id"], session)) == 1


def test_配置公网Origin后只认完全相同来源(monkeypatch):
    monkeypatch.setenv("TAFFY_PUBLIC_ORIGIN", "https://www.taffy.icu")
    admin, session = admin_with_session()
    operation = push_operation()
    summary = git_approval.request_approval(admin["id"], session, operation)
    url = approve_url(session, summary["approval_id"])

    # 非公网来源，即使伪造转发头也不行
    for origin in (
        "http://testserver",
        "http://www.taffy.icu",
        "https://www.taffy.icu/",
        "https://www.taffy.icu.evil.example",
        "https://taffy.icu",
    ):
        status, _headers, _data = _call(
            "POST", url, user=admin, origin=origin,
            headers={"x-forwarded-host": "www.taffy.icu",
                     "x-forwarded-proto": "https"})
        assert status == 403, origin
    assert len(git_approval.pending_approvals(admin["id"], session)) == 1

    # 完全相同的公网 Origin 才放行（转发头不影响）
    status, _headers, data = _call(
        "POST", url, user=admin, origin="https://www.taffy.icu",
        headers={"x-forwarded-host": "evil.example",
                 "x-forwarded-proto": "http"})
    assert status == 200, data


@pytest.mark.parametrize(
    "bad_origin",
    [
        "",
        "www.taffy.icu",
        "ftp://www.taffy.icu",
        "https://",
        "https:///approve",
        "https://www.taffy.icu/",
        "https://www.taffy.icu/approve",
        "https://user:pass@www.taffy.icu",
        "https://www.taffy.icu?x=1",
        "https://www.taffy.icu#frag",
        " https://www.taffy.icu",
        "https://www.taffy.icu:99999",
    ],
)
def test_非法公网Origin配置拒绝审批(monkeypatch, bad_origin):
    monkeypatch.setenv("TAFFY_PUBLIC_ORIGIN", bad_origin)
    admin, session = admin_with_session()
    summary = git_approval.request_approval(
        admin["id"], session, push_operation())

    # 配置非法时服务端必须拒绝，不能回退到 Host，也不能按坏值放行
    status, _headers, _data = _call(
        "POST", approve_url(session, summary["approval_id"]), user=admin,
        origin="http://testserver")
    assert status == 403, (bad_origin, status)
    assert len(git_approval.pending_approvals(admin["id"], session)) == 1


def test_重复approved键被拒绝():
    admin, session = admin_with_session()
    summary = git_approval.request_approval(
        admin["id"], session, push_operation())
    url = approve_url(session, summary["approval_id"])

    for raw_body in (
        b'{"approved": true, "approved": false}',
        b'{"approved": false, "approved": true}',
        b'{"approved": true, "x": 1, "approved": true}',
    ):
        status, _headers, _data = _call(
            "POST", url, user=admin, raw_body=raw_body)
        assert status == 400, (raw_body, status)
        pending = git_approval.pending_approvals(admin["id"], session)
        assert [item["approval_id"] for item in pending] == [summary["approval_id"]]


def test_只接受application_json请求体():
    admin, session = admin_with_session()
    summary = git_approval.request_approval(
        admin["id"], session, push_operation())
    url = approve_url(session, summary["approval_id"])

    for content_type in (
        "text/plain",
        "application/x-www-form-urlencoded",
        "application/json-patch+json",
        "",
    ):
        status, _headers, _data = _call(
            "POST", url, user=admin, payload={"approved": True},
            headers={"content-type": content_type})
        assert status == 415, (content_type, status)
    assert len(git_approval.pending_approvals(admin["id"], session)) == 1

    # 连 Content-Type 都没有的请求也不行
    token = auth.issue_token(admin["id"])
    status, _headers, _raw = _asgi_call(
        "POST", url,
        {"cookie": f"{auth.COOKIE_NAME}={token}",
         "x-git-approval": "1", "origin": "http://testserver"},
        b'{"approved": true}')
    assert status == 415
    assert len(git_approval.pending_approvals(admin["id"], session)) == 1

    # 带 charset 参数的 application/json 仍然接受
    status, _headers, data = _call(
        "POST", url, user=admin, payload={"approved": True},
        headers={"content-type": "application/json; charset=utf-8"})
    assert status == 200, data


def test_伪造身份字段和查询参数无效():
    admin, admin_session = admin_with_session()
    bob = make_user("bob")
    bob_session = make_session(bob)
    admin_approval = git_approval.request_approval(
        admin["id"], admin_session, push_operation())
    bob_approval = git_approval.request_approval(
        bob["id"], bob_session, pull_operation())

    # 把 bob 的审批号码塞进自己的会话路径：不认
    status, _headers, _data = _call(
        "POST", approve_url(admin_session, bob_approval["approval_id"]), user=admin)
    assert status == 404
    assert len(git_approval.pending_approvals(bob["id"], bob_session)) == 1

    # 请求体 / 查询串里带 owner、identity 之类的伪造字段：严格拒绝
    for body in (
        b'{"approved": true, "owner": %d}' % bob["id"],
        b'{"approved": true, "user_id": %d}' % bob["id"],
    ):
        status, _headers, _data = _call(
            "POST", approve_url(admin_session, admin_approval["approval_id"])
            + f"?owner={bob['id']}",
            user=admin, raw_body=body)
        assert status == 400
    assert len(git_approval.pending_approvals(admin["id"], admin_session)) == 1


# ---------------- 同意 / 拒绝 / 过期 / 单次消费 ----------------


def test_本人同意后只能被重新执行的操作消费一次():
    admin, session = admin_with_session()
    operation = push_operation()
    summary = git_approval.request_approval(admin["id"], session, operation)
    digest = git_approval.operation_digest(operation)

    status, headers, data = _call(
        "POST", approve_url(session, summary["approval_id"]), user=admin,
        payload={"approved": True})
    assert status == 200, data
    assert "no-store" in headers.get("cache-control", "").lower()
    assert data["ok"] is True
    assert data["approval"]["status"] == "approved"
    assert data["approval"]["approval_id"] == summary["approval_id"]

    # 批准后不再出现在待确认列表里
    _status, _headers, listing = _call("GET", list_url(session), user=admin)
    assert listing["approvals"] == []

    # 重复同意 / 重放：410，不能续命
    status, _headers, _data = _call(
        "POST", approve_url(session, summary["approval_id"]), user=admin,
        payload={"approved": True})
    assert status == 410

    # 同一个操作重新执行时恰好能消费一次
    assert git_approval.consume_approval(admin["id"], session, digest) is True
    assert git_approval.consume_approval(admin["id"], session, digest) is False
    # 已经消费掉的审批不能再被同意
    status, _headers, _data = _call(
        "POST", approve_url(session, summary["approval_id"]), user=admin,
        payload={"approved": True})
    assert status in (404, 410)


def test_拒绝后审批立即作废():
    admin, session = admin_with_session()
    operation = push_operation()
    summary = git_approval.request_approval(admin["id"], session, operation)

    status, _headers, data = _call(
        "POST", approve_url(session, summary["approval_id"]), user=admin,
        payload={"approved": False})
    assert status == 200, data
    assert data["approval"]["status"] == "rejected"

    _status, _headers, listing = _call("GET", list_url(session), user=admin)
    assert listing["approvals"] == []
    assert git_approval.consume_approval(
        admin["id"], session,
        git_approval.operation_digest(operation)) is False
    # 拒绝记录已删除，再来一次也是失败
    status, _headers, _data = _call(
        "POST", approve_url(session, summary["approval_id"]), user=admin,
        payload={"approved": False})
    assert status in (404, 410)


def test_过期审批不显示也不能批准(monkeypatch):
    clock = {"now": 1000.0}
    monkeypatch.setattr(git_approval, "_monotonic", lambda: clock["now"])
    admin, session = admin_with_session()
    operation = push_operation()
    summary = git_approval.request_approval(admin["id"], session, operation)

    clock["now"] = 1000.0 + git_approval.APPROVAL_TTL_SECONDS
    _status, _headers, listing = _call("GET", list_url(session), user=admin)
    assert listing["approvals"] == []

    status, _headers, _data = _call(
        "POST", approve_url(session, summary["approval_id"]), user=admin,
        payload={"approved": True})
    assert status in (404, 410)
    assert git_approval.consume_approval(
        admin["id"], session,
        git_approval.operation_digest(operation)) is False


def test_登录会话失效后审批失败(monkeypatch):
    admin, session = admin_with_session()
    summary = git_approval.request_approval(
        admin["id"], session, push_operation())
    token = auth.issue_token(admin["id"])
    auth.revoke_token(token)

    status, _headers, _data = _call(
        "POST", approve_url(session, summary["approval_id"]),
        headers={"cookie": f"{auth.COOKIE_NAME}={token}"})
    assert status == 401
    assert len(git_approval.pending_approvals(admin["id"], session)) == 1


# ---------------- 模型侧边界 ----------------


def test_审批决定不是模型工具且必须过登录中间件():
    from deck import tools

    names = {spec["function"]["name"] for spec in tools.TOOLS}
    assert "git_approval" not in names
    assert not any("approval" in name for name in names)
    assert not hasattr(tools, "decide_approval")

    paths = {getattr(route, "path", "") for route in web_app.app.routes}
    assert "/api/sessions/{session_id}/git-approvals" in paths
    assert (
        "/api/sessions/{session_id}/git-approvals/{approval_id}" in paths
    )
    # 审批接口不在任何公开白名单里，只能由 require_login 之后调用
    assert not any(
        "/git-approvals".startswith(prefix)
        for prefix in web_app.PUBLIC_PREFIXES
    )
    assert "/git-approvals" not in web_app.PUBLIC_EXACT


# ---------------- 浏览器端：紧凑卡片 + 本人点击 + 防串号 ----------------


APPROVAL_SUMMARY = {
    "approval_id": "a" * 32,
    "operation_digest": "d" * 64,
    "status": "pending",
    "action": "push",
    "path": "demo/demo-project",
    "remote": REMOTE,
    "branch": "main",
    "head": HEAD,
    "target": TARGET,
    "worktree_digest": WORKTREE,
    "files": ["README.md", "src/app.py"],
    "expires_in": 240,
}


class FakeDeck:
    """真实的 index.html / app.js，假 /api：只记录审批接口与聊天调用，不联网。"""

    def __init__(self):
        self.calls = []                    # [(method, path, headers, body)]
        self.sessions = [
            {"id": "s1", "title": "会话一"},
            {"id": "s2", "title": "会话二"},
        ]
        self.approvals = {"s1": [dict(APPROVAL_SUMMARY)], "s2": []}
        self.hold_git = False
        self.held = []

    # ---------- 静态资源 ----------

    def handle(self, route):
        parsed = urlsplit(route.request.url)
        path = parsed.path
        if path.startswith("/api/"):
            self._api(route, path)
        else:
            self._asset(route, path)

    def _asset(self, route, path):
        if path in ("", "/", "/index.html"):
            target = INDEX_HTML
        elif path.startswith("/static/"):
            target = (STATIC_DIR / path[len("/static/"):]).resolve()
            if not target.is_relative_to(STATIC_DIR):
                route.fulfill(status=404, body="not found")
                return
        else:
            route.fulfill(status=404, body="not found")
            return
        try:
            body = target.read_bytes()
        except OSError:
            route.fulfill(status=404, body="not found")
            return
        content_type = mimetypes.guess_type(target.name)[0] or "application/octet-stream"
        if content_type.startswith("text/") or content_type.endswith("javascript"):
            content_type += "; charset=utf-8"
        route.fulfill(status=200, headers={"Content-Type": content_type}, body=body)

    # ---------- 假接口 ----------

    def _api(self, route, path):
        request = route.request
        method = request.method
        try:
            body = json.loads(request.post_data) if request.post_data else None
        except ValueError:
            body = None
        self.calls.append((method, path, dict(request.headers), body))

        if method == "GET" and re.fullmatch(
                r"/api/sessions/([^/]+)/git-approvals", path):
            session_id = path.split("/")[3]
            if self.hold_git:
                self.held.append((route, session_id))
                return
            self._json(route, {
                "session_id": session_id,
                "approvals": self.approvals.get(session_id, []),
            })
            return
        if method == "POST" and re.fullmatch(
                r"/api/sessions/([^/]+)/git-approvals/([^/]+)", path):
            approval_id = path.rsplit("/", 1)[1]
            self._json(route, {
                "ok": True,
                "approval": {**APPROVAL_SUMMARY, "approval_id": approval_id,
                             "status": "approved"},
            })
            return

        if path == "/api/auth/me":
            payload = {
                "user": {"id": 1, "name": "大肥鱼", "invite_code": "FISH-2026",
                         "is_admin": False, "created_at": 1700000000},
                "sessions": len(self.sessions),
            }
        elif path == "/api/sessions" and method == "GET":
            payload = {"sessions": self.sessions}
        elif path == "/api/sessions" and method == "POST":
            payload = {"session": {"id": "s-new"}}
        elif re.fullmatch(r"/api/sessions/[^/]+/messages", path):
            payload = {"history": [], "oldest_id": 0, "has_more": False}
        elif re.fullmatch(r"/api/sessions/[^/]+/todo", path):
            payload = {"todos": [], "counts": {}}
        elif path == "/api/persona":
            payload = {"name": "大肥鱼", "theme": "#5b6b8c",
                       "status_online": "在线", "status_thinking": "正在思考…",
                       "welcome": "你好呀，我是大肥鱼。"}
        elif path == "/api/skills":
            payload = {"skills": []}
        elif path.startswith("/api/memory"):
            payload = {"enabled": False, "revision": 0, "items": []}
        else:
            payload = {}
        self._json(route, payload)

    @staticmethod
    def _json(route, payload):
        route.fulfill(
            status=200,
            content_type="application/json",
            body=json.dumps(payload, ensure_ascii=False),
        )

    def git_gets(self):
        return [call for call in self.calls
                if call[0] == "GET" and "/git-approvals" in call[1]]

    def git_posts(self):
        return [call for call in self.calls
                if call[0] == "POST" and "/git-approvals" in call[1]]


@pytest.fixture()
def browser_page():
    playwright = pytest.importorskip(
        "playwright.sync_api", reason="浏览器回归需要已安装 playwright 和 Chromium")
    with playwright.sync_playwright() as pw:
        browser = pw.chromium.launch(
            headless=True, args=["--no-sandbox", "--disable-dev-shm-usage"])
        context = browser.new_context(
            viewport={"width": 360, "height": 740}, locale="zh-CN")
        page = context.new_page()
        fake = FakeDeck()
        page.route(re.compile(r".*"), fake.handle)
        page.goto(FAKE_ORIGIN + "/", wait_until="domcontentloaded")
        try:
            page.wait_for_function(
                "() => document.getElementById('side-name').textContent === '大肥鱼'",
                timeout=5000)
            page.wait_for_selector(
                "#git-approvals .git-approval-card", timeout=5000)
            yield page, fake
        finally:
            context.close()
            browser.close()


def test_浏览器_有待办才在输入区上方显示且本人点击才提交(browser_page):
    page, fake = browser_page
    expect = pytest.importorskip("playwright.sync_api").expect

    container = page.locator("#git-approvals")
    expect(container).to_be_visible()
    expect(page.locator(".git-approval-card")).to_have_count(1)

    # 卡片紧贴在输入区上方（DOM 顺序 + 实际位置都不越过输入框）
    layout = page.evaluate(
        """() => {
          const box = document.getElementById('git-approvals');
          const form = document.getElementById('composer');
          const r = box.getBoundingClientRect();
          const f = form.getBoundingClientRect();
          return {
            next: box.nextElementSibling && box.nextElementSibling.id,
            bottom: r.bottom, formTop: f.top,
            width: r.width, innerWidth: window.innerWidth,
            scrollWidth: document.documentElement.scrollWidth,
          };
        }"""
    )
    assert layout["next"] == "composer"
    assert layout["bottom"] <= layout["formTop"] + 1
    assert layout["width"] <= layout["innerWidth"] + 1
    assert layout["scrollWidth"] <= layout["innerWidth"] + 1

    card = page.locator(".git-approval-card").first
    text = card.inner_text()
    for needle in ("推送", "demo/demo-project", REMOTE, "main",
                   TARGET[:12], "README.md", "src/app.py", "剩"):
        assert needle in text, (needle, text)

    # 远端单独一行、比正文更醒目
    remote_style = page.evaluate(
        """() => {
          const node = document.querySelector('.git-approval-card .ga-remote');
          if (!node) return null;
          const cs = getComputedStyle(node);
          return {weight: Number(cs.fontWeight), size: parseFloat(cs.fontSize),
                  text: node.textContent};
        }"""
    )
    assert remote_style and remote_style["text"] == REMOTE
    assert remote_style["weight"] >= 600 and remote_style["size"] >= 14

    # 没点按钮之前绝不提交
    assert fake.git_posts() == []

    page.get_by_role("button", name="同意一次").click()
    expect(container).to_be_hidden()
    assert "再次执行" in page.inner_text("#status")

    posts = fake.git_posts()
    assert len(posts) == 1
    _method, path, headers, body = posts[0]
    assert path == "/api/sessions/s1/git-approvals/" + APPROVAL_SUMMARY["approval_id"]
    assert body == {"approved": True}
    assert headers.get("x-git-approval") == "1"
    assert headers.get("origin") == FAKE_ORIGIN

    # 审批不替用户发任何模型消息
    assert not [call for call in fake.calls if call[0] == "POST" and call[1] == "/api/chat"]
    assert page.evaluate("() => document.getElementById('input').value") == ""


def test_浏览器_摘要按纯文本渲染且离线即清(browser_page):
    page, fake = browser_page
    expect = pytest.importorskip("playwright.sync_api").expect

    # 服务端摘要里的字段按纯文本渲染：不执行任何注入的 HTML
    fake.approvals["s1"] = [{
        **APPROVAL_SUMMARY,
        "branch": '<img src=x onerror="window.__gitPwned=1">main',
    }]
    page.evaluate("() => { refreshGitApprovals(); }")
    expect(page.locator(".git-approval-card")).to_have_count(1)
    expect(page.locator(".git-approval-card img")).to_have_count(0)
    assert page.evaluate("() => window.__gitPwned") is None
    assert "<img" in page.inner_text(".git-approval-card")

    # 网络断开：输入区上方立即清空，不把旧待办留在屏幕上
    page.evaluate("() => window.dispatchEvent(new Event('offline'))")
    expect(page.locator("#git-approvals")).to_be_hidden()
    assert page.locator(".git-approval-card").count() == 0

    # 过期同理：前端倒计时到 0 就撤掉（服务端也已作废）
    fake.approvals["s1"] = [{**APPROVAL_SUMMARY, "expires_in": 1}]
    page.evaluate("() => { refreshGitApprovals(); }")
    expect(page.locator(".git-approval-card")).to_have_count(1)
    expect(page.locator("#git-approvals")).to_be_hidden(timeout=4000)


def test_浏览器_旧会话迟到的回包不会串到新会话(browser_page):
    page, fake = browser_page
    expect = pytest.importorskip("playwright.sync_api").expect

    # 先扣住 s1 的一次刷新，再切到 s2
    fake.hold_git = True
    page.evaluate("() => { refreshGitApprovals(); }")
    for _ in range(100):                 # 等路由回调真正扣住这次请求
        if fake.held:
            break
        page.wait_for_timeout(50)
    assert fake.held, "旧会话的审批刷新没有被扣住"
    page.evaluate("() => switchSession('s2')")
    page.wait_for_function(
        "() => sessionStorage.getItem('taffy_session_id') === 's2'",
        timeout=3000)
    expect(page.locator("#git-approvals")).to_be_hidden()

    # 旧会话（s1）的响应现在才回来：必须被丢弃，不能画在 s2 上
    held_route, session_id = fake.held.pop(0)
    assert session_id == "s1"
    fake.hold_git = False
    held_route.fulfill(
        status=200,
        content_type="application/json",
        body=json.dumps({"session_id": "s1",
                         "approvals": [dict(APPROVAL_SUMMARY)]}),
    )
    page.wait_for_timeout(400)
    expect(page.locator("#git-approvals")).to_be_hidden()
    assert page.locator(".git-approval-card").count() == 0
