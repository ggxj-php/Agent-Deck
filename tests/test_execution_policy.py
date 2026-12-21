"""执行策略：角色默认、个人覆盖、全局联网开关与管理员配置接口。

口径来自 docs/superpowers/specs/2026-12-20-execution.md：
- 身份与角色只认服务端账号库（auth.find_by_id / auth.is_banned），每次现查；
- 个人覆盖按 (user_id, role) 限定在当前角色：个人覆盖 > 当前角色默认 > 内置系统默认，
  全局停用联网优先于任何覆盖；降级不携带另一个角色的覆盖，恢复原角色后覆盖重新生效；
- 管理员专属能力（扩展联网、远端写）不能授予普通账号，降级后立即失效；
- 配置存独立 SQLite 表，注册 / 后台建号不复制个人覆盖；解析只查当前用户，不写库。

这里用真实临时库走 auth.register / create_user / set_ban，不 mock 账号库。
"""
import dataclasses
import inspect
import json
import time

import pytest

from deck import auth, db, execution_policy
from deck.execution_policy import BASE_HOSTS, PolicyDenied, resolve_policy

USER_DEFAULTS = {
    "run_code": True,
    "network": "basic",
    "git_local": True,
    "git_remote_write": False,
}
ADMIN_DEFAULTS = {
    "run_code": True,
    "network": "extended",
    "git_local": True,
    "git_remote_write": True,
}


@pytest.fixture(autouse=True)
def fresh_db(tmp_path, monkeypatch):
    """每条用例一个真实临时库；策略跟密码哈希无关，换掉省几百毫秒。"""
    monkeypatch.setattr(db, "DB_PATH", str(tmp_path / "policy.db"))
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


def admin_state(admin):
    return execution_policy.admin_get(admin["id"])


def update(admin, payload):
    return execution_policy.admin_update(admin["id"], payload)


def exec_sql(statement, params=()):
    with db.cursor() as conn:
        conn.execute(statement, params)


# ---------------- 默认策略 ----------------

def test_普通用户默认基础联网与本人代码执行():
    user = make_user()
    p = resolve_policy(user["id"])
    assert p.owner == user["id"]
    assert p.is_admin is False
    assert p.run_code is True
    assert p.network == "basic"
    assert p.git_local is True
    assert p.git_remote_write is False
    assert p.allowed_hosts == BASE_HOSTS


def test_管理员默认扩展联网与远端写():
    admin = make_admin()
    p = resolve_policy(admin["id"])
    assert p.is_admin is True
    assert p.run_code is True
    assert p.network == "extended"
    assert p.git_local is True
    assert p.git_remote_write is True
    # 没配扩展域名时，管理员也只多出基础域名
    assert p.allowed_hosts == BASE_HOSTS


ORIGINAL_BASE_HOSTS = (
    "github.com",
    "api.github.com",
    "raw.githubusercontent.com",
    "codeload.github.com",
    "gitee.com",
    "pypi.org",
    "files.pythonhosted.org",
    "registry.npmjs.org",
)

