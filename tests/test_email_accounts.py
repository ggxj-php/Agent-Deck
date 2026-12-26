"""账号 / 多邮箱 / 用户名或邮箱登录：邮箱唯一性与旧账号兼容。"""
import pytest

from deck import auth, db


@pytest.fixture(autouse=True)
def fresh_db(tmp_path, monkeypatch):
    monkeypatch.setattr(db, "DB_PATH", str(tmp_path / "test.db"))
    monkeypatch.setattr(db, "_ready", False)
    db.init()
    yield
    monkeypatch.setattr(db, "_ready", False)


def make_user(name="someone", password="password123", email=""):
    user, err = auth.create_user(name, password, email=email)
    assert not err, err
    return user


def test_邮箱归一化和校验():
    assert auth.normalize_email("  Alice@Example.COM ") == "alice@example.com"
    assert auth.check_email("alice@example.com") == ""
    assert auth.check_email("a+b.c@sub.example.co.uk") == ""
    for bad in ("", "x", "a@b", "@example.com", "a@@example.com",
                "a b@example.com", "a@.com", "a@b..com", "a@-b.com",
                "a" * 65 + "@example.com", "a@example.com\n"):
        assert auth.check_email(bad), bad


def test_新用户可带邮箱注册并立刻能按用户名或邮箱登录():
    user = make_user("alice", email="Alice@Example.com")
    assert user["email"] == "alice@example.com"
    assert auth.user_by_email("ALICE@example.com")["id"] == user["id"]
    assert auth.lookup("alice", "password123")[0]["id"] == user["id"]
    assert auth.lookup("alice@example.com", "password123")[0]["id"] == user["id"]
    assert auth.lookup("ALICE@EXAMPLE.COM", "password123")[0]["id"] == user["id"]
    assert auth.lookup("alice@example.com", "wrong-password") == (None, "bad")
    assert auth.lookup("nobody@example.com", "password123") == (None, "bad")

    pub = auth.public_user(auth.find_by_id(user["id"]))
    assert pub["email"] == "alice@example.com"
    assert pub["has_email"] is True
    assert [item["email"] for item in pub["emails"]] == ["alice@example.com"]
    assert pub["emails"][0]["verified_at"] > 0
    assert pub["emails"][0]["source"] == "register"


def test_邮箱全局唯一_不能被别的用户注册或绑定():
    user = make_user("alice", email="shared@example.com")
    other, err = auth.create_user("bob", "password123", email="SHARED@example.com")
    assert other is None and "邮箱" in err

    bob = make_user("bob")
    row, err = auth.add_email(bob["id"], "shared@example.com")
    assert row is None and "邮箱" in err

    # 原绑定不受影响
    assert auth.user_by_email("shared@example.com")["id"] == user["id"]


def test_同一用户可绑定多个邮箱但同一邮箱不能重复绑():
    user = make_user("alice", email="first@example.com")
    row, err = auth.add_email(user["id"], "Second@Example.com", source="bind")
    assert not err, err
    assert row["email"] == "second@example.com"

    again, err = auth.add_email(user["id"], "SECOND@example.com")
    assert again is None and "已经绑定" in err
    emails = auth.emails_for_user(user["id"])
    assert [e["email"] for e in emails] == ["first@example.com", "second@example.com"]
    assert auth.lookup("second@example.com", "password123")[0]["id"] == user["id"]


def test_每用户邮箱数量有上限():
    user = make_user("alice", email="mail0@example.com")
    for i in range(1, auth.MAX_EMAILS_PER_USER):
        _, err = auth.add_email(user["id"], f"mail{i}@example.com")
        assert not err, err
    row, err = auth.add_email(user["id"], "one-too-many@example.com")
    assert row is None and "最多" in err
    assert len(auth.emails_for_user(user["id"])) == auth.MAX_EMAILS_PER_USER


def test_老邀请码注册与无邮箱账号完全兼容():
    inviter = make_user("inviter")
    user, err = auth.register("新来的", "newpass123", inviter["invite_code"])
    assert not err, err
    assert auth.authenticate("新来的", "newpass123")["id"] == user["id"]
    pub = auth.public_user(user)
    assert pub["email"] == ""
    assert pub["emails"] == []
    assert pub["has_email"] is False
    # 没邮箱时按用户名登录不受影响；用不存在的邮箱登录只会失败
    assert auth.lookup("新来的", "newpass123")[0]["id"] == user["id"]
    assert auth.lookup("新来的@example.com", "newpass123") == (None, "bad")


def test_删除用户会级联清掉邮箱():
    user = make_user("alice", email="alice@example.com")
    with db.cursor() as conn:
        conn.execute("DELETE FROM users WHERE id = ?", (user["id"],))
    assert auth.emails_for_user(user["id"]) == []
    assert auth.user_by_email("alice@example.com") is None


def test_邮箱大小写和空白在绑定入口同样归一():
    user = make_user("alice")
    row, err = auth.add_email(user["id"], "  MiXeD@Example.COM  ")
    assert not err, err
    assert row["email"] == "mixed@example.com"
    assert auth.user_by_email("mixed@example.com")["id"] == user["id"]
