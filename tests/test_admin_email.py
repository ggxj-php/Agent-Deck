"""后台：用户详细多邮箱、默认精简列表、群发邮件（全部/指定/失败/权限）。"""
import asyncio
import json
from pathlib import Path

import pytest

from deck import auth, db, mailer
from deck.web import app as web_app


def _asgi_call(method, path, cookie="", payload=None):
    raw_path, _, query = path.partition("?")
    body = json.dumps(payload, ensure_ascii=False).encode("utf-8") if payload is not None else b""
    headers = [(b"host", b"testserver")]
    if cookie:
        headers.append((b"cookie", cookie.encode("latin-1")))
    if body:
        headers.append((b"content-type", b"application/json"))
        headers.append((b"content-length", str(len(body)).encode("latin-1")))
    scope = {
        "type": "http", "asgi": {"version": "3.0", "spec_version": "2.3"},
        "http_version": "1.1", "method": method, "scheme": "http",
        "path": raw_path, "raw_path": raw_path.encode("utf-8"),
        "query_string": query.encode("utf-8"), "root_path": "",
        "headers": headers, "client": ("127.0.0.1", 51234),
        "server": ("testserver", 80),
    }
    messages = []

    async def run():
        done = asyncio.Event()
        delivered = False

        async def receive():
            nonlocal delivered
            if delivered:
                await done.wait()
                return {"type": "http.disconnect"}
            delivered = True
            return {"type": "http.request", "body": body, "more_body": False}

        async def send(message):
            messages.append(message)
            if message["type"] == "http.response.body" and not message.get("more_body", False):
                done.set()

        try:
            await asyncio.wait_for(web_app.app(scope, receive, send), timeout=15)
        finally:
            done.set()

    asyncio.run(run())
    start = next(m for m in messages if m["type"] == "http.response.start")
    payload_bytes = b"".join(
        m.get("body", b"") for m in messages if m["type"] == "http.response.body"
    )
    return start["status"], payload_bytes


def _cookie(user_id, ip="1.1.1.1", ua="admin-UA"):
    token = auth.issue_token(user_id, ip, ua)
    return f"{auth.COOKIE_NAME}={token}"


@pytest.fixture(autouse=True)
def env(tmp_path, monkeypatch):
    monkeypatch.setattr(db, "DB_PATH", str(tmp_path / "test.db"))
    monkeypatch.setattr(db, "_ready", False)
    db.init()
    sink = tmp_path / "sink"
    monkeypatch.setenv("TAFFY_EMAIL_SINK_DIR", str(sink))
    monkeypatch.setenv("TAFFY_PUBLIC_ORIGIN", "https://www.taffy.icu")
    monkeypatch.setenv("TAFFY_EMAIL_RATE_SECRET", "admin-test-secret")
    monkeypatch.delenv("RESEND_API_KEY", raising=False)
    monkeypatch.setattr(
        mailer.persona, "public",
        lambda: {"name": "大肥鱼", "theme": "#5b6b8c",
                 "avatar": "/api/persona/avatar?pid=taffy"},
    )
    yield sink
    monkeypatch.setattr(db, "_ready", False)


def _json(body):
    return json.loads(body.decode("utf-8")) if body else None


def _mails(sink):
    return [json.loads(p.read_text(encoding="utf-8")) for p in sorted(Path(sink).glob("*.json"))]


def _admin_cookie():
    admin, err = auth.create_user("admin", "password123", is_admin=True)
    assert not err, err
    return admin, _cookie(admin["id"])


def test_用户列表带多邮箱和UA_详细字段完整_主表精简(env):
    admin, cookie = _admin_cookie()
    user, err = auth.create_user("alice", "password123", email="a1@example.com")
    assert not err, err
    _, err = auth.add_email(user["id"], "a2@example.com")
    assert not err, err
    auth.issue_token(user["id"], "203.0.113.8", "AlicePhone/1.0")

    status, body = _asgi_call("GET", "/api/admin/users?page=1&size=100", cookie)
    assert status == 200, body
    data = _json(body)
    row = next(item for item in data["users"] if item["id"] == user["id"])
    assert [e["email"] for e in row["emails"]] == ["a1@example.com", "a2@example.com"]
    assert row["email_count"] == 2 and row["email"] == "a1@example.com"
    assert row["last_ua"] == "AlicePhone/1.0"
    assert row["last_ip"] == "203.0.113.8"
    assert "ip_location" in row and "invite_code" in row and "sessions" in row

    # 主表默认不拿 IP 归属地当列；详细弹层必须存在
    root = Path(__file__).resolve().parents[1]
    html = (root / "deck/web/static/admin.html").read_text(encoding="utf-8")
    js = (root / "deck/web/static/admin.js").read_text(encoding="utf-8")
    table_head = html.split("<tbody id=\"user-rows\">", 1)[0].split("<thead>", 1)[-1]
    assert "IP 归属地" not in table_head
    assert "<th>邮箱</th>" in table_head
    assert 'id="user-detail-modal"' in html
    assert "showUserDetail" in js and "last_ua" in js and "user.emails" in js