# 设计里每一类至少一个代表站点；以后扩容时这一类不能整类漏掉。
BASE_HOST_REPRESENTATIVES = {
    "搜索引擎": (
        "www.baidu.com",
        "www.bing.com",
        "www.google.com",
        "duckduckgo.com",
        "www.sogou.com",
    ),
    "中文社区": (
        "www.zhihu.com",
        "www.bilibili.com",
        "api.bilibili.com",
        "www.csdn.net",
        "juejin.cn",
        "www.cnblogs.com",
        "www.jianshu.com",
    ),
    "问答与百科": (
        "stackoverflow.com",
        "baike.baidu.com",
        "zh.wikipedia.org",
        "commons.wikimedia.org",
    ),
    "模型下载": (
        "huggingface.co",
        "cas-bridge.xethub.hf.co",
        "modelscope.cn",
        "hf-mirror.com",
        "cdn-lfs.hf-mirror.com",
    ),
    "国内镜像": (
        "mirrors.tuna.tsinghua.edu.cn",
        "pypi.tuna.tsinghua.edu.cn",
        "mirrors.aliyun.com",
        "mirrors.ustc.edu.cn",
        "mirrors.cloud.tencent.com",
        "mirrors.huaweicloud.com",
    ),
    "托管与下载": (
        "gitlab.com",
        "release-assets.githubusercontent.com",
        "objects.githubusercontent.com",
        "cdn.jsdelivr.net",
        "unpkg.com",
        "cdnjs.cloudflare.com",
    ),
    "开发文档": (
        "developer.mozilla.org",
        "www.python.org",
        "nodejs.org",
        "learn.microsoft.com",
        "www.runoob.com",
    ),
    "学术": (
        "arxiv.org",
        "pubmed.ncbi.nlm.nih.gov",
        "api.crossref.org",
        "api.openalex.org",
    ),
    "公共 API": (
        "api.open-meteo.com",
        "open.er-api.com",
        "nominatim.openstreetmap.org",
        "jsonplaceholder.typicode.com",
    ),
    "图片素材": (
        "unsplash.com",
        "pixabay.com",
        "www.pexels.com",
    ),
}


def test_基础域名数量去重与精确格式():
    assert isinstance(BASE_HOSTS, tuple)
    assert 80 <= len(BASE_HOSTS) == len(set(BASE_HOSTS)) <= 120
    for host in BASE_HOSTS:
        assert isinstance(host, str)
        assert host.isascii()
        assert host == host.strip().lower()
        assert "*" not in host
        assert ":" not in host
        assert "/" not in host
        labels = host.split(".")
        assert len(labels) >= 2
        assert all(label[0].isalnum() and label[-1].isalnum() for label in labels)
        assert not all(label.isdigit() for label in labels)   # 不收裸 IP
    user = make_user()
    assert resolve_policy(user["id"]).allowed_hosts == BASE_HOSTS


def test_基础域名保留原八项并覆盖设计里的各类站点():
    for host in ORIGINAL_BASE_HOSTS:
        assert host in BASE_HOSTS, f"原有基础域名丢失：{host}"
    for category, hosts in BASE_HOST_REPRESENTATIVES.items():
        for host in hosts:
            assert host in BASE_HOSTS, f"{category} 缺少代表站点：{host}"


def test_基础域名不放短链上传云存储和自有地址():
    forbidden = (
        "taffy.icu",
        "www.taffy.icu",
        "example.com",
        "localhost",
        "bit.ly",
        "t.cn",
        "tinyurl.com",
        "transfer.sh",
        "0x0.st",
        "file.io",
        "catbox.moe",
        "s3.amazonaws.com",
        "storage.googleapis.com",
        "blob.core.windows.net",
        "oss-cn-beijing.aliyuncs.com",
    )
    for host in forbidden:
        assert host not in BASE_HOSTS, f"不应授权：{host}"
    assert not any("proxy" in host for host in BASE_HOSTS)
    assert not any(host == "taffy.icu" or host.endswith(".taffy.icu")
                   for host in BASE_HOSTS)


