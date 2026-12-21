"""执行访问：受控联网上下文（network_step）与 Python / Node 联网入口的单元验收。

口径来自 ``docs/superpowers/specs/2026-12-20-execution.md`` 与 task-40：
- 运行器 / 绘图在真正执行前必须实时查库（``resolve_policy``），``run_code`` 不允许就拒绝；
- ``network_step`` 是唯一受控联网入口：内部按任务建 ``EgressSession``，每个 CONNECT 都
  实时重新查库（撤权 / 封禁 / 降级立刻失效），网络关闭直接拒绝，不偷偷直连；
- 返回的 ``wrapped_argv`` 只做固定包装：``/usr/bin/env <CA 变量> /usr/bin/python3 -I
  /opt/egress_bridge.py <原 argv>``，且不得改动传入的 argv / ro_entries；
- ``purpose='git'`` 还要单独验证 ``git_local``；
- Python 审计钩子只在新入口受控放行 urllib 与连到 127.0.0.1:18080，其它 socket 一律拒绝；
  Node 静态扫描只在联网时放行 http/https 客户端，child_process / net 等继续拦。

这里用真实临时库（auth / execution_policy），不 mock 账号库；宿主侧 ``EgressSession``
用测试替身只为验证接口契约，真实隔离联网另有 test_execution.py 的 systemd 集成用例。

主会话代跑：``pytest -q tests/test_execution_access.py``。
"""
import os
import subprocess
import sys
import types

import pytest

from deck import auth, db, egress, execution_access, execution_policy
from deck.tools import _codescan, _pyguard

CA_MARK = "ssl-cert.pem"
TEST_UID = 200123   # proot / 开发机默认 uid=0，测试模拟隔离任务用的非零 UID


# ---------------- 真实临时库 / 账号 ----------------


@pytest.fixture(autouse=True)
def fresh_db(tmp_path, monkeypatch):
    monkeypatch.setattr(db, "DB_PATH", str(tmp_path / "access.db"))
    monkeypatch.setattr(db, "_ready", False)
    monkeypatch.setattr(auth, "hash_password", lambda password: "test$" + password)
    monkeypatch.setattr(execution_policy, "_initialized", set())
    db.init()
    yield
    monkeypatch.setattr(db, "_ready", False)


def make_user(name="someone", is_admin=False):
    user, err = auth.create_user(name, "password123", is_admin=is_admin)
    assert not err, err
    return user


@pytest.fixture
def accounts():
    return {"admin": make_user("accessadmin", is_admin=True), "alice": make_user("alice")}


def update(admin, payload):
    return execution_policy.admin_update(admin["id"], payload)


def set_network(admin, mode):
    update(admin, {"role_defaults": {"user": {"network": mode}}})


def override(admin, user, **values):
    update(admin, {"user_id": user["id"], "override": values})


# ---------------- 宿主侧 EgressSession 替身 ----------------


class FakeSession:
    """只验证 network_step 的接线；真实 socket / 策略刷新由 egress 自己的用例覆盖。"""

    last = None

    def __init__(self, socket_path, uid, provider, **kwargs):
        self.socket_path = os.fspath(socket_path)
        self.uid = uid
        self.provider = provider
        self.kwargs = kwargs
        self.entered = False
        self.exited = False
        FakeSession.last = self

    def __enter__(self):
        self.entered = True
        return self

    def __exit__(self, exc_type, exc, tb):
        self.exited = True
        return False


@pytest.fixture
def fake_egress(tmp_path, monkeypatch):
    monkeypatch.setattr(egress, "EgressSession", FakeSession)
    ca = tmp_path / CA_MARK
    ca.write_text("test-ca", encoding="utf-8")
    monkeypatch.setattr(execution_access, "CA_BUNDLE", str(ca))
    yield ca
    FakeSession.last = None


