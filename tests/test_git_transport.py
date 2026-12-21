"""隔离 Git 远端步骤与宿主中继的接线（``deck/git_transport.py``）红测试。

先落盘、由主会话代跑。验收 team task-49「连接隔离 Git 和服务端中继」：

- 唯一公开入口 ``broker_step(staging, owner, ro_entries, step, remote, kind, branch,
  *, approved_update=None)`` 只做三件事：校验固定 kind / branch / 远端与审批，把
  ``/usr/bin/python3 -I /opt/egress_bridge.py`` 回环桥和任务专属 ``GitBroker`` 接起来，
  **直接返回**执行层 ``step(argv, augmented_ro)`` 的结果；
- 沙箱内 Git 只认 ``http://127.0.0.1:18080/repo.git``（``git_broker.LOCAL_URL``）；
  argv 必须经 ``egress_bridge.py``（不改它）回环透传，且只有本轮 ``GitBroker`` 一个
  出口，不建普通代理、不开网络命名空间、不回落直连；
- ``execution._prepare_binds`` 在 ``staging.root`` 里把 ``staging.path`` 下的短 Unix
  socket 挂到桥的固定位置 ``/run/taffy-egress.sock``，只读条目 = 原有条目 + 桥 + socket；
- ``kind`` 只允许 ``lookup`` / ``fetch`` / ``push``：lookup 固定
  ``ls-remote --refs <本地 URL> refs/heads/<branch>``，fetch 只取该远端分支到
  ``FETCH_HEAD``（不递归、不跟标签），push 只在 ``approved_update=(old_oid, new_oid,
  branch)`` 存在且与参数一致时允许固定非强推 ``new_oid:refs/heads/<branch>``；
  lookup / fetch 走 ``git-upload-pack``，push 走 ``git-receive-pack``；
- 环境固定：``env -u HTTPS_PROXY -u https_proxy ... GIT_ALLOW_PROTOCOL=http``，
  ``http.version=HTTP/1.1``、足够的 ``http.postBuffer``、git protocol v0、禁止重定向、
  无外部凭据 / 助手、禁止隐式子模块与 hooks。

测试全部是纯模拟调用：用测试替身记录 ``GitBroker`` 构造参数与上下文、``step`` 的
argv / 只读挂载，不建真实 socket、不联网、不执行任何 Git，也不读写真实凭据。
"""

import inspect
import os
import types

import pytest

from deck import egress_bridge, git_transport

OWNER = 7
TEST_UID = 200123
REMOTE = "https://github.com/alice/demo.git"
LOCAL_URL = "http://127.0.0.1:18080/repo.git"
OLD = "1" * 40
NEW = "2" * 40
ZERO = "0" * 40
BRANCH = "main"
DEFAULT_RESULT = (0, b"", False, False, False)
PROXY_NAMES = {"HTTPS_PROXY", "https_proxy", "HTTP_PROXY", "http_proxy", "ALL_PROXY", "all_proxy"}
FORBIDDEN_PUSH_FLAGS = {
    "--force", "-f", "--force-with-lease", "--mirror", "--tags", "--all", "--delete",
}


# ------------------------------------------------------------------ 测试替身


class FakeBroker:
    """只验证接线：记录构造参数，``__enter__`` / ``__exit__`` 行为可观察。"""

    instances = []

    def __init__(self, socket_path, uid, owner, remote, *, service="git-upload-pack",
                 approved_update=None, approved_read=False, **kwargs):
        self.socket_path = os.fspath(socket_path)
        self.uid = uid
        self.owner = owner
        self.remote = remote
        self.service = service
        self.approved_update = approved_update
        self.approved_read = approved_read
        self.kwargs = kwargs
        self.entered = False
        self.exited = False
        FakeBroker.instances.append(self)

    def __enter__(self):
        self.entered = True
        return self

    def __exit__(self, exc_type, exc, tb):
        self.exited = True
        return False