def test_扩容后角色继承禁用与扩展隔离仍然优先():
    admin = make_admin()
    user = make_user()

    # 角色继承：普通账号拿到同一份基础清单，管理员再叠加自己的扩展域名
    update(admin, {"extended_hosts": ["api.anthropic.com"]})
    normal = resolve_policy(user["id"])
    assert normal.network == "basic"
    assert normal.allowed_hosts == BASE_HOSTS
    boss = resolve_policy(admin["id"])
    assert boss.network == "extended"
    assert set(BASE_HOSTS) < set(boss.allowed_hosts)
    assert boss.allowed_hosts[-1] == "api.anthropic.com"
    assert "api.anthropic.com" not in normal.allowed_hosts

    # 禁用：封禁账号立即拒绝，解封后恢复同一份基础清单
    auth.set_ban(user["id"], 0)
    with pytest.raises(PolicyDenied):
        resolve_policy(user["id"])
    auth.clear_ban(user["id"])
    assert resolve_policy(user["id"]).allowed_hosts == BASE_HOSTS

    # 全局停网优先于管理员和个人配置；恢复后普通用户仍只是基础清单
    update(admin, {"network_enabled": False})
    for uid in (admin["id"], user["id"]):
        p = resolve_policy(uid)
        assert p.network == "off"
        assert p.allowed_hosts == ()
    update(admin, {"network_enabled": True})
    restored = resolve_policy(user["id"])
    assert restored.network == "basic"
    assert restored.allowed_hosts == BASE_HOSTS


# ---------------- 注册 / 建号继承 ----------------

def test_邀请注册不继承管理员也不写个人覆盖():
    admin = make_admin()
    invitee = register_invitee("newbie", admin)
    p = resolve_policy(invitee["id"])
    assert p.is_admin is False
    assert p.network == "basic"
    assert p.git_remote_write is False
    assert admin_state(admin)["overrides"] == []
    with db.cursor() as conn:
        count = conn.execute("SELECT COUNT(*) FROM execution_policy_overrides").fetchone()[0]
    assert count == 0


def test_后台新建账号按角色取默认值():
    member = make_user("member")
    boss = make_admin("second-boss")
    assert resolve_policy(member["id"]).network == "basic"
    assert resolve_policy(member["id"]).is_admin is False
    assert resolve_policy(boss["id"]).network == "extended"
    assert resolve_policy(boss["id"]).git_remote_write is True


def test_旧库没有策略表时自动按当前角色补默认():
    user = make_user("legacy")
    assert resolve_policy(user["id"]).network == "basic"   # 先建好表
    for table in (
        "execution_policy_overrides",
        "execution_policy_roles",
        "execution_policy_global",
    ):
        exec_sql(f"DROP TABLE IF EXISTS {table}")
    p = resolve_policy(user["id"])                         # 缺表时自动重建并补默认
    assert p.network == "basic"
    assert p.run_code is True
    state = admin_state(make_admin("admin2"))
    assert state["role_defaults"] == {"user": USER_DEFAULTS, "admin": ADMIN_DEFAULTS}


# ---------------- 全局联网开关 ----------------

def test_全局停用联网优先于管理员和个人覆盖():
    admin = make_admin()
    user = make_user()
    update(admin, {"user_id": user["id"], "override": {"network": "basic"}})
    update(admin, {"network_enabled": False})
    for uid in (admin["id"], user["id"]):
        p = resolve_policy(uid)
        assert p.network == "off"
        assert p.allowed_hosts == ()
        # 停用联网只关网络，代码执行和本人工作区不受影响
        assert p.run_code is True
        assert p.git_local is True
    assert resolve_policy(admin["id"]).git_remote_write is True
    update(admin, {"network_enabled": True})
    assert resolve_policy(admin["id"]).network == "extended"
    assert resolve_policy(user["id"]).network == "basic"


# ---------------- 个人覆盖 ----------------

def test_个人覆盖优先于角色默认():
    admin = make_admin()
    user = make_user()
    update(admin, {"user_id": user["id"], "override": {
        "run_code": False,
        "network": "off",
        "git_local": False,
    }})
    p = resolve_policy(user["id"])
    assert p.run_code is False
    assert p.network == "off"
    assert p.allowed_hosts == ()
    assert p.git_local is False
    assert p.git_remote_write is False


def test_重置个人覆盖恢复当前角色默认():
    admin = make_admin()
    user = make_user()
    update(admin, {"user_id": user["id"], "override": {"run_code": False}})
    assert resolve_policy(user["id"]).run_code is False
    update(admin, {"user_id": user["id"], "override": {}})
    assert resolve_policy(user["id"]).run_code is True
    assert admin_state(admin)["overrides"] == []


