"""邮箱验证码、发送限频、邮箱注册/绑定、15 分钟改密码链接。

安全口径：
- 验证码/重置 token 都只存哈希；验证码错误次数和过期都落库。
- 发送限频按 IP+UA 的 HMAC 令牌 + 邮箱双维度，服务端强制，前端倒计时只是提示。
- 邮箱全局唯一由 user_emails 唯一索引最终兜底；注册/绑定/重置都在事务里完成。
- 改密码链接只凭 token 定位用户，不接受前端传 user_id；成功后撤销该用户全部登录态。
"""
from __future__ import annotations

import hashlib
import hmac
import math
import os
import secrets
import time

from . import auth, db, mailer

CODE_TTL = 10 * 60                  # 验证码 10 分钟
CODE_ATTEMPTS = 5                   # 验证码最多错 5 次
RESET_TTL = 15 * 60                 # 改密码链接 15 分钟
SEND_WINDOW = 60                    # 同一 token / 同一邮箱 60 秒 1 次
TOKEN_HOURLY = 10                   # 同一 token 每小时最多 10 次
EMAIL_HOURLY = 8                    # 同一邮箱每小时最多 8 次
PURPOSES = ("register", "bind", "reset_password")


class EmailAuthError(Exception):
    """给接口层直接映射 HTTP 状态码的邮箱认证错误。"""

    def __init__(self, message, status=400, retry_after=0):
        super().__init__(message)
        self.message = str(message)
        self.status = int(status)
        self.retry_after = int(retry_after)


def _secret():
    raw = (
        os.environ.get("TAFFY_EMAIL_RATE_SECRET", "").strip()
        or os.environ.get("SESSION_SECRET", "").strip()
        or "taffy-email-rate-local-dev"
    )
    return raw.encode("utf-8")


def rate_token(ip, ua):
    """IP + User-Agent 的 HMAC 令牌；库里只存它，不存裸 IP/UA。"""
    ua_text = str(ua or "").strip()[:512]
    ip_text = str(ip or "").strip()[:128]
    return hmac.new(
        _secret(), f"{ip_text}\n{ua_text}".encode("utf-8"), hashlib.sha256
    ).hexdigest()


def _code_hash(email, purpose, user_id, code):
    message = f"email-code-v1|{purpose}|{email}|{int(user_id or 0)}|{code}"
    return hmac.new(_secret(), message.encode("utf-8"), hashlib.sha256).hexdigest()


def _reset_hash(token):
    return hashlib.sha256(str(token).encode("utf-8")).hexdigest()


def mask_email(email):
    """给用户名找回流程展示的打码邮箱：保留可辨认的首尾，不返回完整地址。"""
    email = auth.normalize_email(email)
    local, at, domain = email.partition("@")
    if not at:
        return "***"
    if len(local) <= 2:
        masked = local[:1] + "***"
    elif len(local) <= 5:
        masked = local[0] + "***" + local[-1]
    else:
        masked = local[:2] + "***" + local[-2:]
    return f"{masked}@{domain}"


def password_reset_hint(identifier):
    """第一步输入账号时，返回该账号绑定邮箱的打码列表，供用户补全。

    只返回打码值；完整邮箱必须由用户在第二步自己补全，再经账号+邮箱匹配校验。
    """
    identifier = str(identifier or "").strip()
    if not identifier:
        raise EmailAuthError("要填用户名或邮箱")
    if "@" in identifier:
        # 输入本身是邮箱：前端直接走发送，不需要补全
        return {"ok": True, "kind": "email", "has_account": False, "masked": []}
    user = auth.find_by_name(identifier)
    emails = auth.emails_for_user(user["id"]) if user else []
    return {
        "ok": True,
        "kind": "account",
        "has_account": bool(user),
        "masked": [mask_email(item["email"]) for item in emails],
    }


def _cleanup(conn, now):
    conn.execute("DELETE FROM email_sends WHERE created_at < ?", (now - 2 * 86400,))
    conn.execute("DELETE FROM email_codes WHERE expires_at < ?", (now - 86400,))
    conn.execute("DELETE FROM password_reset_tokens WHERE expires_at < ?", (now - 86400,))


def cleanup_expired(now=None):
    """清掉过期记录；发信和改密入口也会顺手调用。"""
    now = now or time.time()
    with db.cursor() as conn:
        conn.execute("BEGIN IMMEDIATE")
        _cleanup(conn, now)