@pytest.fixture
def harness(tmp_path, monkeypatch):
    FakeBroker.instances = []
    task = tmp_path / "task"
    task.mkdir()
    root = task / "root"
    root.mkdir()
    bridge = tmp_path / "egress_bridge.py"
    bridge.write_text("# 合成回环桥（测试替身，不执行）\n", encoding="utf-8")
    prepared = []

    def fake_prepare(root_arg, specs):
        prepared.append((os.fspath(root_arg), list(specs)))
        return ["/fake-mount/one", "/fake-mount/two"]

    monkeypatch.setattr(git_transport, "_bridge_source", lambda: os.fspath(bridge))
    # 实现里用 ``git_broker.GitBroker``；替身必须 patch 同一路径。
    monkeypatch.setattr(git_transport.git_broker, "GitBroker", FakeBroker)
    monkeypatch.setattr(git_transport.execution, "_prepare_binds", fake_prepare)
    return types.SimpleNamespace(
        staging=types.SimpleNamespace(path=os.fspath(task), root=os.fspath(root),
                                      uid=TEST_UID),
        bridge=os.fspath(bridge),
        prepared=prepared,
    )


def make_step(result=DEFAULT_RESULT):
    calls = []

    def step(argv, ro_entries):
        calls.append((tuple(argv), tuple(ro_entries)))
        if isinstance(result, BaseException):
            raise result
        return result

    return step, calls


def run(harness, *, kind="lookup", branch=BRANCH, remote=REMOTE, approved_update=None,
        ro_entries=("/usr", "/opt/taffy-skills"), result=DEFAULT_RESULT, owner=OWNER,
        step=None):
    if step is None:
        step, calls = make_step(result)
    else:
        calls = []
    got = git_transport.broker_step(
        harness.staging,
        owner,
        None if ro_entries is None else list(ro_entries),
        step,
        remote,
        kind,
        branch,
        approved_update=approved_update,
    )
    return got, calls


# ------------------------------------------------------------------ argv 解析


def split_wrapped(argv):
    """拆 ``python3 -I 桥 env -u ... 赋值... git ...``，返回 (解绑变量, 赋值, git argv)。"""
    assert list(argv[:4]) == [
        git_transport.PYTHON, "-I", git_transport.BRIDGE_MOUNT, git_transport.ENV_BINARY,
    ]
    index = 4
    unsets = []
    while index < len(argv) and argv[index] == "-u":
        unsets.append(argv[index + 1])
        index += 2
    assignments = {}
    while index < len(argv) and argv[index] != git_transport.GIT_BINARY:
        name, sep, value = argv[index].partition("=")
        assert sep and name, argv[index]
        assignments[name] = value
        index += 1
    assert index < len(argv) and argv[index] == git_transport.GIT_BINARY, argv
    return unsets, assignments, list(argv[index:])


def config_pairs(assignments):
    count = int(assignments["GIT_CONFIG_COUNT"])
    pairs = {}
    for index in range(count):
        key_name = "GIT_CONFIG_KEY_%d" % index
        value_name = "GIT_CONFIG_VALUE_%d" % index
        assert key_name in assignments and value_name in assignments, index
        key = assignments[key_name]
        assert key not in pairs, "重复的固定配置：%s" % key
        pairs[key] = assignments[value_name]
    keys = [name for name in assignments if name.startswith("GIT_CONFIG_KEY_")]
    assert len(keys) == count
    return pairs


# ------------------------------------------------------------------ 固定口径


def test_fixed_local_url_matches_bridge_contract():
    """沙箱内只允许固定回环 URL，且与 egress_bridge.py 的监听 / 上游路径一致。"""
    assert git_transport.LOCAL_URL == LOCAL_URL
    assert git_transport.EGRESS_SOCKET_MOUNT == "/run/taffy-egress.sock"
    assert egress_bridge.UPSTREAM_PATH == git_transport.EGRESS_SOCKET_MOUNT
    assert egress_bridge.LISTEN_HOST == "127.0.0.1"
    assert egress_bridge.LISTEN_PORT == 18080
    assert git_transport.GIT_BINARY == "/usr/bin/git"
    assert git_transport.PYTHON == "/usr/bin/python3"
    assert git_transport.BRIDGE_MOUNT == "/opt/egress_bridge.py"
    # 桥会注入 HTTPS_PROXY；本模块必须显式解绑它们，避免 Git 走普通代理。
    bridge_env = egress_bridge.child_env({})
    assert bridge_env["HTTPS_PROXY"] == "http://127.0.0.1:18080"
    assert bridge_env["https_proxy"] == "http://127.0.0.1:18080"


