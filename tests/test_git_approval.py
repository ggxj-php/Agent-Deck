"""Git 审批状态机：按账号、会话与操作摘要绑定的一次性审批。

口径来自 ``docs/superpowers/specs/2026-12-20-execution.md`` 与
``docs/superpowers/plans/2026-12-20-execution.md`` 任务 4：

- 真实账号、会话所有权和当前执行策略都在请求、批准、消费时现查，任一失效即拒绝；
- 审批绑定操作摘要（操作、路径、远端、分支、源/目标提交、覆盖文件、工作区摘要），
  内容或目的地变化必须重新批准；过期、重放、跨用户、降权、拒绝、会话删除一律失败；
- 单进程内存有界状态，线程锁保护，monotonic 5 分钟过期，重启丢弃、绝不默认同意；
- 摘要不含凭据；带认证 / 歧义的 URL 在构造 Operation 时就拒绝；
- 模型侧没有决定入口：``decide_approval`` 只留给未来受鉴权的 Web 调用。

测试用临时真实账号库与会话（``auth.create_user`` + ``store.create``）和合成操作，
不联网、不执行 Git。
"""
import dataclasses
import hashlib
import importlib
import inspect
import json
import threading

import pytest

from deck import auth, db, execution_policy, git_approval, store

HEAD = "1" * 40
TARGET = "2" * 40
WORKTREE = "3" * 64
REMOTE = "https://github.com/alice/demo.git"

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


@pytest.fixture(autouse=True)
def fresh_db(tmp_path, monkeypatch):
    """每个用例一个真实临时库 + 空的内存审批状态（reload 模拟单进程重启）。"""
    monkeypatch.setattr(db, "DB_PATH", str(tmp_path / "approval.db"))
    monkeypatch.setattr(db, "_ready", False)
    monkeypatch.setattr(auth, "hash_password", lambda password: "test$" + password)
    importlib.reload(git_approval)
    db.init()
    yield
    importlib.reload(git_approval)
    monkeypatch.setattr(db, "_ready", False)


def _exec_sql(statement, params=()):
    with db.cursor() as conn:
        conn.execute(statement, params)


def make_user(name="alice", is_admin=False):
    user, err = auth.create_user(name, "password123", is_admin=is_admin)
    assert not err, err
    return user


def make_session(user):
    return store.create(user["id"])["id"]


def setup_user_session(name="alice", is_admin=False):
    user = make_user(name, is_admin)
    return user, make_session(user)


def make_admin_session(name="boss"):
    return setup_user_session(name, True)


def push_fields(**overrides):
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
    return fields


def push_operation(**overrides):
    return git_approval.Operation(**push_fields(**overrides))


def pull_operation(**overrides):
    return push_operation(action="pull", **overrides)


def restore_operation(**overrides):
    fields = {
        "action": "restore",
        "path": "demo/demo-project",
        "remote": None,
        "branch": None,
        "head": HEAD,
        "target": TARGET,
        "worktree_digest": WORKTREE,
        "files": ("README.md", "src/app.py"),
    }
    fields.update(overrides)
    return git_approval.Operation(**fields)


def remote_operation(**overrides):
    fields = {
        "action": "remote",
        "path": "demo/demo-project",
        "remote": REMOTE,
        "branch": None,
        "head": None,
        "target": None,
        "worktree_digest": None,
        "files": (),
    }
    fields.update(overrides)
    return git_approval.Operation(**fields)


def approve(owner, session, operation):
    summary = git_approval.request_approval(owner, session, operation)
    git_approval.decide_approval(owner, session, summary["approval_id"], True)
    return summary


# ---------------- Operation 与稳定摘要 ----------------


def test_摘要规范化且对任何字段变化敏感():
    operation = push_operation(files=("src/app.py", "README.md"))
    assert operation.files == ("README.md", "src/app.py")
    payload = {
        "action": "push",
        "path": "demo/demo-project",
        "remote": REMOTE,
        "branch": "main",
        "head": HEAD,
        "target": TARGET,
        "worktree_digest": WORKTREE,
        "files": ["README.md", "src/app.py"],
    }
    canonical = json.dumps(
        payload, ensure_ascii=False, sort_keys=True, separators=(",", ":")
    )
    expected = hashlib.sha256(canonical.encode("utf-8")).hexdigest()
    assert git_approval.operation_digest(operation) == expected

    base = expected
    for change in (
        {"action": "pull"},
        {"path": "other/project"},
        {"remote": "https://gitee.com/alice/demo.git"},
        {"branch": "dev"},
        {"head": "4" * 40},
        {"target": "5" * 40},
        {"worktree_digest": "6" * 64},
        {"files": ("README.md",)},
    ):
        assert git_approval.operation_digest(push_operation(**change)) != base, change