def _check_rate(conn, email, token_hash, now):
    """检查 60 秒窗口和每小时上限；违反时抛出 429 错误并带 retry_after。"""
    row = conn.execute(
        "SELECT MAX(created_at) AS latest FROM email_sends WHERE token_hash = ?",
        (token_hash,),
    ).fetchone()
    latest = row["latest"] if row else None
    if latest is not None and now - latest < SEND_WINDOW:
        raise EmailAuthError(
            "发送太频繁了，一分钟后再试", status=429,
            retry_after=max(1, math.ceil(SEND_WINDOW - (now - latest))),
        )

    row = conn.execute(
        "SELECT MAX(created_at) AS latest FROM email_sends WHERE email = ?",
        (email,),
    ).fetchone()
    latest = row["latest"] if row else None
    if latest is not None and now - latest < SEND_WINDOW:
        raise EmailAuthError(
            "这个邮箱刚发过验证码，一分钟后再试", status=429,
            retry_after=max(1, math.ceil(SEND_WINDOW - (now - latest))),
        )

    row = conn.execute(
        "SELECT COUNT(*) AS n, MIN(created_at) AS oldest FROM email_sends "
        "WHERE token_hash = ? AND created_at > ?",
        (token_hash, now - 3600),
    ).fetchone()
    if row and row["n"] >= TOKEN_HOURLY:
        raise EmailAuthError(
            "这个设备/网络今天发得太频繁了，过一会儿再试", status=429,
            retry_after=max(1, math.ceil(row["oldest"] + 3600 - now)),
        )

    row = conn.execute(
        "SELECT COUNT(*) AS n, MIN(created_at) AS oldest FROM email_sends "
        "WHERE email = ? AND created_at > ?",
        (email, now - 3600),
    ).fetchone()
    if row and row["n"] >= EMAIL_HOURLY:
        raise EmailAuthError(
            "这个邮箱今天发得太频繁了，过一会儿再试", status=429,
            retry_after=max(1, math.ceil(row["oldest"] + 3600 - now)),
        )


def _reserve_send(conn, email, purpose, token_hash, now):
    _check_rate(conn, email, token_hash, now)
    conn.execute(
        "INSERT INTO email_sends (email, purpose, token_hash, created_at) VALUES (?, ?, ?, ?)",
        (email, purpose, token_hash, now),
    )


def _consume_code(conn, email, purpose, code, user_id=0):
    """在调用方写事务内消费；错码记账正常提交，业务失败由调用方回滚。"""
    code = str(code or "").strip()
    now = time.time()
    row = conn.execute(
        "SELECT * FROM email_codes WHERE email = ? AND purpose = ? AND user_id = ? "
        "AND used_at = 0 ORDER BY id DESC LIMIT 1",
        (email, purpose, int(user_id or 0)),
    ).fetchone()
    if not row:
        return None, "验证码不对或已过期"
    if row["expires_at"] <= now:
        conn.execute("UPDATE email_codes SET used_at = ? WHERE id = ?", (now, row["id"]))
        return None, "验证码不对或已过期"
    if row["attempts"] >= CODE_ATTEMPTS:
        conn.execute("UPDATE email_codes SET used_at = ? WHERE id = ?", (now, row["id"]))
        return None, "验证码错误次数过多，请重新发送"
    expected = row["code_hash"]
    actual = _code_hash(email, purpose, user_id, code)
    if not hmac.compare_digest(expected, actual):
        attempts = int(row["attempts"]) + 1
        if attempts >= CODE_ATTEMPTS:
            conn.execute(
                "UPDATE email_codes SET attempts = ?, used_at = ? WHERE id = ?",
                (attempts, now, row["id"]),
            )
            return None, "验证码错误次数过多，请重新发送"
        conn.execute(
            "UPDATE email_codes SET attempts = ? WHERE id = ?", (attempts, row["id"])
        )
        return None, "验证码不对或已过期"
    changed = conn.execute(
        "UPDATE email_codes SET used_at = ? WHERE id = ? AND used_at = 0",
        (now, row["id"]),
    )
    if changed.rowcount != 1:
        return None, "验证码不对或已过期"
    return row, ""