# ------------------------------------------------------------------ 只读步骤


def test_lookup_wraps_bridge_and_returns_step_result_verbatim(harness):
    result = (0, b"refs/heads/main\n", False, False, False)
    got, calls = run(harness, result=result)
    assert got is result
    assert len(calls) == 1
    argv, ro_entries = calls[0]

    _unsets, _assignments, tail = split_wrapped(argv)
    assert tail == [
        git_transport.GIT_BINARY,
        "--no-pager",
        "--literal-pathspecs",
        "ls-remote",
        "--refs",
        LOCAL_URL,
        "refs/heads/main",
    ]
    assert ro_entries == ("/usr", "/opt/taffy-skills", "/fake-mount/one", "/fake-mount/two")

    broker = FakeBroker.instances[-1]
    assert broker.entered and broker.exited
    assert broker.owner == OWNER
    assert broker.uid == TEST_UID
    assert broker.remote == REMOTE
    assert broker.service == "git-upload-pack"
    assert broker.approved_update is None
    assert broker.approved_read is False
    assert "credential_dir" not in broker.kwargs, "lookup 一律匿名，不得传宿主凭据目录"
    assert broker.socket_path == os.path.join(harness.staging.path, "git.sock")


@pytest.mark.parametrize("kind,expected_read", [("lookup", False), ("fetch", True)])
def test_readonly_kinds_use_upload_pack_with_read_approval(harness, kind, expected_read):
    _got, calls = run(harness, kind=kind)
    assert calls
    broker = FakeBroker.instances[-1]
    assert broker.service == "git-upload-pack"
    assert broker.approved_update is None
    assert broker.approved_read is expected_read
    assert "credential_dir" not in broker.kwargs


def test_fetch_only_fetches_one_remote_branch_into_fetch_head(harness):
    _got, calls = run(harness, kind="fetch", branch="feature/telemetry")
    tail = split_wrapped(calls[0][0])[2]
    assert tail == [
        git_transport.GIT_BINARY,
        "--no-pager",
        "--literal-pathspecs",
        "fetch",
        "--no-tags",
        "--no-recurse-submodules",
        LOCAL_URL,
        "refs/heads/feature/telemetry",
    ]
    refspec = tail[-1]
    # 没有 <src>:<dst> 映射，也不会更新远端跟踪分支：git 只写 FETCH_HEAD。
    assert ":" not in refspec
    assert set(tail).isdisjoint({"--tags", "--recurse-submodules", "clone", "pull"})


# ------------------------------------------------------------------ 推送


def test_push_requires_matching_approval_and_uses_receive_pack(harness):
    approved = (OLD, NEW, "release/1.0")
    _got, calls = run(harness, kind="push", branch="release/1.0",
                      approved_update=approved)
    tail = split_wrapped(calls[0][0])[2]
    assert tail == [
        git_transport.GIT_BINARY,
        "--no-pager",
        "--literal-pathspecs",
        "push",
        "--no-verify",
        "--recurse-submodules=no",
        LOCAL_URL,
        NEW + ":refs/heads/release/1.0",
    ]
    broker = FakeBroker.instances[-1]
    assert broker.service == "git-receive-pack"
    assert broker.approved_update == approved
    # 写审批走 approved_update；读取授权不在这里放宽。
    assert broker.approved_read is False
    assert "credential_dir" not in broker.kwargs


def test_push_argv_is_fixed_non_force_single_ref(harness):
    _got, calls = run(harness, kind="push", approved_update=(OLD, NEW, BRANCH))
    tail = split_wrapped(calls[0][0])[2]
    refspec = tail[-1]
    assert refspec == NEW + ":refs/heads/" + BRANCH
    assert not refspec.startswith("+")
    assert FORBIDDEN_PUSH_FLAGS.isdisjoint(tail)
    assert tail.count(LOCAL_URL) == 1
    assert [token for token in tail if "://" in token] == [LOCAL_URL]


def test_push_zero_old_oid_allowed_for_branch_creation(harness):
    approved = (ZERO, NEW, BRANCH)
    run(harness, kind="push", approved_update=approved)
    assert FakeBroker.instances[-1].approved_update == approved


