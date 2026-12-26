"""账号、登录态、邀请码。

设计取舍：
- 密码用 bcrypt（已在依赖里）存哈希；没装 bcrypt 就退回标准库的 scrypt，绝不存明文。
- 登录态是随机 token，**库里只存它的 sha256**——万一库被拖走，也拿不到能用的 token。
- 邀请制注册：每个用户注册时自动分到一个独一无二的邀请码，注册时必须填一个存在的邀请码。
  第一个用户用命令行建（`python -m deck.auth create <用户名> <密码>`）。
"""
import hashlib
import hmac
import os
import re
import secrets
import sqlite3
import sys
import time

from . import db

COOKIE_NAME = "taffy_user"
TOKEN_TTL = 30 * 24 * 3600        # 登录态 30 天
INVITE_LEN = 8
# 去掉了 0/O/1/I/B/8 这些容易看错的
INVITE_ALPHABET = "ACDEFGHJKLMNPQRSTUVWXY2345679"

NAME_MIN, NAME_MAX = 3, 20
PASSWORD_MIN = 8
EMAIL_MAX = 254
MAX_EMAILS_PER_USER = 10

# 默认管理员：第一次启动自动建。密码优先取 .env 里的 TAFFY_ADMIN_PASSWORD，
# 没配就随机生成一份写进 .cache/admin_initial_password.txt（权限 600）。
DEFAULT_ADMIN_NAME = (os.environ.get("TAFFY_ADMIN_NAME", "").strip() or "admin")
DEFAULT_ADMIN_PASSWORD = os.environ.get("TAFFY_ADMIN_PASSWORD", "").strip()

# ---------------- 密码 ----------------


def _bcrypt():
    try:
        import bcrypt
    except ImportError:
        return None
    return bcrypt


def hash_password(password):
    bcrypt = _bcrypt()
    if bcrypt is not None:
        digest = bcrypt.hashpw(password.encode("utf-8"), bcrypt.gensalt(rounds=12))
        return "bcrypt$" + digest.decode("ascii")
    salt = secrets.token_hex(16)
    digest = hashlib.scrypt(password.encode("utf-8"), salt=salt.encode(),
                            n=2 ** 14, r=8, p=1, dklen=32).hex()
    return f"scrypt${salt}${digest}"


def verify_password(password, stored):
    if not password or not stored:
        return False
    try:
        if stored.startswith("bcrypt$"):
            bcrypt = _bcrypt()
            if bcrypt is None:
                return False
            return bcrypt.checkpw(password.encode("utf-8"), stored[7:].encode("ascii"))
        if stored.startswith("scrypt$"):
            _, salt, digest = stored.split("$", 2)
            calc = hashlib.scrypt(password.encode("utf-8"), salt=salt.encode(),
                                  n=2 ** 14, r=8, p=1, dklen=32).hex()
            return hmac.compare_digest(calc, digest)
    except Exception:                  # noqa: BLE001
        return False
    return False


# ---------------- 校验 ----------------


# 用户名只认这些字符：
#   ASCII 字母数字 + _ -  → 英文名
#   中日韩统一表意文字（含扩展 A / 兼容区）→ 中文名
# 不用 str.isalnum()：它还会放行西里尔字母、希腊字母、全角字母，
# 于是「аdmin」（а 是俄文字母）看起来和 admin 一模一样却能注册，属于同形字伪装。
_NAME_CHARS = re.compile(
    r"^[A-Za-z0-9_\-\u3400-\u4dbf\u4e00-\u9fff\uf900-\ufaff]+$"
)
_EMAIL_RE = re.compile(
    r"^[a-z0-9.!#$%&'*+/=?^_`{|}~-]+@"
    r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?"
    r"(?:\.[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?)+$"
)