def staging(tmp_path):
    path = tmp_path / "task"
    path.mkdir(exist_ok=True)
    root = path / "root"
    root.mkdir(exist_ok=True)
    return types.SimpleNamespace(path=str(path), root=str(root), uid=TEST_UID)


def step(accounts, staging_obj, argv=None, ro_entries=None, purpose="run_code"):
    return execution_access.network_step(
        staging_obj,
        accounts["alice"]["id"],
        argv if argv is not None else ["python3", "-I", "/work/main.py"],
        ro_entries if ro_entries is not None else ["/usr"],
        purpose=purpose,
    )


# ---------------- 身份 / 策略前置校验 ----------------


@pytest.mark.parametrize("bad", [None, 0, -1, True, "1001", 1.5])
def test_network_step_rejects_bad_owner(accounts, fake_egress, staging_obj_factory, bad):
    with pytest.raises(execution_access.AccessDenied):
        with execution_access.network_step(
            staging_obj_factory, bad, ["true"], ["/usr"]
        ):
            pytest.fail("身份不合法时不能进入联网步骤")
    assert FakeSession.last is None, "身份不合法时不得建立出口会话"


@pytest.mark.parametrize("bad", [None, 0, -1, True, "1001"])
def test_require_run_code_rejects_bad_owner(accounts, bad):
    with pytest.raises(execution_access.AccessDenied):
        execution_access.require_run_code(bad)


def test_network_step_denied_when_run_code_revoked(accounts, fake_egress, tmp_path):
    set_network(accounts["admin"], "basic")
    override(accounts["admin"], accounts["alice"], run_code=False)
    with pytest.raises(execution_access.AccessDenied):
        with step(accounts, staging(tmp_path)):
            pytest.fail("run_code 已撤销，不能进入联网步骤")
    assert FakeSession.last is None


def test_network_step_denied_when_network_off(accounts, fake_egress, tmp_path):
    set_network(accounts["admin"], "off")
    with pytest.raises(execution_access.AccessDenied):
        with step(accounts, staging(tmp_path)):
            pytest.fail("网络已关闭，不能进入联网步骤")
    assert FakeSession.last is None


def test_network_step_git_requires_git_local(accounts, fake_egress, tmp_path):
    set_network(accounts["admin"], "basic")
    override(accounts["admin"], accounts["alice"], git_local=False)
    with pytest.raises(execution_access.AccessDenied):
        with step(accounts, staging(tmp_path), purpose="git"):
            pytest.fail("git_local 未授权，不能进入 git 联网步骤")

    override(accounts["admin"], accounts["alice"], git_local=True)
    with step(accounts, staging(tmp_path), purpose="git"):
        pass
    assert FakeSession.last is not None and FakeSession.last.entered


def test_network_step_git_does_not_require_run_code(accounts, fake_egress, tmp_path):
    """Git 不是 run_code：只要 git_local 与网络授权，run_code=false 不阻塞 Git。"""
    set_network(accounts["admin"], "basic")
    override(accounts["admin"], accounts["alice"], run_code=False)
    with step(accounts, staging(tmp_path), purpose="git"):
        provider = FakeSession.last.provider
        assert provider().git_local is True
    assert FakeSession.last.entered and FakeSession.last.exited


def test_network_step_rejects_unknown_purpose(accounts, fake_egress, tmp_path):
    with pytest.raises(execution_access.AccessDenied):
        with step(accounts, staging(tmp_path), purpose="shell"):
            pass


# ---------------- 包装 argv / 只读绑定 ----------------