def test_操作对象冻结且文件顺序归一():
    operation = push_operation(files=["b.py", "a.py"])
    assert operation.files == ("a.py", "b.py")
    with pytest.raises(dataclasses.FrozenInstanceError):
        operation.branch = "dev"
    with pytest.raises(git_approval.OperationError):
        push_operation(files=("a.py", "a.py"))
    with pytest.raises(git_approval.OperationError):
        git_approval.operation_digest({"action": "push"})


@pytest.mark.parametrize(
    "remote",
    [
        "",
        "origin",
        "http://github.com/alice/demo.git",
        "ssh://github.com/alice/demo.git",
        "git@github.com:alice/demo.git",
        "https://user:pass@github.com/alice/demo.git",
        "https://user@github.com/alice/demo.git",
        "https://github.com:443/alice/demo.git",
        "https://GitHub.com/alice/demo.git",
        "https://github.com/alice/demo.git?x=1",
        "https://github.com/alice/demo.git#frag",
        "https://github.com/a/b/c",
        "https://github.com/%61lice/demo.git",
        "https://github.com/alice/../demo.git",
        "https://127.0.0.1/alice/demo.git",
        " https://github.com/alice/demo.git",
        "https://github.com/alice/demo.git\n",
    ],
)
def test_拒绝歧义和带认证的远端地址(remote):
    with pytest.raises(git_approval.OperationError):
        push_operation(remote=remote)


@pytest.mark.parametrize(
    "overrides",
    [
        {"action": "clone"},
        {"action": "commit"},
        {"action": "push "},
        {"path": "/abs/path"},
        {"path": "a/../b"},
        {"path": "a//b"},
        {"path": "a/"},
        {"path": ""},
        {"path": "a\\b"},
        {"branch": "refs/heads/main"},
        {"branch": "HEAD"},
        {"branch": "bad branch"},
        {"branch": "-x"},
        {"branch": "a..b"},
        {"head": "1" * 39},
        {"head": "A" * 40},
        {"target": "HEAD"},
        {"worktree_digest": "3" * 63},
        {"worktree_digest": "Z" * 64},
        {"files": ("../escape.py",)},
        {"files": ("/abs.py",)},
        {"files": (".git/config",)},
        {"files": ("a\x01b",)},
    ],
)
def test_拒绝非法操作字段(overrides):
    with pytest.raises(git_approval.OperationError):
        push_operation(**overrides)


def test_每种操作只接受自己的字段():
    assert pull_operation().action == "pull"
    restore = restore_operation()
    assert restore.remote is None and restore.branch is None
    assert remote_operation().remote == REMOTE

    for build in (
        lambda: restore_operation(files=()),
        lambda: restore_operation(remote=REMOTE),
        lambda: restore_operation(branch="main"),
        lambda: remote_operation(branch="main"),
        lambda: remote_operation(head=HEAD),
        lambda: remote_operation(worktree_digest=WORKTREE),
        lambda: remote_operation(files=("README.md",)),
        lambda: remote_operation(remote="origin"),
        lambda: pull_operation(branch=None),
    ):
        with pytest.raises(git_approval.OperationError):
            build()


def test_请求只收服务端构造的不可变操作():
    admin, session = make_admin_session()
    with pytest.raises(git_approval.OperationError):
        git_approval.request_approval(admin["id"], session, {"action": "push"})
    with pytest.raises(git_approval.OperationError):
        git_approval.request_approval(admin["id"], session, None)
    with pytest.raises(TypeError):
        push_operation(approved=True)
    assert list(inspect.signature(git_approval.request_approval).parameters) == [
        "owner",
        "session",
        "operation",
    ]
    assert not hasattr(git_approval, "SPECS")


# ---------------- 请求：身份、会话、策略 ----------------