def test_个人覆盖分次更新保留未提交字段():
    admin = make_admin()
    user = make_user()
    update(admin, {"user_id": user["id"], "override": {"network": "off"}})
    update(admin, {"user_id": user["id"], "override": {"git_local": False}})
    values = admin_state(admin)["overrides"][0]["values"]
    assert values == {"network": "off", "git_local": False}
    p = resolve_policy(user["id"])
    assert p.network == "off"
    assert p.git_local is False
    assert p.run_code is True

    # 单项恢复继承，其他覆盖保留
    update(admin, {"user_id": user["id"], "override": {"network": None}})
    assert admin_state(admin)["overrides"][0]["values"] == {"git_local": False}
    assert resolve_policy(user["id"]).network == "basic"


# ---------------- 管理员专属能力 ----------------

def test_管理员专有能力不能通过个人覆盖授予普通用户():
    admin = make_admin()
    user = make_user()
    with pytest.raises(ValueError):
        update(admin, {"user_id": user["id"], "override": {"network": "extended"}})
    with pytest.raises(ValueError):
        update(admin, {"user_id": user["id"], "override": {"git_remote_write": True}})
    p = resolve_policy(user["id"])
    assert p.network == "basic"
    assert p.git_remote_write is False


def test_管理员专有能力不能写进普通用户角色默认():
    admin = make_admin()
    with pytest.raises(ValueError):
        update(admin, {"role_defaults": {"user": {"network": "extended"}}})
    with pytest.raises(ValueError):
        update(admin, {"role_defaults": {"user": {"git_remote_write": True}}})
    assert admin_state(admin)["role_defaults"]["user"] == USER_DEFAULTS


# ---------------- 扩展域名 ----------------

def test_扩展域名经管理员配置后只对管理员开放():
    admin = make_admin()
    user = make_user()
    state = update(admin, {"extended_hosts": [
        "Example.COM", "api.anthropic.com", "example.com",
    ]})
    assert state["extended_hosts"] == ["example.com", "api.anthropic.com"]
    admin_policy = resolve_policy(admin["id"])
    assert admin_policy.network == "extended"
    assert set(admin_policy.allowed_hosts) == set(BASE_HOSTS) | {
        "example.com", "api.anthropic.com",
    }
    user_policy = resolve_policy(user["id"])
    assert user_policy.network == "basic"
    assert user_policy.allowed_hosts == BASE_HOSTS
    assert "example.com" not in user_policy.allowed_hosts


def test_未在基础清单和扩展清单里的域名不会开放():
    admin = make_admin()
    p = resolve_policy(admin["id"])
    assert "github.com" in p.allowed_hosts
    assert "evil.example" not in p.allowed_hosts
    update(admin, {"extended_hosts": ["api.anthropic.com"]})
    assert "api.anthropic.com" in resolve_policy(admin["id"]).allowed_hosts
    assert "evil.example" not in resolve_policy(admin["id"]).allowed_hosts


# ---------------- 角色默认调整 ----------------

def test_普通用户角色默认可调低且不影响管理员():
    admin = make_admin()
    user = make_user()
    update(admin, {"role_defaults": {"user": {"network": "off", "run_code": False}}})
    p = resolve_policy(user["id"])
    assert p.network == "off"
    assert p.allowed_hosts == ()
    assert p.run_code is False
    admin_p = resolve_policy(admin["id"])
    assert admin_p.network == "extended"
    assert admin_p.run_code is True


def test_管理员角色默认可调低且不保留扩展域名():
    admin = make_admin()
    update(admin, {"extended_hosts": ["api.anthropic.com"]})
    update(admin, {"role_defaults": {"admin": {"network": "basic", "git_remote_write": False}}})
    p = resolve_policy(admin["id"])
    assert p.network == "basic"
    assert p.git_remote_write is False
    assert p.allowed_hosts == BASE_HOSTS