def test_network_step_wraps_argv_and_keeps_inputs_untouched(accounts, fake_egress, tmp_path):
    set_network(accounts["admin"], "basic")
    argv = ("/usr/bin/python3", "-I", "-X", "utf8", "/work/main.py", "--flag")
    ro_entries = ["/usr", "/opt/skill"]
    ro_before = list(ro_entries)
    argv_before = tuple(argv)

    with step(accounts, staging(tmp_path), argv=argv, ro_entries=ro_entries) as got:
        wrapped, augmented = got
        assert wrapped[:3] == [
            f"SSL_CERT_FILE={execution_access.CA_BUNDLE}",
            f"GIT_SSL_CAINFO={execution_access.CA_BUNDLE}",
            f"NODE_EXTRA_CA_CERTS={execution_access.CA_BUNDLE}",
        ]
        # Node 22.23+ 靠这个环境变量让 fetch / https 读取 HTTPS_PROXY
        assert wrapped[3] == "NODE_USE_ENV_PROXY=1"
        assert wrapped[4] == execution_access.PYTHON
        assert wrapped[5] == "-I"
        assert wrapped[6] == execution_access.EGRESS_BRIDGE_MOUNT
        assert wrapped[7:] == list(argv)
        assert augmented[: len(ro_before)] == ro_before
        dests = [
            entry.rsplit(":", 1)[1] if ":" in entry else entry
            for entry in augmented[len(ro_before):]
        ]
        assert execution_access.EGRESS_BRIDGE_MOUNT in dests
        assert execution_access.EGRESS_SOCKET_MOUNT in dests
        assert any(dest == os.fspath(fake_egress) for dest in dests), (
            "公网 CA 必须只读挂进隔离环境"
        )
        # 内部 socket 在任务盘里，0600 + chown 由 EgressSession 负责
        assert FakeSession.last.socket_path == os.path.join(
            os.fspath(staging(tmp_path).path), execution_access.EGRESS_SOCKET_NAME
        )
        assert FakeSession.last.uid == TEST_UID

    # 原列表 / 原元组一个都不能被改
    assert ro_entries == ro_before
    assert argv == argv_before
    assert FakeSession.last.exited is True


def test_network_step_provider_rechecks_every_call(accounts, fake_egress, tmp_path):
    set_network(accounts["admin"], "basic")
    with step(accounts, staging(tmp_path)):
        provider = FakeSession.last.provider
        policy = provider()
        assert policy.owner == accounts["alice"]["id"]
        assert policy.network == "basic"

        # 运行中封禁：下一次策略查询必须拒绝，已建立的连接据此断开
        auth.set_ban(accounts["alice"]["id"], minutes=10)
        with pytest.raises(egress.EgressDenied):
            provider()

        auth.clear_ban(accounts["alice"]["id"])
        # 解封后恢复
        assert provider().owner == accounts["alice"]["id"]


def test_network_step_provider_rechecks_run_code_and_role(accounts, fake_egress, tmp_path):
    set_network(accounts["admin"], "basic")
    with step(accounts, staging(tmp_path)):
        provider = FakeSession.last.provider
        assert provider().run_code is True
        override(accounts["admin"], accounts["alice"], run_code=False)
        with pytest.raises(egress.EgressDenied):
            provider()

        override(accounts["admin"], accounts["alice"], run_code=True)
        set_network(accounts["admin"], "off")
        with pytest.raises(egress.EgressDenied):
            provider()


def test_network_step_git_provider_checks_local_git(accounts, fake_egress, tmp_path):
    set_network(accounts["admin"], "basic")
    with step(accounts, staging(tmp_path), purpose="git"):
        provider = FakeSession.last.provider
        assert provider().git_local is True
        # provider 不因 run_code 撤权而拒绝 Git，但 git_local 撤销要拒绝
        override(accounts["admin"], accounts["alice"], run_code=False)
        assert provider().owner == accounts["alice"]["id"]
        override(accounts["admin"], accounts["alice"], git_local=False)
        with pytest.raises(egress.EgressDenied):
            provider()


# ---------------- Python 审计钩子：只放行回环代理 ----------------


GUARD = _pyguard.__file__


def run_guarded(workspace, code, extra_env=None):
    script = workspace / "net_case.py"
    script.write_text(code, encoding="utf-8")
    env = dict(os.environ)
    for key in ("HTTPS_PROXY", "https_proxy"):
        env.pop(key, None)
    env.update(extra_env or {})
    return subprocess.run(
        [sys.executable, GUARD, str(workspace), str(script)],
        capture_output=True, text=True, timeout=60, cwd=str(workspace), env=env,
    )


