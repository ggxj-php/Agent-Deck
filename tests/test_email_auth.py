"""邮箱验证码、IP+UA 限频、注册/绑定、15 分钟改密码链接。"""
import json
import re
import time
from pathlib import Path

import pytest

from deck import auth, db, email_auth, mailer


@pytest.fixture(autouse=True)
def env(tmp_path, monkeypatch):
    monkeypatch.setattr(db, "DB_PATH", str(tmp_path / "test.db"))
    monkeypatch.setattr(db, "_ready", False)
    db.init()
    sink = tmp_path / "sink"
    monkeypatch.setenv("TAFFY_EMAIL_SINK_DIR", str(sink))
    monkeypatch.setenv("TAFFY_PUBLIC_ORIGIN", "https://www.taffy.icu")
    monkeypatch.setenv("TAFFY_EMAIL_RATE_SECRET", "unit-test-email-secret")
    monkeypatch.delenv("RESEND_API_KEY", raising=False)
    monkeypatch.setattr(
        mailer.persona,
        "public",
        lambda: {"name": "大肥鱼", "theme": "#5b6b8c",
                 "avatar": "/api/persona/avatar?pid=taffy"},
    )
    yield sink
    monkeypatch.setattr(db, "_ready", False)


def make_user(name, email=""):
    user, err = auth.create_user(name, "password123", email=email)
    assert not err, err
    return user


def mails(sink):
    return sorted(Path(sink).glob("*.json"))


def last_mail(sink):
    files = mails(sink)
    assert files, "sink 里没有邮件"
    return json.loads(files[-1].read_text(encoding="utf-8"))


def last_code(sink):
    mail = last_mail(sink)
    match = re.search(r"验证码：(\d{6})", mail["text"])
    assert match, mail["text"]
    return match.group(1)


def last_reset_token(sink):
    mail = last_mail(sink)
    match = re.search(r"reset-password#token=([A-Za-z0-9_-]+)", mail["text"])
    assert match, mail["text"]
    return match.group(1)


def age_sends(seconds):
    """把已有发信记录整体往前拨，测试 60 秒窗口时不用真的睡。"""
    with db.cursor() as conn:
        conn.execute("UPDATE email_sends SET created_at = created_at - ?", (seconds,))


def test_注册验证码完整流程_注册后用户名和邮箱都能登录(env):
    sink = env
    result = email_auth.send_code("New@Example.com", "register", ip="1.1.1.1", ua="UA-1")
    assert result["ok"] is True and result["retry_after"] == 60
    code = last_code(sink)
    user, err = email_auth.register_with_email(
        "新用户", "password123", "NEW@example.com", code, invite="",
    )
    assert not err, err
    assert user["email"] == "new@example.com"
    assert user["invited_by"] == "邮箱注册"
    assert auth.lookup("新用户", "password123")[0]["id"] == user["id"]
    assert auth.lookup("new@example.com", "password123")[0]["id"] == user["id"]
    assert auth.user_by_email("new@example.com")["id"] == user["id"]

    # 同一个验证码不能再用；同邮箱也不能再注册
    again, err = email_auth.register_with_email(
        "另一个人", "password123", "new@example.com", code,
    )
    assert again is None and err
    with pytest.raises(email_auth.EmailAuthError) as exc:
        email_auth.send_code("new@example.com", "register", ip="1.2.3.4", ua="UA-2")
    assert exc.value.status == 409


def test_邮箱注册可以填有效邀请码_无效邀请码拒绝(env):
    inviter = make_user("inviter")
    email_auth.send_code("invitee@example.com", "register", ip="1.1.1.1", ua="UA")
    code = last_code(env)
    user, err = email_auth.register_with_email(
        "invitee", "password123", "invitee@example.com", code,
        invite=inviter["invite_code"].lower(),
    )
    assert not err, err
    assert user["invited_by"] == "inviter"

    email_auth.send_code("invitee2@example.com", "register", ip="1.1.1.2", ua="UA")
    code2 = last_code(env)
    user2, err = email_auth.register_with_email(
        "invitee2", "password123", "invitee2@example.com", code2, invite="NOSUCHCD",
    )
    assert user2 is None and "邀请码" in err
    assert auth.user_by_email("invitee2@example.com") is None


def test_同IP加UA令牌每分钟只能发一次_同邮箱也限一次(env):
    sink = env
    email_auth.send_code("a@example.com", "register", ip="2.2.2.2", ua="SAME-UA")
    assert len(mails(sink)) == 1
    with pytest.raises(email_auth.EmailAuthError) as exc:
        email_auth.send_code("b@example.com", "register", ip="2.2.2.2", ua="SAME-UA")
    assert exc.value.status == 429
    assert 1 <= exc.value.retry_after <= 60
    with pytest.raises(email_auth.EmailAuthError) as exc2:
        email_auth.send_code("a@example.com", "register", ip="3.3.3.3", ua="OTHER-UA")
    assert exc2.value.status == 429
    assert len(mails(sink)) == 1