def test_推送审批生成公开摘要并绑定操作():
    admin, session = make_admin_session()
    operation = push_operation()
    summary = git_approval.request_approval(admin["id"], session, operation)

    assert set(summary) == SUMMARY_KEYS
    assert len(summary["approval_id"]) == 32
    assert all(ch in "0123456789abcdef" for ch in summary["approval_id"])
    assert summary["operation_digest"] == git_approval.operation_digest(operation)
    assert summary["status"] == "pending"
    assert summary["action"] == "push"
    assert summary["path"] == "demo/demo-project"
    assert summary["remote"] == REMOTE
    assert summary["branch"] == "main"
    assert summary["head"] == HEAD
    assert summary["target"] == TARGET
    assert summary["worktree_digest"] == WORKTREE
    assert summary["files"] == ["README.md", "src/app.py"]
    assert 0 < summary["expires_in"] <= git_approval.APPROVAL_TTL_SECONDS

    pending = git_approval.pending_approvals(admin["id"], session)
    assert [item["approval_id"] for item in pending] == [summary["approval_id"]]
    assert pending[0]["operation_digest"] == summary["operation_digest"]


def test_真实账号与会话所有权缺一不可():
    admin, session = make_admin_session()
    operation = push_operation()
    for bad_owner in (None, True, 0, -1, 999999, "1", 1.5):
        with pytest.raises(git_approval.ApprovalDenied):
            git_approval.request_approval(bad_owner, session, operation)
    for bad_session in ("", "no-such-session", None, 123):
        with pytest.raises(git_approval.ApprovalDenied):
            git_approval.request_approval(admin["id"], bad_session, operation)

    other, other_session = setup_user_session("bob")
    with pytest.raises(git_approval.ApprovalDenied):
        git_approval.request_approval(other["id"], session, operation)   # 别人的会话
    with pytest.raises(git_approval.ApprovalDenied):
        git_approval.pending_approvals(other["id"], session)
    assert git_approval.pending_approvals(other["id"], other_session) == []


def test_普通用户默认不能写远端但可以拉取恢复和设置远端():
    user, session = setup_user_session()
    with pytest.raises(git_approval.ApprovalDenied):
        git_approval.request_approval(user["id"], session, push_operation())
    assert git_approval.request_approval(
        user["id"], session, pull_operation())["action"] == "pull"
    assert git_approval.request_approval(
        user["id"], session, restore_operation())["action"] == "restore"
    assert git_approval.request_approval(
        user["id"], session, remote_operation())["action"] == "remote"


def test_管理员写远端需当前权限和允许域名():
    admin, session = make_admin_session()
    assert git_approval.request_approval(
        admin["id"], session, push_operation())["status"] == "pending"
    with pytest.raises(git_approval.ApprovalDenied):
        git_approval.request_approval(
            admin["id"], session,
            push_operation(remote="https://evil.example/alice/demo.git"),
        )

    execution_policy.admin_update(admin["id"], {"extended_hosts": ["gitlab.example.com"]})
    allowed = git_approval.request_approval(
        admin["id"], session,
        push_operation(remote="https://gitlab.example.com/team/repo.git"),
    )
    assert allowed["status"] == "pending"

    execution_policy.admin_update(
        admin["id"], {"role_defaults": {"admin": {"git_remote_write": False}}})
    with pytest.raises(git_approval.ApprovalDenied):
        git_approval.request_approval(
            admin["id"], session, push_operation(branch="release"))


def test_公开摘要不含凭据():
    admin, session = make_admin_session()
    summary = git_approval.request_approval(admin["id"], session, push_operation())
    dumped = json.dumps(summary, ensure_ascii=False).lower()
    for token in ("password", "token", "credential", "secret", "@"):
        assert token not in dumped
    assert summary["worktree_digest"] == WORKTREE   # 只是摘要，不是文件内容


# ---------------- 决定、消费与生命周期 ----------------


def test_批准后重新计算摘要消费一次():
    admin, session = make_admin_session()
    operation = push_operation()
    summary = git_approval.request_approval(admin["id"], session, operation)
    digest = git_approval.operation_digest(operation)

    assert git_approval.consume_approval(admin["id"], session, digest) is False

    decided = git_approval.decide_approval(
        admin["id"], session, summary["approval_id"], True)
    assert decided["status"] == "approved"
    assert git_approval.pending_approvals(admin["id"], session) == []
    assert git_approval.consume_approval(admin["id"], session, digest) is True
    assert git_approval.consume_approval(admin["id"], session, digest) is False