def check_name(name):
    """用户名：3~20 位，中文 / 英文字母 / 数字 / _ - 。"""
    name = (name or "").strip()
    if not (NAME_MIN <= len(name) <= NAME_MAX):
        return f"用户名要 {NAME_MIN}~{NAME_MAX} 个字"
    if not _NAME_CHARS.match(name):
        return "用户名只能用中文 / 英文字母 / 数字 / _ -"
    return ""


def check_password(password):
    if not password or len(password) < PASSWORD_MIN:
        return f"密码至少 {PASSWORD_MIN} 位"
    if len(password) > 200:
        return "密码太长啦"
    return ""


# ---------------- 邮箱 ----------------


def normalize_email(email):
    """邮箱统一 trim + 小写；入库和查询都用这个口径。"""
    return str(email or "").strip().lower()


def check_email(email):
    """校验邮箱格式。返回错误串，合法返回空串。"""
    original = str(email or "")
    if any(ord(ch) < 0x20 or ord(ch) == 0x7F for ch in original):
        return "邮箱格式不对"
    raw = original.strip()
    if not raw:
        return "要填邮箱"
    if len(raw) > EMAIL_MAX:
        return "邮箱太长了"
    if any(ch.isspace() for ch in raw):
        return "邮箱格式不对"
    normalized = normalize_email(raw)
    local, at, _domain = normalized.partition("@")
    if not at or not local or len(local) > 64:
        return "邮箱格式不对"
    if local.startswith(".") or local.endswith(".") or ".." in local:
        return "邮箱格式不对"
    if not _EMAIL_RE.fullmatch(normalized):
        return "邮箱格式不对"
    return ""


def emails_for_user(user_id):
    """某用户全部已验证邮箱，按绑定先后返回。"""
    if not user_id:
        return []
    with db.cursor() as conn:
        rows = conn.execute(
            "SELECT id, email, verified_at, created_at, source "
            "FROM user_emails WHERE user_id = ? ORDER BY id",
            (int(user_id),),
        ).fetchall()
    return [dict(row) for row in rows]


def user_by_email(email):
    """按已绑定邮箱找用户；大小写不敏感。"""
    normalized = normalize_email(email)
    if not normalized:
        return None
    with db.cursor() as conn:
        row = conn.execute(
            "SELECT u.* FROM users u JOIN user_emails e ON e.user_id = u.id "
            "WHERE e.email = ?",
            (normalized,),
        ).fetchone()
    return dict(row) if row else None


def add_email(user_id, email, source="bind"):
    """给用户绑定一个已验证邮箱。返回 (row, error)。"""
    user_id = int(user_id or 0)
    err = check_email(email)
    if err:
        return None, err
    normalized = normalize_email(email)
    with db.cursor() as conn:
        conn.execute("BEGIN IMMEDIATE")
        return _add_email_tx(conn, user_id, normalized, source)


def _add_email_tx(conn, user_id, normalized, source):
    now = time.time()
    user = conn.execute("SELECT id FROM users WHERE id = ?", (user_id,)).fetchone()
    if not user:
        return None, "用户不存在"
    existing = conn.execute(
        "SELECT id, user_id FROM user_emails WHERE email = ?", (normalized,)
    ).fetchone()
    if existing:
        if existing["user_id"] == user_id:
            return None, "这个邮箱已经绑定在你的账号上了"
        return None, "这个邮箱已经被其他账号绑定了"
    count = conn.execute(
        "SELECT COUNT(*) AS n FROM user_emails WHERE user_id = ?", (user_id,)
    ).fetchone()["n"]
    if count >= MAX_EMAILS_PER_USER:
        return None, f"每个账号最多绑定 {MAX_EMAILS_PER_USER} 个邮箱"
    try:
        cur = conn.execute(
            "INSERT INTO user_emails (user_id, email, verified_at, created_at, source) "
            "VALUES (?, ?, ?, ?, ?)",
            (user_id, normalized, now, now, (source or "bind")[:20]),
        )
    except sqlite3.IntegrityError:
        return None, "这个邮箱已经被其他账号绑定了"
    row = conn.execute(
        "SELECT id, email, verified_at, created_at, source FROM user_emails WHERE id = ?",
        (cur.lastrowid,),
    ).fetchone()
    return dict(row), ""