# ------------------------------------------------------------------ 输入校验


@pytest.mark.parametrize("kind", ["clone", "status", "pull", "remote", "ls-remote",
                                  "", "Push", None, 1])
def test_only_lookup_fetch_push_are_allowed(harness, kind):
    with pytest.raises(git_transport.GitTransportError):
        run(harness, kind=kind)
    assert FakeBroker.instances == []


@pytest.mark.parametrize("branch", [
    "", " main", "main ", "HEAD", "head", "refs/heads/main", "refs/tags/v1",
    "a..b", "a@{1}", "-main", "/main", "main/", "a//b", "a/.hidden", "main.lock",
    "main\x00x", None, 1,
])
def test_illegal_branch_is_rejected_before_any_broker(harness, branch):
    step, calls = make_step()
    with pytest.raises(git_transport.GitTransportError):
        git_transport.broker_step(
            harness.staging, OWNER, ["/usr"], step, REMOTE, "lookup", branch)
    assert FakeBroker.instances == []
    assert calls == []


@pytest.mark.parametrize("branch", ["main", "feature/telemetry", "release-1.0",
                                    "a.b_c-d", "user/2026.12"])
def test_good_branch_names_accepted(harness, branch):
    _got, calls = run(harness, branch=branch)
    assert calls


@pytest.mark.parametrize("remote", [
    "",
    "http://github.com/alice/demo.git",
    "ssh://github.com/alice/demo.git",
    "git@github.com:alice/demo.git",
    "https://gitlab.com/alice/demo.git",
    "https://examples.com/alice/demo.git",
    "https://user@github.com/alice/demo.git",
    "https://github.com/alice/demo.git?x=1",
    "https://github.com/alice",
    "https://github.com/alice/demo/extra.git",
    None,
])
def test_bad_remote_is_rejected(harness, remote):
    with pytest.raises(git_transport.GitTransportError):
        run(harness, remote=remote)
    assert FakeBroker.instances == []


def test_remote_is_canonicalised_for_broker(harness):
    _got, calls = run(harness, remote="https://gitee.com/team/demo")
    assert FakeBroker.instances[-1].remote == "https://gitee.com/team/demo.git"
    # Git 侧仍只听固定本地 URL，远端 https 地址永远不进 argv。
    tail = split_wrapped(calls[0][0])[2]
    assert "gitee.com" not in " ".join(tail)


@pytest.mark.parametrize("approved_update", [
    None,
    (OLD, NEW),
    (OLD, NEW, BRANCH, "extra"),
    [OLD, NEW, BRANCH],
    (OLD, ZERO, BRANCH),
    (OLD, "A" * 40, BRANCH),
    ("1" * 39, NEW, BRANCH),
    (OLD, "xyz", BRANCH),
    (OLD, NEW, "refs/heads/main"),
    (OLD, NEW, "HEAD"),
    (OLD, NEW, "dev"),
])
def test_bad_or_mismatched_approval_is_rejected(harness, approved_update):
    with pytest.raises(git_transport.GitTransportError):
        run(harness, kind="push", approved_update=approved_update)
    assert FakeBroker.instances == []


def test_approval_is_rejected_for_readonly_kinds(harness):
    with pytest.raises(git_transport.GitTransportError):
        run(harness, kind="lookup", approved_update=(OLD, NEW, BRANCH))
    with pytest.raises(git_transport.GitTransportError):
        run(harness, kind="fetch", approved_update=(OLD, NEW, BRANCH))
    assert FakeBroker.instances == []


@pytest.mark.parametrize("owner", [None, 0, -1, True, "7", 1.5, 2 ** 40])
def test_owner_must_be_server_positive_int(harness, owner):
    with pytest.raises(git_transport.GitTransportError):
        run(harness, owner=owner)
    assert FakeBroker.instances == []


@pytest.mark.parametrize("staging", [
    types.SimpleNamespace(),
    types.SimpleNamespace(path="/tmp/task", root="/tmp/task/root"),
    types.SimpleNamespace(path="/tmp/task", root="/tmp/task/root", uid=0),
    types.SimpleNamespace(path="/tmp/task", root="/tmp/task/root", uid=True),
])
def test_staging_must_be_task_staging(harness, staging):
    with pytest.raises(git_transport.GitTransportError):
        git_transport.broker_step(staging, OWNER, ["/usr"], lambda *args: None,
                                  REMOTE, "lookup", BRANCH)
    assert FakeBroker.instances == []