def test_未决定或拒绝都不能消费():
    admin, session = make_admin_session()
    first = git_approval.request_approval(admin["id"], session, push_operation())
    assert git_approval.consume_approval(
        admin["id"], session,
        git_approval.operation_digest(push_operation())) is False

    rejected = git_approval.decide_approval(
        admin["id"], session, first["approval_id"], False)
    assert rejected["status"] == "rejected"
    assert git_approval.consume_approval(
        admin["id"], session,
        git_approval.operation_digest(push_operation())) is False
    with pytest.raises(git_approval.ApprovalDenied):
        git_approval.decide_approval(
            admin["id"], session, first["approval_id"], False)

    second = git_approval.request_approval(
        admin["id"], session, push_operation(branch="dev"))
    assert second["approval_id"] != first["approval_id"]


def test_replay_expiry_and_changed_target(monkeypatch):
    clock = {"now": 1000.0}
    monkeypatch.setattr(git_approval, "_monotonic", lambda: clock["now"])
    admin, session = make_admin_session()
    operation = push_operation()
    summary = git_approval.request_approval(admin["id"], session, operation)
    assert summary["expires_in"] == git_approval.APPROVAL_TTL_SECONDS
    git_approval.decide_approval(admin["id"], session, summary["approval_id"], True)
    digest = git_approval.operation_digest(operation)

    changed = push_operation(target="7" * 40)
    assert git_approval.consume_approval(
        admin["id"], session, git_approval.operation_digest(changed)) is False
    clock["now"] = 1299.0
    assert git_approval.consume_approval(admin["id"], session, digest) is True
    assert git_approval.consume_approval(admin["id"], session, digest) is False

    later = push_operation(branch="dev")
    summary2 = git_approval.request_approval(admin["id"], session, later)
    git_approval.decide_approval(admin["id"], session, summary2["approval_id"], True)
    clock["now"] = 1599.0
    assert git_approval.consume_approval(
        admin["id"], session, git_approval.operation_digest(later)) is False


def test_五分钟单调过期_边界(monkeypatch):
    clock = {"now": 500.0}
    monkeypatch.setattr(git_approval, "_monotonic", lambda: clock["now"])
    admin, session = make_admin_session()
    summary = git_approval.request_approval(admin["id"], session, push_operation())
    clock["now"] = 799.9
    git_approval.decide_approval(admin["id"], session, summary["approval_id"], True)
    clock["now"] = 800.0
    assert git_approval.consume_approval(
        admin["id"], session,
        git_approval.operation_digest(push_operation())) is False

    summary2 = git_approval.request_approval(
        admin["id"], session, push_operation(branch="dev"))
    clock["now"] = 1100.0
    assert git_approval.pending_approvals(admin["id"], session) == []
    with pytest.raises(git_approval.ApprovalDenied):
        git_approval.decide_approval(
            admin["id"], session, summary2["approval_id"], True)


def test_重启丢弃审批不默认同意():
    admin, session = make_admin_session()
    operation = push_operation()
    summary = git_approval.request_approval(admin["id"], session, operation)
    git_approval.decide_approval(admin["id"], session, summary["approval_id"], True)
    digest = git_approval.operation_digest(operation)

    importlib.reload(git_approval)

    assert git_approval.pending_approvals(admin["id"], session) == []
    assert git_approval.consume_approval(admin["id"], session, digest) is False
    with pytest.raises(git_approval.ApprovalDenied):
        git_approval.decide_approval(
            admin["id"], session, summary["approval_id"], True)


def test_重启后摘要保持一致():
    operation = push_operation()
    first = git_approval.operation_digest(operation)
    importlib.reload(git_approval)
    second = git_approval.operation_digest(
        git_approval.Operation(**push_fields()))
    assert first == second


def test_cross_user_denied():
    admin, admin_session = make_admin_session()
    other, other_session = setup_user_session("bob")
    operation = push_operation()
    summary = git_approval.request_approval(admin["id"], admin_session, operation)
    digest = git_approval.operation_digest(operation)

    with pytest.raises(git_approval.ApprovalDenied):
        git_approval.decide_approval(
            other["id"], other_session, summary["approval_id"], True)
    assert git_approval.consume_approval(other["id"], other_session, digest) is False
    assert git_approval.pending_approvals(other["id"], other_session) == []
    assert git_approval.consume_approval(other["id"], admin_session, digest) is False

    git_approval.decide_approval(
        admin["id"], admin_session, summary["approval_id"], True)
    assert git_approval.consume_approval(admin["id"], admin_session, digest) is True


