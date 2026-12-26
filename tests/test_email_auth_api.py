"""真实 ASGI 请求：新邮箱接口 + 老登录/注册/改密码兼容。"""
import asyncio
import json
import re
from pathlib import Path

import pytest

from deck import auth, db, email_auth, mailer
from deck.web import app as web_app


def _asgi_call(method, path, headers=None, body=b"", client=("127.0.0.1", 51234)):
    raw_path, _, query = path.partition("?")
    header_items = [(b"host", b"testserver")]
    for key, value in (headers or {}).items():
        header_items.append((key.lower().encode("latin-1"), value.encode("latin-1")))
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
        "client": client,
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


def post_json(path, payload, cookie="", ip="1.1.1.1", ua="UA-test", extra=None):
    headers = {
        "content-type": "application/json",
        "user-agent": ua,
        "x-real-ip": ip,
    }
    if cookie:
        headers["cookie"] = cookie
    if extra:
        headers.update(extra)
    return _asgi_call("POST", path, headers=headers,
                      body=json.dumps(payload, ensure_ascii=False).encode("utf-8"))


def get_json(path, cookie=""):
    headers = {"user-agent": "UA-test"}
    if cookie:
        headers["cookie"] = cookie
    return _asgi_call("GET", path, headers=headers)


def json_body(payload):
    return json.loads(payload.decode("utf-8")) if payload else None


def cookie_of(headers):
    raw = headers.get("set-cookie") or ""
    return raw.split(";", 1)[0] if raw else ""


@pytest.fixture(autouse=True)
def env(tmp_path, monkeypatch):
    monkeypatch.setattr(db, "DB_PATH", str(tmp_path / "test.db"))
    monkeypatch.setattr(db, "_ready", False)
    db.init()
    sink = tmp_path / "sink"
    monkeypatch.setenv("TAFFY_EMAIL_SINK_DIR", str(sink))
    monkeypatch.setenv("TAFFY_PUBLIC_ORIGIN", "https://www.taffy.icu")
    monkeypatch.setenv("TAFFY_EMAIL_RATE_SECRET", "api-test-email-secret")
    monkeypatch.delenv("RESEND_API_KEY", raising=False)
    monkeypatch.setattr(
        mailer.persona,
        "public",
        lambda: {"name": "大肥鱼", "theme": "#5b6b8c",
                 "avatar": "/api/persona/avatar?pid=taffy"},
    )
    # 各用例共用模块级限频器；每个用例从干净状态开始
    for limiter in (web_app._login_limiter, web_app._register_limiter,
                    web_app._captcha_limiter, web_app._forgot_limiter):
        limiter._hits.clear()
    monkeypatch.setattr(web_app.captcha, "verify", lambda ident, answer: (True, ""))
    yield sink
    monkeypatch.setattr(db, "_ready", False)


def last_mail(sink):
    files = sorted(Path(sink).glob("*.json"))
    assert files, "没有发出邮件"
    return json.loads(files[-1].read_text(encoding="utf-8"))


def last_code(sink):
    match = re.search(r"验证码：(\d{6})", last_mail(sink)["text"])
    assert match
    return match.group(1)


def last_reset_token(sink):
    match = re.search(r"reset-password#token=([A-Za-z0-9_-]+)", last_mail(sink)["text"])
    assert match
    return match.group(1)


def test_旧邀请码注册_旧登录_旧改密码_me兼容(env):
    inviter, _ = auth.create_user("inviter", "password123")
    status, headers, body = post_json("/api/auth/register", {
        "name": "老用户", "password": "oldpass123",
        "invite": inviter["invite_code"], "captcha_id": "x", "captcha": "y",
    }, ip="2.2.2.1")
    assert status == 200, body
    user = json_body(body)["user"]
    assert user["emails"] == [] and user["email"] == "" and user["has_email"] is False
    cookie = cookie_of(headers)
    assert cookie

    status, headers, body = post_json("/api/auth/login", {
        "name": "老用户", "password": "oldpass123",
    }, ip="2.2.2.2", ua="old-app")
    assert status == 200, body
    cookie = cookie_of(headers)
    assert json_body(body)["user"]["emails"] == []

    status, _, body = get_json("/api/auth/me", cookie=cookie)
    assert status == 200
    assert json_body(body)["user"]["has_email"] is False

    status, _, body = post_json("/api/auth/password", {
        "old_password": "oldpass123", "new_password": "newpass456",
    }, cookie=cookie, ip="2.2.2.3")
    assert status == 200, body
    assert auth.lookup("老用户", "newpass456")[0]["id"] == user["id"]