def test_角色默认局部更新不影响其他字段():
    admin = make_admin()
    update(admin, {"role_defaults": {"user": {"network": "off"}}})
    state = admin_state(admin)
    assert state["role_defaults"]["user"] == {
        "run_code": True,
        "network": "off",
        "git_local": True,
        "git_remote_write": False,
    }
    assert state["role_defaults"]["admin"] == ADMIN_DEFAULTS


# ---------------- 升降级 ----------------

def test_升降级只合并当前角色的个人覆盖():
    admin = make_admin()
    user = make_user()
    # 普通角色下的个人覆盖
    update(admin, {"user_id": user["id"], "override": {"run_code": False}})
    assert resolve_policy(user["id"]).run_code is False

    # 升管理员：普通角色的覆盖不再合并，回到管理员角色默认
    exec_sql("UPDATE users SET is_admin = 1 WHERE id = ?", (user["id"],))
    promoted = resolve_policy(user["id"])
    assert promoted.is_admin is True
    assert promoted.network == "extended"
    assert promoted.run_code is True

    # 管理员角色下的个人覆盖
    update(admin, {"user_id": user["id"], "override": {
        "run_code": False, "network": "extended", "git_remote_write": True,
    }})
    assert resolve_policy(user["id"]).git_remote_write is True

    # 降级：管理员角色的覆盖不合并，普通角色的覆盖与默认重新生效
    exec_sql("UPDATE users SET is_admin = 0 WHERE id = ?", (user["id"],))
    demoted = resolve_policy(user["id"])
    assert demoted.is_admin is False
    assert demoted.network == "basic"
    assert demoted.git_remote_write is False
    assert demoted.run_code is False           # 恢复普通角色自己的覆盖

    # 再升管理员：管理员角色的覆盖恢复，普通角色的覆盖隐藏但保留
    exec_sql("UPDATE users SET is_admin = 1 WHERE id = ?", (user["id"],))
    again = resolve_policy(user["id"])
    assert again.run_code is False
    assert again.network == "extended"
    assert again.git_remote_write is True


def test_降级不继承管理员执行开关():
    admin = make_admin()
    # 管理员角色显式开启代码执行；普通角色默认关闭
    update(admin, {"user_id": admin["id"], "override": {"run_code": True}})
    update(admin, {"role_defaults": {"user": {"run_code": False}}})
    exec_sql("UPDATE users SET is_admin = 0 WHERE id = ?", (admin["id"],))
    demoted = resolve_policy(admin["id"])
    assert demoted.is_admin is False
    assert demoted.run_code is False           # 不能继承管理员角色的 run_code=True
    exec_sql("UPDATE users SET is_admin = 1 WHERE id = ?", (admin["id"],))
    assert resolve_policy(admin["id"]).run_code is True


def test_快照只列出当前角色的个人覆盖():
    admin = make_admin()
    user = make_user()
    update(admin, {"user_id": user["id"], "override": {"run_code": False}})
    mine = [o for o in admin_state(admin)["overrides"] if o["user_id"] == user["id"]]
    assert len(mine) == 1
    assert mine[0]["role"] == "user"
    assert mine[0]["values"] == {"run_code": False}

    # 升管理员：普通角色的覆盖保留在库里，但当前角色不再合并它
    exec_sql("UPDATE users SET is_admin = 1 WHERE id = ?", (user["id"],))
    assert [o for o in admin_state(admin)["overrides"] if o["user_id"] == user["id"]] == []
    update(admin, {"user_id": user["id"], "override": {"git_local": False}})
    mine = [o for o in admin_state(admin)["overrides"] if o["user_id"] == user["id"]]
    assert len(mine) == 1 and mine[0]["role"] == "admin"
    assert mine[0]["values"] == {"git_local": False}

    # 降级：管理员角色的覆盖隐藏，普通角色覆盖重新出现
    exec_sql("UPDATE users SET is_admin = 0 WHERE id = ?", (user["id"],))
    mine = [o for o in admin_state(admin)["overrides"] if o["user_id"] == user["id"]]
    assert len(mine) == 1 and mine[0]["role"] == "user"
    assert mine[0]["values"] == {"run_code": False}

    # 重置只清当前角色覆盖；另一个角色的覆盖保留，升回去还能恢复
    update(admin, {"user_id": user["id"], "override": {}})
    assert [o for o in admin_state(admin)["overrides"] if o["user_id"] == user["id"]] == []
    exec_sql("UPDATE users SET is_admin = 1 WHERE id = ?", (user["id"],))
    mine = [o for o in admin_state(admin)["overrides"] if o["user_id"] == user["id"]]
    assert len(mine) == 1 and mine[0]["role"] == "admin"
    assert mine[0]["values"] == {"git_local": False}