@pytest.mark.parametrize("step", [None, "git", 3])
def test_step_must_be_callable(harness, step):
    with pytest.raises(git_transport.GitTransportError):
        git_transport.broker_step(harness.staging, OWNER, ["/usr"], step, REMOTE,
                                  "lookup", BRANCH)
    assert FakeBroker.instances == []


# ------------------------------------------------------------ 固定环境 / 协议


def test_env_is_fixed_and_locked_down(harness):
    _got, calls = run(harness)
    unsets, assignments, _tail = split_wrapped(calls[0][0])
    assert PROXY_NAMES <= set(unsets)
    assert not (PROXY_NAMES & set(assignments))

    assert assignments["GIT_ALLOW_PROTOCOL"] == "http"
    assert assignments["GIT_TERMINAL_PROMPT"] == "0"
    assert assignments["GIT_ASKPASS"] == "/bin/false"
    assert assignments["SSH_ASKPASS"] == "/bin/false"
    assert assignments["GIT_SSH_COMMAND"] == "/bin/false"
    assert assignments["GIT_CONFIG_GLOBAL"] == "/dev/null"
    assert assignments["GIT_CONFIG_NOSYSTEM"] == "1"

    config = config_pairs(assignments)
    assert config["protocol.version"] == "0"
    assert config["http.version"] == "HTTP/1.1"
    assert int(config["http.postBuffer"]) >= 1024 * 1024
    assert config["http.followRedirects"] == "false"
    assert config["protocol.allow"] == "never"
    assert config["protocol.http.allow"] == "always"
    assert config["credential.helper"] == ""
    assert config["core.hooksPath"] == "/dev/null"
    assert config["submodule.recurse"] == "false"
    assert config["fetch.recurseSubmodules"] == "false"


def test_env_config_indices_are_consistent(harness):
    _got, calls = run(harness)
    _unsets, assignments, _tail = split_wrapped(calls[0][0])
    config = config_pairs(assignments)  # 内部断言索引连续、无重复、无缺失
    assert int(assignments["GIT_CONFIG_COUNT"]) == len(config) > 0


def test_proxy_variables_are_unset_not_assigned(harness):
    _got, calls = run(harness)
    unsets, assignments, _tail = split_wrapped(calls[0][0])
    assert list(unsets[:2]) == ["HTTPS_PROXY", "https_proxy"]
    assert "http://127.0.0.1:18080" not in " ".join(assignments.values())


def test_mounts_are_only_bridge_and_dedicated_socket(harness):
    ro_entries = ["/usr", "/opt/taffy-skills"]
    before = list(ro_entries)
    got, calls = run(harness, ro_entries=ro_entries)
    assert got == DEFAULT_RESULT
    # 调用方列表不被修改，augmented 是原列表副本 + 新增只读挂载。
    assert ro_entries == before
    assert calls[0][1][: len(before)] == tuple(before)

    root_arg, specs = harness.prepared[-1]
    assert root_arg == harness.staging.root
    socket_path = os.path.join(harness.staging.path, "git.sock")
    assert specs == [
        (harness.bridge, "/opt/egress_bridge.py"),
        (socket_path, "/run/taffy-egress.sock"),
    ]
    assert "/etc/ssl/certs/ca-certificates.crt" not in str(specs)

    assert len(os.fsencode(socket_path)) < 108
    assert os.path.dirname(socket_path) == harness.staging.path


def test_ro_entries_none_is_allowed(harness):
    got, calls = run(harness, ro_entries=None)
    assert got == DEFAULT_RESULT
    assert calls[0][1] == ("/fake-mount/one", "/fake-mount/two")


# ------------------------------------------------------------ 上下文 / 失败路径


def test_step_exception_propagates_and_broker_is_cancelled(harness):
    boom = RuntimeError("git step failed")
    with pytest.raises(RuntimeError, match="git step failed"):
        run(harness, result=boom)
    broker = FakeBroker.instances[-1]
    assert broker.entered and broker.exited