def drain(cookie, status, body):
    assert status == 202, body
    from deck import mail_queue
    job = _json(body)
    assert job['sent'] == 0 and job['state'] == 'running'
    for _ in range(job['recipients']):
        assert mail_queue.run_once()
    path = '/api/admin/email/jobs/' + job['job_id']
    status, body = _asgi_call('GET', path, cookie)
    assert status == 200 and _json(body)['state'] == 'done'
    normal, _ = auth.create_user('reader', 'password123')
    assert _asgi_call('GET', path, _cookie(normal['id']))[0] == 403
    return _json(body)


def test_群发全部用户_多邮箱都发_无邮箱跳过_HTML转义(env):
    admin, cookie = _admin_cookie()
    a, _ = auth.create_user("alice", "password123", email="a1@example.com")
    auth.add_email(a["id"], "a2@example.com")
    auth.create_user("bob", "password123")       # 无邮箱，应跳过
    auth.create_user("carol", "password123", email="c@example.com")

    status, body = _asgi_call("GET", "/api/admin/email/recipients", cookie)
    assert status == 200, body
    rec = _json(body)
    assert rec["total_users"] == 4 and rec["users_with_email"] == 2
    assert rec["email_count"] == 3

    status, body = _asgi_call("POST", "/api/admin/email/send", cookie, {
        "all": True, "subject": "维护通知",
        "body": "第一段 <script>alert(1)</script>\n\n第二段 & 结束",
    })
    data = drain(cookie, status, body)
    assert data["ok"] is True
    assert data["recipients"] == 3 and data["sent"] == 3 and data["failed"] == 0
    assert data["skipped"] == 2
    assert {u["name"] for u in data["skipped_users"]} == {"admin", "bob"}
    mails = _mails(env)
    assert sorted(m["to"][0] for m in mails) == [
        "a1@example.com", "a2@example.com", "c@example.com"]
    for mail in mails:
        assert "维护通知" in mail["subject"]
        assert "<script>" not in mail["html"] and "&lt;script&gt;" in mail["html"]
        assert "大肥鱼" in mail["from"] or "大肥鱼" in mail["html"]


def test_群发指定用户_失败统计_无邮箱拒绝_非管理员拒绝(env, monkeypatch):
    admin, cookie = _admin_cookie()
    a, _ = auth.create_user("alice", "password123", email="a1@example.com")
    b, _ = auth.create_user("bob", "password123")
    c, _ = auth.create_user("carol", "password123", email="c@example.com")

    real_send = mailer.deliver

    def flaky(payload, **kwargs):
        if payload["to"][0] == "c@example.com":
            raise mailer.MailError("邮件服务返回 400")
        return real_send(payload, **kwargs)

    monkeypatch.setattr(mailer, "deliver", flaky)
    status, body = _asgi_call("POST", "/api/admin/email/send", cookie, {
        "all": False, "user_ids": [a["id"], c["id"]],
        "subject": "指定通知", "body": "hello",
    })
    data = drain(cookie, status, body)
    assert data["sent"] == 1 and data["failed"] == 1
    assert data["errors"][0]["email"] == "c@example.com"
    assert "400" in data["errors"][0]["error"]

    # 指定一个没邮箱的用户：400
    status, body = _asgi_call("POST", "/api/admin/email/send", cookie, {
        "all": False, "user_ids": [b["id"]], "subject": "x", "body": "y",
    })
    assert status == 400 and "没有绑定邮箱" in _json(body)["detail"]

    # 非管理员：403
    normal, _ = auth.create_user("normal", "password123")
    status, body = _asgi_call("POST", "/api/admin/email/send", _cookie(normal["id"]), {
        "all": True, "subject": "x", "body": "y",
    })
    assert status == 403
    # 主题/正文校验
    status, body = _asgi_call("POST", "/api/admin/email/send", cookie, {
        "all": True, "subject": "", "body": "y",
    })
    assert status == 400