# ---------------- 邀请码 ----------------


def new_invite_code():
    return "".join(secrets.choice(INVITE_ALPHABET) for _ in range(INVITE_LEN))


def find_by_invite(code):
    code = (code or "").strip().upper()
    if not code:
        return None
    with db.cursor() as conn:
        row = conn.execute(
            "SELECT id, name, invite_code FROM users WHERE invite_code = ?", (code,)
        ).fetchone()
    return dict(row) if row else None


# ---------------- 用户 ----------------


def create_user(name, password, invited_by="", is_admin=False, note="",
                email="", email_source="register"):
    """直接建用户（命令行 / 后台 / 初始化用，不校验邀请码）。

    email 非空时在同一事务里绑定并写入 user_emails，保证建号与邮箱绑定要么都成、
    要么都不成。返回 (user, error)。
    """
    name = (name or "").strip()
    err = check_name(name) or check_password(password)
    if err:
        return None, err
    normalized_email = normalize_email(email)
    if normalized_email:
        err = check_email(email)
        if err:
            return None, err
    digest = hash_password(password)
    with db.cursor() as conn:
        conn.execute("BEGIN IMMEDIATE")
        return _create_user_tx(conn, name, digest, invited_by, normalized_email,
                               email_source, is_admin, note)


def _create_user_tx(conn, name, digest, invited_by, normalized_email,
                    email_source="register", is_admin=False, note=""):
    now = time.time()
    try:
        # 大小写不同也当重名：Admin / admin 同时存在容易被冒充
        exists = conn.execute(
            "SELECT 1 FROM users WHERE lower(name) = lower(?)", (name,)
        ).fetchone()
        if exists:
            return None, "这个名字被占了（大小写不同的也算同名）"
        if normalized_email:
            taken = conn.execute(
                "SELECT user_id FROM user_emails WHERE email = ?", (normalized_email,)
            ).fetchone()
            if taken:
                return None, "这个邮箱已经被绑定了，换一个或直接登录"
        code = new_invite_code()
        for _ in range(12):
            if not conn.execute("SELECT 1 FROM users WHERE invite_code = ?", (code,)).fetchone():
                break
            code = new_invite_code()
        cur = conn.execute(
            "INSERT INTO users (name, password_hash, invite_code, invited_by, created_at, "
            "                   is_admin, disabled, note, last_login) "
            "VALUES (?, ?, ?, ?, ?, ?, 0, ?, ?)",
            (name, digest, code, invited_by, now,
             1 if is_admin else 0, note or "", now),
        )
        user_id = cur.lastrowid
        if normalized_email:
            conn.execute(
                "INSERT INTO user_emails "
                "  (user_id, email, verified_at, created_at, source) "
                "VALUES (?, ?, ?, ?, ?)",
                (user_id, normalized_email, now, now, (email_source or "register")[:20]),
            )
    except sqlite3.IntegrityError:
        conn.rollback()
        return None, "这个邮箱或用户名已经被占用了"
    return {"id": user_id, "name": name, "invite_code": code,
            "invited_by": invited_by, "created_at": now,
            "is_admin": bool(is_admin), "disabled": False, "ban_until": 0.0,
            "note": note or "", "email": normalized_email,
            "emails": ([{"id": 0, "email": normalized_email,
                         "verified_at": now, "created_at": now,
                         "source": (email_source or "register")}]
                       if normalized_email else [])}, ""


def register(name, password, invite):
    """邀请码注册。返回 (user, error)。"""
    name = (name or "").strip()
    code = (invite or "").strip().upper()
    if not code:
        return None, "要填邀请码（找已经在用的用户要一个）"
    err = check_name(name) or check_password(password)
    if err:
        return None, err
    inviter = find_by_invite(code)
    if not inviter:
        return None, "邀请码不对，检查一下大小写和有没有漏字符"
    return create_user(name, password, invited_by=inviter["name"])