def test_邮箱注册_自动登录_用户名或邮箱密码登录_旧name字段也可传邮箱(env):
    status, _, body = post_json("/api/auth/email/send-code", {
        "email": "new@example.com", "purpose": "register",
    }, ip="3.3.3.1", ua="UA-1")
    assert status == 200, body
    code = last_code(env)

    status, headers, body = post_json("/api/auth/email/register", {
        "name": "邮箱用户", "password": "password123",
        "email": "NEW@example.com", "code": code,
    }, ip="3.3.3.1", ua="UA-1")
    assert status == 200, body
    user = json_body(body)["user"]
    assert user["email"] == "new@example.com"
    assert user["emails"][0]["source"] == "register"
    assert cookie_of(headers)

    # 老字段 name 传邮箱也能登录
    status, headers, body = post_json("/api/auth/login", {
        "name": "new@example.com", "password": "password123",
    }, ip="3.3.3.2", ua="old-app")
    assert status == 200, body
    assert json_body(body)["user"]["id"] == user["id"]
    # 新字段 identifier 传用户名也能登录
    status, headers, body = post_json("/api/auth/login", {
        "identifier": "邮箱用户", "password": "password123",
    }, ip="3.3.3.3", ua="new-app")
    assert status == 200, body
    # 密码错仍然 401
    status, _, body = post_json("/api/auth/login", {
        "identifier": "new@example.com", "password": "wrong-password",
    }, ip="3.3.3.4", ua="new-app")
    assert status == 401


def test_验证码限频返回429和retry_after_且不能被XFF绕过(env):
    status, _, body = post_json("/api/auth/email/send-code", {
        "email": "a@example.com", "purpose": "register",
    }, ip="4.4.4.1", ua="UA-rate")
    assert status == 200, body
    status, headers, body = post_json("/api/auth/email/send-code", {
        "email": "b@example.com", "purpose": "register",
    }, ip="4.4.4.1", ua="UA-rate")
    assert status == 429
    data = json_body(body)
    assert data["retry_after"] >= 1
    assert headers.get("retry-after") == str(data["retry_after"])

    # 直连公网 IP 伪造 X-Forwarded-For 时，只认连接来源 IP
    status, _, _ = _asgi_call(
        "POST", "/api/auth/email/send-code",
        headers={"content-type": "application/json", "user-agent": "UA-spoof",
                 "x-forwarded-for": "1.2.3.4", "x-real-ip": "1.2.3.4"},
        body=json.dumps({"email": "spoof@example.com", "purpose": "register"}).encode(),
        client=("203.0.113.9", 55555),
    )
    assert status == 200
    with db.cursor() as conn:
        rows = conn.execute(
            "SELECT token_hash FROM email_sends WHERE email = ?", ("spoof@example.com",)
        ).fetchall()
    assert len(rows) == 1
    assert rows[0]["token_hash"] == email_auth.rate_token("203.0.113.9", "UA-spoof")
    assert rows[0]["token_hash"] != email_auth.rate_token("1.2.3.4", "UA-spoof")


def test_绑定邮箱需要登录_多邮箱_其他用户不能绑同一邮箱(env):
    a, _ = auth.create_user("alice", "password123")
    b, _ = auth.create_user("bob", "password123")
    cookie_a = cookie_of(post_json("/api/auth/login", {
        "name": "alice", "password": "password123",
    }, ip="5.5.5.1")[1])
    cookie_b = cookie_of(post_json("/api/auth/login", {
        "name": "bob", "password": "password123",
    }, ip="5.5.5.2")[1])

    # 未登录不能绑定
    status, _, _ = post_json("/api/auth/email/bind/send-code",
                             {"email": "a1@example.com"}, ip="5.5.5.3")
    assert status == 401

    status, _, body = post_json("/api/auth/email/bind/send-code",
                                {"email": "a1@example.com"}, cookie=cookie_a, ip="5.5.5.4")
    assert status == 200, body
    code1 = last_code(env)
    status, _, body = post_json("/api/auth/email/bind",
                                {"email": "a1@example.com", "code": code1},
                                cookie=cookie_a, ip="5.5.5.4")
    assert status == 200, body
    assert [e["email"] for e in json_body(body)["user"]["emails"]] == ["a1@example.com"]

    # 同一用户再绑第二个邮箱
    status, _, body = post_json("/api/auth/email/bind/send-code",
                                {"email": "a2@example.com"}, cookie=cookie_a, ip="5.5.5.5")
    assert status == 200, body
    code2 = last_code(env)
    status, _, body = post_json("/api/auth/email/bind",
                                {"email": "a2@example.com", "code": code2},
                                cookie=cookie_a, ip="5.5.5.5")
    assert status == 200
    assert [e["email"] for e in json_body(body)["user"]["emails"]] == [
        "a1@example.com", "a2@example.com"]
    status, _, body = get_json("/api/auth/me", cookie=cookie_a)
    assert [e["email"] for e in json_body(body)["user"]["emails"]] == [
        "a1@example.com", "a2@example.com"]

    # B 不能绑定 A 的邮箱，也不能注册
    status, _, body = post_json("/api/auth/email/bind/send-code",
                                {"email": "a1@example.com"}, cookie=cookie_b, ip="5.5.5.6")
    assert status == 409
    assert "其他账号" in json_body(body)["detail"]
    status, _, body = post_json("/api/auth/email/send-code", {
        "email": "a1@example.com", "purpose": "register",
    }, ip="5.5.5.7")
    assert status == 409