def test_每小时限频_令牌和邮箱分别有上限(env):
    now = time.time()
    token = email_auth.rate_token("9.9.9.9", "UA")
    with db.cursor() as conn:
        for i in range(email_auth.TOKEN_HOURLY):
            conn.execute(
                "INSERT INTO email_sends (email, purpose, token_hash, created_at) "
                "VALUES (?, 'register', ?, ?)",
                (f"old{i}@example.com", token, now - 300),
            )
    with pytest.raises(email_auth.EmailAuthError) as exc:
        email_auth.send_code("fresh@example.com", "register", ip="9.9.9.9", ua="UA")
    assert exc.value.status == 429

    other_token = email_auth.rate_token("8.8.8.8", "UA")
    with db.cursor() as conn:
        for i in range(email_auth.EMAIL_HOURLY):
            conn.execute(
                "INSERT INTO email_sends (email, purpose, token_hash, created_at) "
                "VALUES (?, 'register', ?, ?)",
                ("heavy@example.com", other_token, now - 300 - i),
            )
    with pytest.raises(email_auth.EmailAuthError) as exc2:
        email_auth.send_code("HEAVY@example.com", "register", ip="8.8.8.8", ua="UA")
    assert exc2.value.status == 429


def test_验证码错误5次作废_过期验证码不可用(env):
    email_auth.send_code("a@example.com", "register", ip="2.2.2.2", ua="UA")
    code = last_code(env)
    for i in range(email_auth.CODE_ATTEMPTS):
        user, err = email_auth.register_with_email(
            "newuser", "password123", "a@example.com", "000000" if code != "000000" else "111111",
        )
        assert user is None and err
    user, err = email_auth.register_with_email("newuser", "password123", "a@example.com", code)
    assert user is None and err
    assert auth.user_by_email("a@example.com") is None

    # 新验证码过期
    age_sends(120)
    email_auth.send_code("b@example.com", "register", ip="4.4.4.4", ua="UA")
    code2 = last_code(env)
    with db.cursor() as conn:
        conn.execute(
            "UPDATE email_codes SET expires_at = ? WHERE email = ? AND used_at = 0",
            (time.time() - 1, "b@example.com"),
        )
    user, err = email_auth.register_with_email("newuser2", "password123", "b@example.com", code2)
    assert user is None and ("过期" in err or "不对" in err)


def test_绑定验证码区分用户_一个邮箱只能被一个用户绑定(env):
    a = make_user("alice")
    b = make_user("bob")
    email_auth.bind_send_code(a["id"], "shared@example.com", ip="1.1.1.1", ua="UA-A")
    code = last_code(env)

    # B 拿到 A 的码也不能用
    user, err = email_auth.bind_verify(b["id"], "shared@example.com", code)
    assert user is None and "验证码" in err, err

    user, err = email_auth.bind_verify(a["id"], "shared@example.com", code)
    assert not err, err
    assert auth.user_by_email("shared@example.com")["id"] == a["id"]
    assert email_auth.bind_verify(a["id"], "shared@example.com", code)[1]  # 一次性

    # B 不能再绑或注册同一个邮箱
    with pytest.raises(email_auth.EmailAuthError) as exc:
        email_auth.bind_send_code(b["id"], "shared@example.com", ip="1.1.1.2", ua="UA-B")
    assert exc.value.status == 409
    with pytest.raises(email_auth.EmailAuthError) as exc2:
        email_auth.send_code("shared@example.com", "register", ip="1.1.1.3", ua="UA-C")
    assert exc2.value.status == 409

    # A 已经绑过，重复绑定也拒绝
    with pytest.raises(email_auth.EmailAuthError) as exc3:
        email_auth.bind_send_code(a["id"], "SHARED@example.com", ip="1.1.1.4", ua="UA-A")
    assert "已经绑定" in exc3.value.message


def test_改密码链接15分钟一次性_只改对应用户_旧登录态失效(env):
    a = make_user("alice", email="alice@example.com")
    b = make_user("bob", email="bob@example.com")
    token_a = auth.issue_token(a["id"])
    token_b = auth.issue_token(b["id"])

    result = email_auth.request_password_reset(
        "ALICE@example.com", ip="1.1.1.1", ua="UA-A", origin="https://www.taffy.icu",
    )
    assert result["ok"] is True
    reset_token = last_reset_token(env)
    assert reset_token in last_mail(env)["html"]

    user, err = email_auth.reset_password(reset_token, "newpass456")
    assert not err, err
    assert user["id"] == a["id"]
    assert auth.resolve_token(token_a) is None
    assert auth.resolve_token(token_b) is not None
    assert auth.lookup("alice", "password123") == (None, "bad")
    assert auth.lookup("alice@example.com", "newpass456")[0]["id"] == a["id"]
    assert auth.lookup("bob", "password123")[0]["id"] == b["id"]

    # 同一链接不能再用
    user2, err2 = email_auth.reset_password(reset_token, "anotherpass789")
    assert user2 is None and ("无效" in err2 or "过期" in err2)
    assert auth.lookup("alice@example.com", "newpass456")[0]["id"] == a["id"]