def test_两个账号同一操作互不影响():
    first, first_session = make_admin_session("boss")
    second, second_session = make_admin_session("boss2")
    operation = push_operation()
    digest = git_approval.operation_digest(operation)
    first_summary = git_approval.request_approval(first["id"], first_session, operation)
    second_summary = git_approval.request_approval(
        second["id"], second_session, operation)
    assert first_summary["approval_id"] != second_summary["approval_id"]
    assert first_summary["operation_digest"] == second_summary["operation_digest"]

    git_approval.decide_approval(
        first["id"], first_session, first_summary["approval_id"], True)
    assert git_approval.consume_approval(first["id"], first_session, digest) is True
    assert git_approval.consume_approval(second["id"], second_session, digest) is False

    git_approval.decide_approval(
        second["id"], second_session, second_summary["approval_id"], True)
    assert git_approval.consume_approval(second["id"], second_session, digest) is True


def test_重复请求复用同一条待确认():
    admin, session = make_admin_session()
    operation = push_operation()
    first = git_approval.request_approval(admin["id"], session, operation)
    again = git_approval.request_approval(admin["id"], session, operation)
    assert again["approval_id"] == first["approval_id"]
    assert len(git_approval.pending_approvals(admin["id"], session)) == 1

    different = git_approval.request_approval(
        admin["id"], session, push_operation(branch="dev"))
    assert different["approval_id"] != first["approval_id"]

    git_approval.decide_approval(admin["id"], session, first["approval_id"], False)
    fresh = git_approval.request_approval(admin["id"], session, operation)
    assert fresh["approval_id"] not in (
        first["approval_id"], different["approval_id"])


# ---------------- 有界与并发 ----------------


def test_单会话待确认条数上限(monkeypatch):
    monkeypatch.setattr(git_approval, "MAX_PENDING_PER_SESSION", 2)
    admin, session = make_admin_session()
    git_approval.request_approval(admin["id"], session, push_operation())
    git_approval.request_approval(
        admin["id"], session, push_operation(branch="dev"))
    with pytest.raises(git_approval.ApprovalDenied):
        git_approval.request_approval(
            admin["id"], session, push_operation(branch="release"))
    same = git_approval.request_approval(admin["id"], session, push_operation())
    assert same["branch"] == "main"


def test_全局待确认条数上限(monkeypatch):
    monkeypatch.setattr(git_approval, "MAX_PENDING_TOTAL", 2)
    admin = make_user("boss", is_admin=True)
    sessions = [make_session(admin) for _ in range(3)]
    git_approval.request_approval(admin["id"], sessions[0], push_operation())
    git_approval.request_approval(
        admin["id"], sessions[1], push_operation(branch="dev"))
    with pytest.raises(git_approval.ApprovalDenied):
        git_approval.request_approval(
            admin["id"], sessions[2], push_operation(branch="release"))