def find_by_name(name):
    name = (name or "").strip()
    with db.cursor() as conn:
        row = conn.execute("SELECT * FROM users WHERE name = ?", (name,)).fetchone()
    return dict(row) if row else None


def find_by_id(user_id):
    with db.cursor() as conn:
        row = conn.execute("SELECT * FROM users WHERE id = ?", (user_id,)).fetchone()
    return dict(row) if row else None


def lookup(name, password):
    """登录校验：返回 (user, reason)。

    reason 三种：
      ""        登录成功
      "banned"  账号被封（user 里带着 ban_until）
      "bad"     用户名或密码不对

    单独拆出来是为了让接口能区分「密码错」和「被封了」——以前两种情况
    都返回 None，用户看到的是「用户名或密码不对」，不知道自己是被封了。
    """
    identifier = (name or "").strip()
    user = user_by_email(identifier) if "@" in identifier else find_by_name(identifier)
    if not user:
        return None, "bad"
    if user.get("disabled") and not is_banned(user):
        clear_ban(user["id"])          # 临时封禁到期了，顺手把标记清掉
        user["disabled"] = 0
        user["ban_until"] = 0
    if is_banned(user):
        return user, "banned"
    if not verify_password(password, user["password_hash"]):
        return None, "bad"
    with db.cursor() as conn:
        conn.execute("UPDATE users SET last_login = ? WHERE id = ?",
                     (time.time(), user["id"]))
    user["last_login"] = time.time()
    return user, ""


def authenticate(name, password):
    """老的入口：只回 user 或 None（被封也算 None）。"""
    user, reason = lookup(name, password)
    return user if reason == "" else None


def _left_text(seconds):
    """把剩余秒数说成人话：2 天 3 小时 / 5 小时 20 分 / 8 分钟。"""
    seconds = max(0, int(seconds))
    days, rest = divmod(seconds, 86400)
    hours, rest = divmod(rest, 3600)
    minutes = rest // 60
    if days:
        return f"{days} 天" + (f" {hours} 小时" if hours else "")
    if hours:
        return f"{hours} 小时" + (f" {minutes} 分" if minutes else "")
    return f"{max(1, minutes)} 分钟"


def ban_detail(user, now=None):
    """被封账号的说明：永久 / 到什么时候解封 / 还剩多久。

    返回 {"permanent": bool, "until": 时间戳（永久为 0）, "text": 给用户看的一句话}
    """
    until = float(user.get("ban_until") or 0)
    if until <= 0:
        return {"permanent": True, "until": 0,
                "text": "账号已被永久封禁，请联系管理员解封"}
    now = now or time.time()
    stamp = time.strftime("%Y-%m-%d %H:%M", time.localtime(until))
    return {"permanent": False, "until": until,
            "text": f"账号已被封禁，解封时间 {stamp}（还剩 {_left_text(until - now)}）"}


def touch_active(user_id):
    """记录「最近一次使用 agent 对话」的时间（后台看活跃度用）。"""
    if not user_id:
        return
    with db.cursor() as conn:
        conn.execute("UPDATE users SET last_active = ? WHERE id = ?",
                     (time.time(), int(user_id)))


def public_user(user):
    """给前端看的用户信息（绝不带密码哈希）。"""
    if not user:
        return None
    emails = emails_for_user(user["id"])
    return {"id": user["id"], "name": user["name"],
            "invite_code": user["invite_code"],
            "invited_by": user.get("invited_by", ""),
            "email": emails[0]["email"] if emails else "",
            "emails": emails,
            "has_email": bool(emails),
            "is_admin": bool(user.get("is_admin")),
            "disabled": bool(user.get("disabled")),
            "ban_until": float(user.get("ban_until") or 0),
            "banned": is_banned(user),
            "note": user.get("note", ""),
            "created_at": user.get("created_at", 0),
            "last_login": user.get("last_login", 0),
            "last_active": user.get("last_active", 0)}