# ---------------- 撤权 / 删除 / 无身份 ----------------

def test_封禁后立即拒绝执行_解封恢复():
    user = make_user()
    assert resolve_policy(user["id"]).run_code is True
    auth.set_ban(user["id"], 0)
    with pytest.raises(PolicyDenied):
        resolve_policy(user["id"])
    auth.clear_ban(user["id"])
    assert resolve_policy(user["id"]).run_code is True


def test_临时封禁到期后自动恢复():
    user = make_user()
    auth.set_ban(user["id"], 1)
    with pytest.raises(PolicyDenied):
        resolve_policy(user["id"])
    exec_sql("UPDATE users SET ban_until = ? WHERE id = ?",
             (time.time() - 1, user["id"]))
    assert resolve_policy(user["id"]).is_admin is False


def test_删除账号后拒绝():
    user = make_user()
    admin = make_admin()
    exec_sql("DELETE FROM users WHERE id = ?", (user["id"],))
    with pytest.raises(PolicyDenied):
        resolve_policy(user["id"])
    exec_sql("DELETE FROM users WHERE id = ?", (admin["id"],))
    with pytest.raises(PolicyDenied):
        execution_policy.admin_get(admin["id"])


def test_排队后撤权_重新解析立即反映():
    admin = make_admin()
    user = make_user()
    queued = resolve_policy(user["id"])
    assert queued.run_code is True
    update(admin, {"user_id": user["id"], "override": {"run_code": False}})
    assert resolve_policy(user["id"]).run_code is False
    auth.set_ban(user["id"], 0)
    with pytest.raises(PolicyDenied):
        resolve_policy(user["id"])


def test_没有有效服务端身份一律拒绝():
    for bad in (None, "", "1", 0, -1, True, 1.5, object()):
        with pytest.raises(PolicyDenied):
            resolve_policy(bad)
    with pytest.raises(PolicyDenied):
        resolve_policy(9999)


def test_解析接口只接受服务端账号编号():
    params = inspect.signature(execution_policy.resolve_policy).parameters
    assert list(params) == ["owner"]
    user = make_user()
    with pytest.raises(TypeError):
        resolve_policy(user["id"], "admin")


def test_策略对象不可变():
    user = make_user()
    p = resolve_policy(user["id"])
    assert isinstance(p.allowed_hosts, tuple)
    with pytest.raises(dataclasses.FrozenInstanceError):
        p.network = "extended"


def test_账号查询异常拒绝(monkeypatch):
    user = make_user()

    def boom(*args, **kwargs):
        raise RuntimeError("db down")

    monkeypatch.setattr(auth, "find_by_id", boom)
    with pytest.raises(PolicyDenied):
        resolve_policy(user["id"])


def test_账号状态查询异常拒绝(monkeypatch):
    user = make_user()

    def boom(*args, **kwargs):
        raise RuntimeError("db down")

    monkeypatch.setattr(auth, "is_banned", boom)
    with pytest.raises(PolicyDenied):
        resolve_policy(user["id"])