def test_改密码链接接口_统一响应_真实改密_一次性(env):
    user, _ = auth.create_user("alice", "password123", email="alice@example.com")
    status, _, body = post_json("/api/auth/password/reset/request",
                                {"email": "alice@example.com"}, ip="6.6.6.1")
    assert status == 200, body
    token = last_reset_token(env)

    status, _, body = post_json("/api/auth/password/reset", {
        "token": token, "new_password": "newpass456",
    }, ip="6.6.6.2")
    assert status == 200, body
    assert auth.lookup("alice@example.com", "password123") == (None, "bad")
    assert auth.lookup("alice@example.com", "newpass456")[0]["id"] == user["id"]

    status, _, body = post_json("/api/auth/password/reset", {
        "token": token, "new_password": "anotherpass789",
    }, ip="6.6.6.3")
    assert status == 400
    assert "无效" in json_body(body)["detail"] or "过期" in json_body(body)["detail"]

    # 不存在的邮箱也返回成功文案，但不发信
    before = set(Path(env).glob("*.json"))
    status, _, body = post_json("/api/auth/password/reset/request",
                                {"email": "nobody@example.com"}, ip="6.6.6.4")
    assert status == 200 and json_body(body)["ok"] is True
    assert set(Path(env).glob("*.json")) == before


def test_忘记密码两步_用户名先打码再补全_必须匹配账号才发送(env):
    alice, _ = auth.create_user("alice", "password123", email="alice@example.com")
    auth.create_user("bob", "password123", email="bob@example.com")
    auth.create_user("nomail", "password123")

    # 第一步输入用户名：返回打码邮箱，不返回完整地址
    status, _, body = post_json("/api/auth/password/reset/hint",
                                {"identifier": "alice"}, ip="7.7.7.1", ua="UA")
    assert status == 200, body
    hint = json_body(body)
    assert hint["kind"] == "account"
    assert hint["has_account"] is True
    assert hint["masked"] == ["a***e@example.com"]
    assert "alice@example.com" not in json.dumps(hint)

    # 账号存在但没绑邮箱：明确告诉前端 has_account=True 且没有打码邮箱
    status, _, body = post_json("/api/auth/password/reset/hint",
                                {"identifier": "nomail"}, ip="7.7.7.1", ua="UA")
    assert status == 200
    no_mail = json_body(body)
    assert no_mail["has_account"] is True and no_mail["masked"] == []
    status, _, body = post_json("/api/auth/password/reset/hint",
                                {"identifier": "ghost"}, ip="7.7.7.1", ua="UA")
    assert status == 200
    assert json_body(body)["has_account"] is False

    # 没补全/填成别人的邮箱：拒绝且不发信
    before = set(Path(env).glob("*.json"))
    status, _, body = post_json("/api/auth/password/reset/request", {
        "email": "bob@example.com", "identifier": "alice",
    }, ip="7.7.7.2", ua="UA")
    assert status == 400
    assert "不匹配" in json_body(body)["detail"]
    assert set(Path(env).glob("*.json")) == before

    # 补全正确：发链接，且改的是 alice
    status, _, body = post_json("/api/auth/password/reset/request", {
        "email": "alice@example.com", "identifier": "alice",
    }, ip="7.7.7.2", ua="UA")
    assert status == 200, body
    token = last_reset_token(env)
    status, _, body = post_json("/api/auth/password/reset", {
        "token": token, "new_password": "newpass456",
    }, ip="7.7.7.3")
    assert status == 200, body
    assert auth.lookup("alice@example.com", "newpass456")[0]["id"] == alice["id"]
    assert auth.lookup("bob@example.com", "password123")[0]["id"] != alice["id"]

    # 输入邮箱时直接发，不需要 hint
    status, _, body = post_json("/api/auth/password/reset/request", {
        "email": "bob@example.com",
    }, ip="7.7.7.4")
    assert status == 200
    assert "bob@example.com" in last_mail(env)["to"]


def test_fragment(env):
    from urllib.parse import urlsplit
    addr = 'url@example.com'
    assert auth.create_user('urltest', 'password123', email=addr)[0]
    email_auth.request_password_reset(addr)
    url = urlsplit(re.search(r'https://[^\s]+/reset-password\S+', last_mail(env)['text'])[0])
    assert not url.query and url.fragment.startswith('token=')


@pytest.mark.parametrize('path,limiter', [
    ('register', 'register'), ('email/register', 'register'), ('captcha', 'captcha'),
    ('password/reset/request', 'forgot'), ('password/reset/hint', 'forgot'), ('login', 'login'),
])
def test_retry_after(monkeypatch, path, limiter):
    monkeypatch.setattr(web_app, f'_{limiter}_limiter', web_app._Limiter(120, 1))
    url = '/api/auth/' + path
    for i in range(2):
        status, headers, body = (get_json(url) if path == 'captcha' else
                                 post_json(url, {'name': 'test', 'password': 'wrong'}))
        if not i:
            assert status != 429
    assert status == 429
    assert int(headers['retry-after']) == json_body(body)['retry_after'] > 0