# ---------------- 管理员 ----------------


def is_admin(user):
    return bool(user and user.get("is_admin"))


def ensure_default_admin():
    """第一次启动时建默认管理员。

    已存在任何管理员就什么都不做。密码优先取 TAFFY_ADMIN_PASSWORD，
    没配就随机生成，写进 .cache/admin_initial_password.txt 并在日志里打出来。
    返回 {"name", "password", "generated"} 或 None（不用建）。
    """
    with db.cursor() as conn:
        row = conn.execute("SELECT COUNT(*) AS n FROM users WHERE is_admin = 1").fetchone()
        if row and row["n"]:
            return None

    password = DEFAULT_ADMIN_PASSWORD
    generated = False
    if not password:
        password = secrets.token_urlsafe(12)
        generated = True

    user, err = create_user(DEFAULT_ADMIN_NAME, password, invited_by="system", is_admin=True,
                            note="默认管理员（首次启动自动创建）")
    if err:
        # 名字被占了（老库升级上来的情况）：把那个用户提权
        existing = find_by_name(DEFAULT_ADMIN_NAME)
        if not existing:
            return None
        with db.cursor() as conn:
            conn.execute("UPDATE users SET is_admin = 1 WHERE id = ?", (existing["id"],))
        if DEFAULT_ADMIN_PASSWORD:
            set_password(existing["id"], DEFAULT_ADMIN_PASSWORD)
        return {"name": DEFAULT_ADMIN_NAME, "password": DEFAULT_ADMIN_PASSWORD,
                "generated": not bool(DEFAULT_ADMIN_PASSWORD)}

    if generated:
        try:
            from .config import PROJECT_ROOT
            path = os.path.join(PROJECT_ROOT, ".cache", "admin_initial_password.txt")
            os.makedirs(os.path.dirname(path), exist_ok=True)
            with open(path, "w", encoding="utf-8") as fh:
                fh.write(f"用户名：{user['name']}\n密码：{password}\n"
                         f"（登录后请尽快在后台改掉，然后把本文件删掉）\n")
            os.chmod(path, 0o600)
        except OSError:
            pass
        print(f"[admin] 已创建默认管理员 {user['name']}，初始密码 {password} "
              f"（也写在 .cache/admin_initial_password.txt，登录后请尽快改掉）", flush=True)
    return {"name": user["name"], "password": password, "generated": generated}


def set_password(user_id, password):
    err = check_password(password)
    if err:
        return err
    with db.cursor() as conn:
        conn.execute("UPDATE users SET password_hash = ? WHERE id = ?",
                     (hash_password(password), user_id))
        conn.execute("UPDATE password_reset_tokens SET used_at = ? "
                     "WHERE user_id = ? AND used_at = 0", (time.time(), user_id))
    return ""


def change_password(user_id, old_password, new_password):
    """用户自己改密码：要先验旧密码。返回错误串，成功返回空。"""
    user = find_by_id(user_id)
    if not user:
        return "用户不存在"
    if not verify_password(old_password, user["password_hash"]):
        return "原密码不对"
    return set_password(user_id, new_password)


# ---------------- 封禁 ----------------


def is_banned(user, now=None):
    """这个账号**现在**算不算被封。

    disabled=1 且 ban_until=0 → 永久封禁；
    临时封禁到期后自动算没封（不用管理员手动解）。
    """
    if not user or not user.get("disabled"):
        return False
    until = float(user.get("ban_until") or 0)
    if until <= 0:
        return True
    return until > (now or time.time())