def send_code(email, purpose, ip="", ua="", user_id=0):
    """发送注册/绑定验证码。返回公开信息；错误抛 EmailAuthError。"""
    purpose = (purpose or "").strip()
    if purpose not in ("register", "bind"):
        raise EmailAuthError("不支持的验证码用途")
    email = auth.normalize_email(email)
    err = auth.check_email(email)
    if err:
        raise EmailAuthError(err)
    user_id = int(user_id or 0)
    if purpose == "register" and user_id:
        raise EmailAuthError("注册验证码不能绑定用户")
    if purpose == "bind":
        if not user_id:
            raise EmailAuthError("绑定邮箱需要登录")
        user = auth.find_by_id(user_id)
        if not user:
            raise EmailAuthError("用户不存在", status=404)
    if purpose == "register" and auth.user_by_email(email):
        raise EmailAuthError("这个邮箱已经注册了，可以直接登录", status=409)

    token_hash = rate_token(ip, ua)
    code = f"{secrets.randbelow(1_000_000):06d}"
    code_hash = _code_hash(email, purpose, user_id, code)
    now = time.time()
    with db.cursor() as conn:
        conn.execute("BEGIN IMMEDIATE")
        _cleanup(conn, now)
        _reserve_send(conn, email, purpose, token_hash, now)
        conn.execute(
            "UPDATE email_codes SET used_at = ? "
            "WHERE email = ? AND purpose = ? AND user_id = ? AND used_at = 0",
            (now, email, purpose, user_id),
        )
        conn.execute(
            "INSERT INTO email_codes "
            "(email, purpose, user_id, code_hash, token_hash, created_at, expires_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?)",
            (email, purpose, user_id, code_hash, token_hash, now, now + CODE_TTL),
        )
    try:
        mailer.send_verification_code(email, code, purpose)
    except mailer.MailError as exc:
        raise EmailAuthError(str(exc), status=503) from exc
    return {"ok": True, "retry_after": SEND_WINDOW, "expires_in": CODE_TTL}


def bind_send_code(user_id, email, ip="", ua=""):
    """给已登录用户发绑定邮箱验证码；先检查邮箱归属/上限。"""
    email = auth.normalize_email(email)
    err = auth.check_email(email)
    if err:
        raise EmailAuthError(err)
    user = auth.find_by_id(int(user_id or 0))
    if not user:
        raise EmailAuthError("用户不存在", status=404)
    owner = auth.user_by_email(email)
    if owner:
        if owner["id"] == user["id"]:
            raise EmailAuthError("这个邮箱已经绑定在你的账号上了", status=409)
        raise EmailAuthError("这个邮箱已经被其他账号绑定了", status=409)
    count = len(auth.emails_for_user(user["id"]))
    if count >= auth.MAX_EMAILS_PER_USER:
        raise EmailAuthError(f"每个账号最多绑定 {auth.MAX_EMAILS_PER_USER} 个邮箱", status=409)
    return send_code(email, "bind", ip=ip, ua=ua, user_id=user["id"])


def bind_verify(user_id, email, code):
    """验证并绑定邮箱；返回 (user, error)。只允许当前登录用户消费自己的码。"""
    email = auth.normalize_email(email)
    err = auth.check_email(email)
    if err:
        return None, err
    user = auth.find_by_id(int(user_id or 0))
    if not user:
        return None, "用户不存在"
    with db.cursor() as conn:
        conn.execute("BEGIN IMMEDIATE")
        _, err = _consume_code(conn, email, "bind", code, user["id"])
        if err:
            return None, err
        _, err = auth._add_email_tx(conn, user["id"], email, "bind")
        if err:
            conn.rollback()
            return None, err
    fresh = auth.find_by_id(user["id"])
    if fresh:
        fresh["email"] = email
        fresh["emails"] = auth.emails_for_user(user["id"])
    return fresh, ""


def register_with_email(name, password, email, code, invite="", ip="", ua=""):
    """邮箱验证码注册：建用户 + 绑定邮箱 + 消费验证码。返回 (user, error)。"""
    name = (name or "").strip()
    email = auth.normalize_email(email)
    err = auth.check_name(name) or auth.check_password(password) or auth.check_email(email)
    if err:
        return None, err
    inviter = None
    if (invite or "").strip():
        inviter = auth.find_by_invite(invite)
        if not inviter:
            return None, "邀请码不对，检查一下大小写和有没有漏字符"
    if auth.user_by_email(email):
        return None, "这个邮箱已经被绑定了，换一个或直接登录"
    digest = auth.hash_password(password)
    with db.cursor() as conn:
        conn.execute("BEGIN IMMEDIATE")
        _, err = _consume_code(conn, email, "register", code)
        if err:
            return None, err
        user, err = auth._create_user_tx(
            conn, name, digest, inviter["name"] if inviter else "邮箱注册", email,
        )
        if err:
            conn.rollback()
            return None, err
    fresh = auth.find_by_id(user["id"])
    if fresh:
        fresh["email"] = email
        fresh["emails"] = auth.emails_for_user(user["id"])
    return fresh or user, ""