def test_改密码链接过期后无效_原密码不变(env):
    user = make_user("alice", email="alice@example.com")
    email_auth.request_password_reset(
        "alice@example.com", ip="1.1.1.1", ua="UA", origin="https://www.taffy.icu",
    )
    token = last_reset_token(env)
    with db.cursor() as conn:
        conn.execute("UPDATE password_reset_tokens SET expires_at = ?", (time.time() - 1,))
    got, err = email_auth.reset_password(token, "newpass456")
    assert got is None and ("无效" in err or "过期" in err)
    assert auth.lookup("alice", "password123")[0]["id"] == user["id"]


def test_不存在的邮箱请求改密码也统一成功且不发信(env):
    result = email_auth.request_password_reset(
        "nobody@example.com", ip="1.1.1.1", ua="UA", origin="https://www.taffy.icu",
    )
    assert result["ok"] is True
    assert mails(env) == []
    with db.cursor() as conn:
        assert conn.execute(
            "SELECT COUNT(*) FROM email_sends WHERE email = ?", ("nobody@example.com",)
        ).fetchone()[0] == 1


def test_用户名找回先给打码邮箱_补全完整邮箱且匹配账号才发送(env):
    alice = make_user("alice", email="alice@example.com")
    make_user("bob", email="bob@example.com")
    assert email_auth.mask_email("1234567890@example.com") == "12***90@example.com"
    assert email_auth.mask_email("a@example.com") == "a***@example.com"

    hint = email_auth.password_reset_hint("alice")
    assert hint["kind"] == "account"
    assert hint["has_account"] is True
    assert hint["masked"] == ["a***e@example.com"]
    assert "alice@example.com" not in hint["masked"]
    missing = email_auth.password_reset_hint("nobody")
    assert missing["has_account"] is False and missing["masked"] == []
    make_user("nomail")
    no_mail_hint = email_auth.password_reset_hint("nomail")
    assert no_mail_hint["has_account"] is True and no_mail_hint["masked"] == []

    # 补全成别人的邮箱：账号和邮箱不匹配，不发信
    with pytest.raises(email_auth.EmailAuthError) as exc:
        email_auth.request_password_reset(
            "bob@example.com", ip="7.7.7.1", ua="UA", origin="https://www.taffy.icu",
            identifier="alice",
        )
    assert exc.value.status == 400 and "不匹配" in exc.value.message
    assert mails(env) == []

    # 补全正确：正常发送
    email_auth.request_password_reset(
        "alice@example.com", ip="7.7.7.1", ua="UA", origin="https://www.taffy.icu",
        identifier="alice",
    )
    assert len(mails(env)) == 1
    assert auth.user_by_email("alice@example.com")["id"] == alice["id"]


def test_同一用户新改密码链接会作废旧链接(env):
    user = make_user("alice", email="alice@example.com")
    email_auth.request_password_reset(
        "alice@example.com", ip="1.1.1.1", ua="UA", origin="https://www.taffy.icu",
    )
    old_token = last_reset_token(env)
    age_sends(120)
    email_auth.request_password_reset(
        "alice@example.com", ip="1.2.3.4", ua="UA2", origin="https://www.taffy.icu",
    )
    new_token = last_reset_token(env)
    assert old_token != new_token
    got, err = email_auth.reset_password(old_token, "newpass456")
    assert got is None and err
    got2, err2 = email_auth.reset_password(new_token, "newpass456")
    assert not err2, err2
    assert got2["id"] == user["id"]


@pytest.mark.parametrize('admin', [False, True])
def test_password_paths_invalidate_links(env, admin):
    u = make_user('changeuser', 'old@example.com')
    email_auth.request_password_reset('old@example.com')
    token = last_reset_token(env)
    if admin:
        assert not auth.set_password(u['id'], 'changed123')
    else:
        assert not auth.change_password(u['id'], 'password123', 'changed123')
    assert not email_auth.reset_password(token, 'stale1234')[0]


@pytest.mark.parametrize('bind', [False, True])
def test_atomic_consume(env, bind):
    addr = 'atomic@example.com'
    u = make_user('already')
    if bind:
        email_auth.bind_send_code(u['id'], addr)
    else:
        email_auth.send_code(addr, 'register')
    code = last_code(env)
    with db.cursor() as c:
        c.execute('CREATE TRIGGER refuse BEFORE UPDATE OF used_at ON email_codes '
                  'BEGIN SELECT RAISE(IGNORE); END')
    if bind:
        assert email_auth.bind_verify(u['id'], addr, code)[1]
    else:
        assert email_auth.register_with_email('atomicuser', 'password123', addr, code)[1]
    assert not auth.user_by_email(addr)
    assert not auth.find_by_name('atomicuser')
    with db.cursor() as c:
        c.execute('DROP TRIGGER refuse')
    if bind:
        assert email_auth.bind_verify(u['id'], addr, code)[0]
    else:
        assert email_auth.register_with_email('already', 'password123', addr, code)[1]
        assert email_auth.register_with_email('atomicuser', 'password123', addr, code)[0]