def set_ban(user_id, minutes=0):
    """封号。minutes <= 0 表示永久封禁；否则封到这个时间点。"""
    now = time.time()
    until = 0.0 if int(minutes or 0) <= 0 else now + int(minutes) * 60
    with db.cursor() as conn:
        conn.execute("UPDATE users SET disabled = 1, ban_until = ? WHERE id = ?",
                     (until, user_id))
        conn.execute("DELETE FROM auth_tokens WHERE user_id = ?", (user_id,))
    return until


def clear_ban(user_id):
    with db.cursor() as conn:
        conn.execute("UPDATE users SET disabled = 0, ban_until = 0 WHERE id = ?", (user_id,))


# ---------------- 登录态 ----------------


def _token_hash(token):
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def issue_token(user_id, ip="", ua=""):
    """发一个新的登录 token（原文给 cookie，库里只留哈希）。"""
    raw = secrets.token_urlsafe(32)
    now = time.time()
    with db.cursor() as conn:
        conn.execute("DELETE FROM auth_tokens WHERE expires_at < ?", (now,))
        conn.execute(
            "INSERT INTO auth_tokens (token_hash, user_id, created_at, expires_at, ip, ua) "
            "VALUES (?, ?, ?, ?, ?, ?)",
            (_token_hash(raw), user_id, now, now + TOKEN_TTL, (ip or "")[:64], (ua or "")[:300]),
        )
    return raw


def resolve_token(token):
    """token -> user dict；无效或过期返回 None。"""
    if not token:
        return None
    with db.cursor() as conn:
        row = conn.execute(
            "SELECT u.* FROM auth_tokens t JOIN users u ON u.id = t.user_id "
            "WHERE t.token_hash = ? AND t.expires_at > ?",
            (_token_hash(token), time.time()),
        ).fetchone()
    return dict(row) if row else None


def revoke_token(token):
    if not token:
        return
    with db.cursor() as conn:
        conn.execute("DELETE FROM auth_tokens WHERE token_hash = ?", (_token_hash(token),))


def revoke_all(user_id):
    with db.cursor() as conn:
        conn.execute("DELETE FROM auth_tokens WHERE user_id = ?", (user_id,))


# ---------------- 命令行 ----------------

_USAGE = """用法：
  python -m deck.auth create <用户名> <密码>    # 建用户（第一个用户这么建）
  python -m deck.auth list                      # 看现有用户和邀请码
"""


def main(argv):
    if not argv or argv[0] in ("-h", "--help", "help"):
        print(_USAGE)
        return 0
    cmd = argv[0]
    if cmd == "create":
        if len(argv) < 3:
            print(_USAGE)
            return 2
        user, err = create_user(argv[1], argv[2])
        if err:
            print(f"❌ {err}")
            return 1
        print(f"✅ 建好了：{user['name']}")
        print(f"   邀请码：{user['invite_code']}（把这个给要注册的人）")
        return 0
    if cmd == "list":
        with db.cursor() as conn:
            rows = conn.execute(
                "SELECT id, name, invite_code, invited_by, created_at, is_admin, disabled, ban_until "
                "FROM users ORDER BY id").fetchall()
        if not rows:
            print("还没有用户。用 `python -m deck.auth create <用户名> <密码>` 建第一个。")
            return 0
        print(f"{'ID':<4} {'用户名':<14} {'邀请码':<10} {'邀请人':<12} 注册时间")
        for row in rows:
            ts = time.strftime("%Y-%m-%d %H:%M", time.localtime(row["created_at"]))
            flag = "管理员" if row["is_admin"] else ""
            if row["disabled"]:
                until = row["ban_until"] or 0
                if until:
                    flag += "（封到 %s）" % time.strftime(
                        "%m-%d %H:%M", time.localtime(until))
                else:
                    flag += "（永久封禁）"
            print(f"{row['id']:<4} {row['name']:<14} {row['invite_code']:<10} "
                  f"{row['invited_by'] or '-':<12} {ts}  {flag}")
        return 0
    print(_USAGE)
    return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