def test_并发消费只有一次成功():
    admin, session = make_admin_session()
    operation = push_operation()
    approve(admin["id"], session, operation)
    digest = git_approval.operation_digest(operation)
    barrier = threading.Barrier(8)
    results = []

    def worker():
        barrier.wait()
        results.append(git_approval.consume_approval(admin["id"], session, digest))

    threads = [threading.Thread(target=worker) for _ in range(8)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(10)
    assert results.count(True) == 1
    assert results.count(False) == 7


# ---------------- 撤权、删除与异常 ----------------


def test_降权后已批准也失败():
    admin, session = make_admin_session()
    first = approve(admin["id"], session, push_operation())
    second = git_approval.request_approval(
        admin["id"], session, push_operation(branch="dev"))

    _exec_sql("UPDATE users SET is_admin = 0 WHERE id = ?", (admin["id"],))
    assert git_approval.consume_approval(
        admin["id"], session,
        git_approval.operation_digest(push_operation())) is False
    with pytest.raises(git_approval.ApprovalDenied):
        git_approval.decide_approval(
            admin["id"], session, second["approval_id"], True)
    assert first["branch"] == "main"


def test_封禁后已批准也失败():
    admin, session = make_admin_session()
    approve(admin["id"], session, push_operation())
    auth.set_ban(admin["id"], 0)
    assert git_approval.consume_approval(
        admin["id"], session,
        git_approval.operation_digest(push_operation())) is False


def test_网络关闭后远端审批失效而本地恢复不受影响():
    admin, admin_session = make_admin_session()
    user, user_session = setup_user_session()
    approve(user["id"], user_session, restore_operation())
    approve(admin["id"], admin_session, push_operation())
    approve(user["id"], user_session, restore_operation(files=("src/app.py",)))

    execution_policy.admin_update(admin["id"], {"network_enabled": False})
    with pytest.raises(git_approval.ApprovalDenied):
        git_approval.request_approval(user["id"], user_session, pull_operation())
    assert git_approval.consume_approval(
        admin["id"], admin_session,
        git_approval.operation_digest(push_operation())) is False
    assert git_approval.consume_approval(
        user["id"], user_session,
        git_approval.operation_digest(restore_operation())) is True

    # 本地 Git 也被关闭后，剩下的恢复审批作废。
    execution_policy.admin_update(
        admin["id"], {"role_defaults": {"user": {"git_local": False}}})
    assert git_approval.consume_approval(
        user["id"], user_session,
        git_approval.operation_digest(
            restore_operation(files=("src/app.py",)))) is False


def test_会话删除后审批失败():
    admin, session = make_admin_session()
    approve(admin["id"], session, push_operation())
    assert store.delete(admin["id"], session) is True
    with pytest.raises(git_approval.ApprovalDenied):
        git_approval.pending_approvals(admin["id"], session)
    assert git_approval.consume_approval(
        admin["id"], session,
        git_approval.operation_digest(push_operation())) is False


def test_会话库查询异常时拒绝(monkeypatch):
    admin, session = make_admin_session()
    operation = push_operation()

    def boom(*args, **kwargs):
        raise RuntimeError("db down")

    monkeypatch.setattr(store, "get", boom)
    with pytest.raises(git_approval.ApprovalDenied):
        git_approval.request_approval(admin["id"], session, operation)


def test_账号库查询异常时拒绝且已批准消费失败(monkeypatch):
    admin, session = make_admin_session()
    approve(admin["id"], session, push_operation())
    digest = git_approval.operation_digest(push_operation())

    def boom(*args, **kwargs):
        raise RuntimeError("db down")

    monkeypatch.setattr(auth, "find_by_id", boom)
    with pytest.raises(git_approval.ApprovalDenied):
        git_approval.request_approval(
            admin["id"], session, push_operation(branch="dev"))
    assert git_approval.consume_approval(admin["id"], session, digest) is False


# ---------------- 接口边界 ----------------


def test_模型侧没有决定入口():
    assert list(inspect.signature(git_approval.decide_approval).parameters) == [
        "owner",
        "session",
        "approval_id",
        "approved",
    ]
    assert list(inspect.signature(git_approval.consume_approval).parameters) == [
        "owner",
        "session",
        "operation_digest",
    ]
    assert [field.name for field in dataclasses.fields(git_approval.Operation)] == [
        "action",
        "path",
        "remote",
        "branch",
        "head",
        "target",
        "worktree_digest",
        "files",
    ]
    assert not hasattr(git_approval, "SPECS") and not hasattr(git_approval, "TOOL_SPEC")


def test_非法批准与消费参数一律拒绝或返回假():
    admin, session = make_admin_session()
    summary = git_approval.request_approval(admin["id"], session, push_operation())
    with pytest.raises(git_approval.ApprovalDenied):
        git_approval.decide_approval(admin["id"], session, summary["approval_id"], 1)
    with pytest.raises(git_approval.ApprovalDenied):
        git_approval.decide_approval(admin["id"], session, "x" * 32, True)
    with pytest.raises(git_approval.ApprovalDenied):
        git_approval.decide_approval(admin["id"], session, None, True)

    for bad_digest in (None, "", "not-a-digest", "A" * 64, "1" * 63, 123):
        assert git_approval.consume_approval(
            admin["id"], session, bad_digest) is False
    assert git_approval.consume_approval(True, session, "1" * 64) is False


def test_只使用单调时钟且模块不外联():
    source = inspect.getsource(git_approval)
    assert "monotonic" in source
    assert "time.time(" not in source
    for token in ("import requests", "import socket", "urllib", "http.client"):
        assert token not in source