def test_策略配置读取异常拒绝(monkeypatch):
    user = make_user()
    row = auth.find_by_id(user["id"])
    monkeypatch.setattr(auth, "find_by_id", lambda uid: row)
    monkeypatch.setattr(auth, "is_banned", lambda user: False)

    def boom():
        raise RuntimeError("db down")

    monkeypatch.setattr(db, "cursor", boom)
    with pytest.raises(PolicyDenied):
        resolve_policy(user["id"])


def test_解析只查当前用户且不再写锁(monkeypatch):
    admin = make_admin()
    user = make_user("first")
    other = make_user("other")
    update(admin, {"user_id": other["id"], "override": {"run_code": False}})
    resolve_policy(user["id"])                 # 先完成建表与默认行

    statements = []
    real_connect = db.connect

    def traced_connect():
        conn = real_connect()
        conn.set_trace_callback(statements.append)
        return conn

    monkeypatch.setattr(db, "connect", traced_connect)
    resolve_policy(user["id"])
    sql = " ".join(statements).lower()
    assert "execution_policy_overrides" in sql
    # trace 回调会把绑定参数展开，按当前 uid / 角色断言真实执行的 SQL
    assert f"where user_id = {user['id']} and role = 'user'" in sql
    for write in ("insert into", "update execution_policy", "delete from", "create table"):
        assert write not in sql


# ---------------- 管理员配置接口 ----------------

def test_默认配置快照():
    admin = make_admin()
    state = admin_state(admin)
    assert set(state) == {
        "network_enabled", "base_hosts", "extended_hosts",
        "role_defaults", "overrides",
    }
    assert state["network_enabled"] is True
    assert state["extended_hosts"] == []
    assert state["base_hosts"] == list(BASE_HOSTS)
    assert state["role_defaults"] == {"user": USER_DEFAULTS, "admin": ADMIN_DEFAULTS}
    assert state["overrides"] == []


def test_配置快照不返回密码():
    admin = make_admin()
    dumped = json.dumps(admin_state(admin), ensure_ascii=False)
    assert "password" not in dumped
    assert "password_hash" not in dumped


def test_管理员配置接口必须真实管理员():
    normal = make_user()
    with pytest.raises(PolicyDenied):
        execution_policy.admin_get(normal["id"])
    with pytest.raises(PolicyDenied):
        execution_policy.admin_update(normal["id"], {"network_enabled": False})
    with pytest.raises(PolicyDenied):
        execution_policy.admin_get(9999)

    admin = make_admin()
    auth.set_ban(admin["id"], 0)
    with pytest.raises(PolicyDenied):
        execution_policy.admin_get(admin["id"])
    with pytest.raises(PolicyDenied):
        execution_policy.admin_update(admin["id"], {"network_enabled": False})
    auth.clear_ban(admin["id"])
    assert admin_state(admin)["network_enabled"] is True


def test_管理员更新后返回最新配置():
    admin = make_admin()
    state = update(admin, {"extended_hosts": ["api.anthropic.com"]})
    assert state["extended_hosts"] == ["api.anthropic.com"]
    assert admin_state(admin) == state