def test_pyguard_network_mode_allows_loopback_proxy_only(tmp_path):
    code = (
        "import socket\n"
        "s = socket.socket()\n"
        "s.settimeout(1)\n"
        "try:\n"
        "    s.connect(('127.0.0.1', 18080))\n"
        "except OSError:\n"
        "    pass\n"
        "print('loopback-allowed')\n"
    )
    result = run_guarded(
        tmp_path, code, {"HTTPS_PROXY": "http://127.0.0.1:18080"}
    )
    assert result.returncode == 0, result.stderr
    assert "loopback-allowed" in result.stdout
    assert "安全拦截" not in result.stderr


def test_pyguard_network_mode_still_denies_direct_connection(tmp_path):
    code = (
        "import socket\n"
        "s = socket.socket()\n"
        "s.connect(('1.1.1.1', 443))\n"
    )
    result = run_guarded(
        tmp_path, code, {"HTTPS_PROXY": "http://127.0.0.1:18080"}
    )
    assert result.returncode != 0
    assert "安全拦截" in result.stderr


def test_pyguard_network_mode_denies_arbitrary_socket(tmp_path):
    code = "import socket\nsocket.socket().bind(('127.0.0.1', 0))\n"
    result = run_guarded(
        tmp_path, code, {"HTTPS_PROXY": "http://127.0.0.1:18080"}
    )
    assert result.returncode != 0
    assert "安全拦截" in result.stderr


def test_pyguard_offline_denies_loopback_proxy(tmp_path):
    code = (
        "import socket\n"
        "s = socket.socket()\n"
        "s.connect(('127.0.0.1', 18080))\n"
    )
    result = run_guarded(tmp_path, code)
    assert result.returncode != 0
    assert "安全拦截" in result.stderr


def test_pyguard_blocked_import_actually_raises(tmp_path):
    """修复 import 分支里 raise ImportError 不可达：ctypes 这类模块必须真的被拦。"""
    result = run_guarded(tmp_path, "import ctypes\n")
    assert result.returncode != 0
    assert "安全拦截" in result.stderr


# ---------------- Node 静态扫描：联网只放行 HTTPS 客户端 ----------------


def check_js(tmp_path, text, network=False):
    path = tmp_path / "case.js"
    path.write_text(text, encoding="utf-8")
    return _codescan.check(str(path), ".js", network=network)


def test_codescan_allows_https_only_when_network(tmp_path):
    code = 'const https = require("https");\nhttps.get("https://pypi.org/");\n'
    assert "安全拦截" in check_js(tmp_path, code)
    assert check_js(tmp_path, code, network=True) == ""


def test_codescan_network_does_not_release_child_process(tmp_path):
    for module in ("child_process", "net", "dgram", "tls"):
        code = f'const m = require("{module}");\n'
        blocked = check_js(tmp_path, code, network=True)
        assert "安全拦截" in blocked, f"联网模式误放了危险模块 {module}"


def test_codescan_network_does_not_relax_native_languages(tmp_path):
    c_path = tmp_path / "net.c"
    c_path.write_text("#include <sys/socket.h>\nint main(){return 0;}\n", encoding="utf-8")
    assert "安全拦截" in _codescan.check(str(c_path), ".c", network=True)


def test_codescan_default_still_blocks_https(tmp_path):
    code = 'const https = require("https");\n'
    assert "安全拦截" in check_js(tmp_path, code, network=False)


# ---------------- fixture 小工具 ----------------


@pytest.fixture
def staging_obj_factory(tmp_path):
    path = tmp_path / "task"
    path.mkdir()
    root = path / "root"
    root.mkdir()
    return types.SimpleNamespace(path=str(path), root=str(root), uid=TEST_UID)