def test_broker_enter_failure_does_not_run_step(harness, monkeypatch):
    class FailingBroker(FakeBroker):
        def __enter__(self):
            raise RuntimeError("listen failed")

    monkeypatch.setattr(git_transport.git_broker, "GitBroker", FailingBroker)
    step, calls = make_step()
    with pytest.raises(RuntimeError, match="listen failed"):
        git_transport.broker_step(harness.staging, OWNER, ["/usr"], step, REMOTE,
                                  "lookup", BRANCH)
    assert calls == []


def test_prepare_failure_cancels_broker_before_step(harness, monkeypatch):
    def broken_prepare(root_arg, specs):
        raise OSError("mount scaffold failed")

    monkeypatch.setattr(git_transport.execution, "_prepare_binds", broken_prepare)
    step, calls = make_step()
    with pytest.raises(OSError, match="mount scaffold failed"):
        git_transport.broker_step(harness.staging, OWNER, ["/usr"], step, REMOTE,
                                  "lookup", BRANCH)
    assert calls == []
    broker = FakeBroker.instances[-1]
    assert broker.entered and broker.exited


def test_each_call_uses_its_own_broker(harness):
    run(harness)
    run(harness)
    assert len(FakeBroker.instances) == 2
    first, second = FakeBroker.instances
    assert first is not second
    assert first.exited and second.exited


# ------------------------------------------------------------ 边界（无通用出口）


def test_no_generic_egress_proxy_or_shell_in_source():
    source = inspect.getsource(git_transport)
    for banned in ("EgressSession", "execution_access", "network_step",
                   "PrivateNetwork", "subprocess", "os.system", "Popen", "shell="):
        assert banned not in source, "Git 远端步骤不得引入通用出口 / 执行面：%s" % banned
    assert "GitBroker" in source
    assert "_prepare_binds" in source
    assert "egress_bridge" in source


def test_only_local_http_url_reaches_git(harness):
    for kind, approved in (("lookup", None), ("fetch", None),
                           ("push", (OLD, NEW, BRANCH))):
        _got, calls = run(harness, kind=kind, approved_update=approved)
        tail = split_wrapped(calls[0][0])[2]
        urls = [token for token in tail if "://" in token]
        assert urls == [LOCAL_URL]
        assert not any(token.startswith("https://") for token in tail)
        assert not any("github.com" in token or "gitee.com" in token for token in tail)


def test_kind_mapping_is_fixed():
    assert git_transport.SERVICES == {
        "lookup": "git-upload-pack",
        "fetch": "git-upload-pack",
        "push": "git-receive-pack",
    }
    assert git_transport.KINDS == ("lookup", "fetch", "push")
    # 复审约定：lookup 匿名；只有 fetch 才带已批准读；push 走写审批。
    assert git_transport.READ_APPROVAL == {
        "lookup": False,
        "fetch": True,
        "push": False,
    }


def test_approved_read_is_only_sent_for_fetch(harness, monkeypatch):
    calls = []
    real_init = FakeBroker.__init__

    def spy_init(self, *args, **kwargs):
        calls.append(dict(kwargs))
        real_init(self, *args, **kwargs)

    monkeypatch.setattr(FakeBroker, "__init__", spy_init)
    run(harness, kind="lookup")
    run(harness, kind="fetch")
    run(harness, kind="push", approved_update=(OLD, NEW, BRANCH))
    assert [item.get("approved_read", False) for item in calls] == [False, True, False]
    assert "approved_read" not in calls[0], "lookup 必须走默认匿名读"
    assert calls[1]["approved_read"] is True
    assert "approved_read" not in calls[2], "push 只按 approved_update 走"


def test_calls_do_not_leak_credentials_into_argv(harness):
    """argv 里只有服务端固定项；调用方无法注入任何 Git 参数或凭据。"""
    step, calls = make_step()
    git_transport.broker_step(harness.staging, OWNER, ["/usr"], step, REMOTE,
                              "lookup", BRANCH)
    argv, _ro = calls[0]
    joined = " ".join(argv)
    assert "Authorization" not in joined
    assert "Basic " not in joined
    assert "token" not in joined.casefold()