def test_非法配置载荷一律拒绝():
    admin = make_admin()
    user = make_user()
    cases = {
        "未知顶层字段": {"bogus": 1},
        "空载荷": {},
        "开关不是布尔": {"network_enabled": "false"},
        "开关是整数": {"network_enabled": 0},
        "域名不是列表": {"extended_hosts": "example.com"},
        "通配域名": {"extended_hosts": ["*.example.com"]},
        "带协议": {"extended_hosts": ["https://example.com"]},
        "带端口": {"extended_hosts": ["example.com:443"]},
        "IP 地址": {"extended_hosts": ["127.0.0.1"]},
        "单标签": {"extended_hosts": ["localhost"]},
        "尾部点": {"extended_hosts": ["example.com."]},
        "空域名": {"extended_hosts": [""]},
        "角色未知": {"role_defaults": {"guest": {"run_code": False}}},
        "角色默认字段未知": {"role_defaults": {"user": {"host": "x"}}},
        "角色默认空值": {"role_defaults": {"user": {}}},
        "角色默认网络非法": {"role_defaults": {"user": {"network": "extended"}}},
        "角色默认远端写越权": {"role_defaults": {"user": {"git_remote_write": True}}},
        "覆盖缺用户": {"override": {"run_code": False}},
        "覆盖缺内容": {"user_id": user["id"]},
        "用户编号不是整数": {"user_id": "1", "override": {"run_code": False}},
        "用户编号是布尔": {"user_id": True, "override": {"run_code": False}},
        "目标用户不存在": {"user_id": 9999, "override": {"run_code": False}},
        "覆盖网络越权": {"user_id": user["id"], "override": {"network": "extended"}},
        "覆盖远端写越权": {"user_id": user["id"], "override": {"git_remote_write": True}},
        "覆盖字段未知": {"user_id": user["id"], "override": {"host": "github.com"}},
    }
    for label, payload in cases.items():
        with pytest.raises(ValueError):
            update(admin, payload)
        assert admin_state(admin)["network_enabled"] is True, label


def test_配置更新要么整体生效要么整体不生效():
    admin = make_admin()
    user = make_user()
    before = admin_state(admin)
    with pytest.raises(ValueError):
        update(admin, {
            "network_enabled": False,
            "user_id": user["id"],
            "override": {"network": "extended"},
        })
    assert admin_state(admin) == before

    changed = update(admin, {
        "network_enabled": False,
        "user_id": user["id"],
        "override": {"run_code": False},
    })
    assert changed["network_enabled"] is False
    assert len(changed["overrides"]) == 1
    assert changed["overrides"][0]["user_id"] == user["id"]
    assert changed["overrides"][0]["values"] == {"run_code": False}
    p = resolve_policy(user["id"])
    assert p.network == "off"
    assert p.run_code is False


CORRUPTION_CASES = [
    ("UPDATE execution_policy_global SET network_enabled = 2 WHERE id = 1", "both"),
    ("UPDATE execution_policy_global SET extended_hosts = 'not-json' WHERE id = 1", "both"),
    ("UPDATE execution_policy_global SET extended_hosts = '[\"bad host\"]' WHERE id = 1", "both"),
    ("UPDATE execution_policy_roles SET network = 'extended' WHERE role = 'user'", "user"),
    ("UPDATE execution_policy_roles SET git_remote_write = 1 WHERE role = 'user'", "user"),
    ("UPDATE execution_policy_overrides SET run_code = 9 WHERE role = 'user'", "user"),
    ("UPDATE execution_policy_overrides SET network = 'bogus' WHERE role = 'user'", "user"),
    ("UPDATE execution_policy_overrides SET run_code = 9 WHERE role = 'admin'", "admin"),
]


@pytest.mark.parametrize("sql,affected", CORRUPTION_CASES)
def test_配置损坏时拒绝执行(sql, affected):
    admin = make_admin()
    user = make_user()
    update(admin, {"user_id": user["id"], "override": {"run_code": False}})
    update(admin, {"user_id": admin["id"], "override": {"run_code": False}})
    exec_sql(sql)
    if affected in ("both", "user"):
        with pytest.raises(PolicyDenied):
            resolve_policy(user["id"])
    else:
        assert resolve_policy(user["id"]).run_code is False
    if affected in ("both", "admin"):
        with pytest.raises(PolicyDenied):
            resolve_policy(admin["id"])
    else:
        assert resolve_policy(admin["id"]).run_code is False
    # 管理员快照会看到全部当前角色配置，任何一处损坏都不返回
    with pytest.raises(PolicyDenied):
        execution_policy.admin_get(admin["id"])