def request_password_reset(email, ip="", ua="", origin="", identifier=""):
    """发 15 分钟改密码链接；对不存在邮箱也返回统一成功。

    identifier 非空时表示用户第一步输入的是用户名：完整邮箱必须与该用户名
    绑定的是同一个，否则拒绝发送，避免拿用户名乱配别人的邮箱。
    """
    email = auth.normalize_email(email)
    err = auth.check_email(email)
    if err:
        raise EmailAuthError(err)
    identifier = str(identifier or "").strip()
    if identifier:
        owner = auth.user_by_email(email)
        named = auth.find_by_name(identifier)
        if not owner or not named or owner["id"] != named["id"]:
            raise EmailAuthError("账号和邮箱不匹配，请重新填写")
    origin = (origin or mailer.public_origin() or "").rstrip("/")
    if not origin:
        raise EmailAuthError("改密码链接配置缺失，请联系管理员", status=503)
    user = auth.user_by_email(email)
    now = time.time()
    raw_token = ""
    reset_url = ""
    with db.cursor() as conn:
        conn.execute("BEGIN IMMEDIATE")
        _cleanup(conn, now)
        _reserve_send(conn, email, "reset_password", rate_token(ip, ua), now)
        if user:
            link = conn.execute(
                "SELECT id FROM user_emails WHERE user_id = ? AND email = ?",
                (user["id"], email),
            ).fetchone()
            if link:
                raw_token = secrets.token_urlsafe(32)
                conn.execute(
                    "UPDATE password_reset_tokens SET used_at = ? "
                    "WHERE user_id = ? AND used_at = 0",
                    (now, user["id"]),
                )
                conn.execute(
                    "INSERT INTO password_reset_tokens "
                    "(user_id, email_id, token_hash, created_at, expires_at) "
                    "VALUES (?, ?, ?, ?, ?)",
                    (user["id"], link["id"], _reset_hash(raw_token),
                     now, now + RESET_TTL),
                )
                reset_url = f"{origin}/reset-password#token={raw_token}"
    if reset_url and user:
        try:
            mailer.send_password_reset(email, reset_url, name=user.get("name", ""))
        except mailer.MailError as exc:
            # 不让「邮箱是否存在」通过 503 泄露；失败只记日志，发信限频仍生效。
            print(f"[mail] 改密码邮件发送失败：{exc}", flush=True)
    return {"ok": True, "retry_after": SEND_WINDOW}


def reset_password(token, new_password):
    """用邮箱链接设新密码；返回 (user, error)。"""
    err = auth.check_password(new_password)
    if err:
        return None, err
    raw = str(token or "").strip()
    if not raw or len(raw) > 256:
        return None, "链接无效或已过期，请重新发送"
    new_hash = auth.hash_password(new_password)
    now = time.time()
    invalid = "链接无效或已过期，请重新发送"
    with db.cursor() as conn:
        conn.execute("BEGIN IMMEDIATE")
        row = conn.execute(
            "SELECT t.id, t.user_id, t.email_id, t.expires_at, t.used_at, "
            "       e.user_id AS email_user_id "
            "FROM password_reset_tokens t "
            "JOIN user_emails e ON e.id = t.email_id "
            "WHERE t.token_hash = ?",
            (_reset_hash(raw),),
        ).fetchone()
        if (not row or row["used_at"] or row["expires_at"] <= now
                or row["email_user_id"] != row["user_id"]):
            return None, invalid
        user = conn.execute("SELECT * FROM users WHERE id = ?", (row["user_id"],)).fetchone()
        if not user:
            return None, invalid
        conn.execute(
            "UPDATE users SET password_hash = ? WHERE id = ?", (new_hash, user["id"])
        )
        conn.execute(
            "UPDATE password_reset_tokens SET used_at = ? WHERE user_id = ?",
            (now, user["id"]),
        )
        conn.execute("DELETE FROM auth_tokens WHERE user_id = ?", (user["id"],))
        emails = [
            dict(r) for r in conn.execute(
                "SELECT id, email, verified_at, created_at, source "
                "FROM user_emails WHERE user_id = ? ORDER BY id",
                (user["id"],),
            ).fetchall()
        ]
    result = dict(user)
    result["emails"] = emails
    result["email"] = emails[0]["email"] if emails else ""
    result["has_email"] = bool(emails)
    return result, ""
