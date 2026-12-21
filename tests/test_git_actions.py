"""审批绑定的远端与恢复编排（``deck/git_actions.py``）红测试：先落盘，由主会话代跑。

验收 team task-48「实现审批绑定的远端与恢复编排」的独立模块部分。模块只做受控 Git
任务内部的**操作编排**：运行器已经持锁并把项目副本 + 托管 ``.git`` 恢复到 ``work``，
本模块只通过回调执行：

    step(argv) -> (code, raw, timed, limited, cancelled)
    remote_step(remote, kind, branch, *, approved_update=None) -> 同上
        kind='lookup'  # git ls-remote 只查 refs/heads/<branch>
        kind='fetch'   # 只取该分支到 FETCH_HEAD
        kind='push'    # 受限、非强推，具体由中继模块实现

接口契约::

    ActionDenied(ValueError)
    perform(owner, session, request, work, step, remote_step)
        -> (ok: bool, info: str, writeback: bool)
    remote_store_root() -> str
    origin_record_path(owner, path) -> str

行为口径（来自 task-48 brief）：

- 只处理 ``remote(url)`` / ``pull(branch)`` / ``push(branch)`` / ``restore(files)``；
- 身份与权限每次现查：真实账号 + 真实会话 + ``execution_policy``。remote / pull / push
  只允许管理员，push 还要求当前 ``git_remote_write``；
- 远端地址必须是严格规范的 ``https://github.com|gitee.com/owner/repo.git``；
- remote 审批通过后登记到 ``git_store.store_root()`` **之外的同级**私有目录，文件名按
  owner + 项目路径 sha256，内容 0600、临时文件 + fsync + 原子替换；不信任项目里的
  ``.git/config``，只有登记过的远端才能 pull / push；
- pull / push 必须先有登记；lookup 远端精确分支 OID，首版拒绝不存在的远端分支；
  本地 HEAD 必须在目标分支、工作区必须干净；审批 Operation 绑定 head、target、
  remote、branch 与**全部副本文件摘要**（排除 ``.git``，排序流式哈希，拒绝链接 /
  硬链接 / 特殊文件 / 嵌套 ``.git``）；
- restore 只允许列 HEAD 已跟踪文件（``ls-tree -r -z --name-only HEAD``），Operation
  绑定 files 与文件内容摘要；
- 先 ``consume_approval``，未通过就 ``request_approval`` 并返回网页待批的非成功结果；
  用户批准后重新调用只消费一次；
- pull：fetch 后再次校验 ``FETCH_HEAD == target``，再 ``merge --ff-only``；
- restore：固定 ``git restore --source=HEAD --worktree -- <files>``；
- push：只把 ``approved_update=(target, head, branch)`` 交给 remote_step，不 force、
  失败不自动重试；
- pull / restore 成功返回 ``writeback=True``（副本与 ``.git`` 由外部统一保存），
  remote / push 成功返回 ``writeback=False``。

测试使用真实临时账号库与会话、真实临时目录 + 合成 step / remote_step，不联网、
不执行真实 Git。
"""
import importlib
import inspect
import json
import os
import stat
from pathlib import Path

import pytest

from deck import auth, db, execution_policy, git_actions, git_approval, git_store, store
from deck.git_protocol import GitRequest

PATH = "demo/project"
REMOTE = "https://github.com/alice/demo.git"
BRANCH = "main"
HEAD = "1" * 40
TARGET = "2" * 40
OTHER = "3" * 40


# ------------------------------------------------------------------ 测试环境


@pytest.fixture(autouse=True)
def fresh_state(tmp_path, monkeypatch):
    """每个用例一个真实临时库、临时 Git 存储和空的内存审批状态。"""
    monkeypatch.setattr(db, "DB_PATH", str(tmp_path / "actions.db"))
    monkeypatch.setattr(db, "_ready", False)
    monkeypatch.setattr(auth, "hash_password", lambda password: "test$" + password)
    monkeypatch.setenv("TAFFY_GIT_STORE", str(tmp_path / "git-store"))
    importlib.reload(git_approval)
    db.init()
    yield
    importlib.reload(git_approval)
    monkeypatch.setattr(db, "_ready", False)


def make_user(name="alice", is_admin=False):
    user, err = auth.create_user(name, "password123", is_admin=is_admin)
    assert not err, err
    return user


def make_session(user):
    return store.create(user["id"])["id"]


def admin_account(name="boss"):
    user = make_user(name, is_admin=True)
    return user, make_session(user)


def user_account(name="bob"):
    user = make_user(name)
    return user, make_session(user)


def make_work(tmp_path):
    """临时项目副本：普通文件 + 伪 .git；config 里故意放一个可疑远端。"""
    work = tmp_path / "work"
    (work / "src").mkdir(parents=True)
    (work / ".git").mkdir()
    (work / ".git" / "config").write_text(
        '[remote "origin"]\n\turl = https://evil.example/attacker/repo.git\n',
        encoding="utf-8",
    )
    (work / "README.md").write_text("hello\n", encoding="utf-8")
    (work / "src" / "app.py").write_text("print(1)\n", encoding="utf-8")
    return str(work)


def make_symlink(target, link):
    try:
        os.symlink(target, link)
    except OSError as exc:  # pragma: no cover - 文件系统不支持时跳过
        pytest.skip("本机不支持符号链接：%s" % exc)


# ---------------------------------------------------------------- 合成执行回调


class FakeGit:
    """合成的隔离执行层：固定 argv 分类返回，并记录每次调用。"""

    def __init__(self, work):
        self.work = work
        self.branch = BRANCH
        self.head = HEAD
        self.remote_oid = TARGET
        self.fetched_oid = TARGET
        self.status_raw = b""
        # 真实 git 只有带 --ignored=matching 时才输出被忽略项；这里模拟该语义。
        self.ignored_status = b""
        self.tracked = (b"README.md", b"src/app.py")
        self.lookup_outcome = None
        self.fetch_outcome = None
        self.push_outcome = None
        self.rev_parse_outcome = None
        self.merge_outcome = (0, b"", False, False, False)
        self.restore_outcome = (0, b"", False, False, False)
        self.local_calls = []
        self.remote_calls = []

    def step(self, argv):
        argv = list(argv)
        self.local_calls.append(argv)
        if "symbolic-ref" in argv:
            return (
                0,
                ("refs/heads/%s\n" % self.branch).encode("utf-8"),
                False,
                False,
                False,
            )
        if "status" in argv:
            raw = self.status_raw
            if self.ignored_status and "--ignored=matching" in argv:
                raw += self.ignored_status
            return (0, raw, False, False, False)
        if "rev-parse" in argv:
            if self.rev_parse_outcome is not None:
                return self.rev_parse_outcome
            oid = self.fetched_oid if argv[-1] == "FETCH_HEAD" else self.head
            if oid is None:
                return (
                    128,
                    b"fatal: ambiguous argument 'HEAD'\n",
                    False,
                    False,
                    False,
                )
            return (0, (oid + "\n").encode("ascii"), False, False, False)
        if "ls-tree" in argv:
            return (0, b"".join(name + b"\x00" for name in self.tracked),
                    False, False, False)
        if "merge" in argv:
            return self.merge_outcome
        if "restore" in argv:
            return self.restore_outcome
        raise AssertionError("unexpected local argv: %r" % (argv,))

    def remote_step(self, remote, kind, branch, *, approved_update=None):
        self.remote_calls.append((remote, kind, branch, approved_update))
        if kind == "lookup":
            if self.lookup_outcome is not None:
                return self.lookup_outcome
            return (
                0,
                ("%s\trefs/heads/%s\n" % (self.remote_oid, branch)).encode("ascii"),
                False,
                False,
                False,
            )
        if kind == "fetch":
            if self.fetch_outcome is not None:
                return self.fetch_outcome
            return (0, b"", False, False, False)
        if kind == "push":
            if self.push_outcome is not None:
                return self.push_outcome
            return (0, b"", False, False, False)
        raise AssertionError("unexpected remote kind: %r" % (kind,))

    @property
    def remote_kinds(self):
        return [call[1] for call in self.remote_calls]

    def has_local(self, token):
        return any(token in argv for argv in self.local_calls)

    def local_with(self, token):
        return [argv for argv in self.local_calls if token in argv]


# ------------------------------------------------------------------ 审批辅助


def approve_pending(owner, session):
    pending = git_approval.pending_approvals(owner, session)
    assert len(pending) == 1, pending
    summary = git_approval.decide_approval(
        owner, session, pending[0]["approval_id"], True)
    assert summary["status"] == "approved"
    return pending[0]


def register_origin(owner, session, work, url=REMOTE):
    """管理员走完 remote 审批，登记受信 origin；返回干净的 FakeGit。"""
    git = FakeGit(work)
    request = GitRequest("remote", PATH, url=url)
    first = git_actions.perform(
        owner, session, request, work, git.step, git.remote_step)
    assert first[0] is False and first[2] is False
    assert "确认" in first[1]
    approve_pending(owner, session)
    second = git_actions.perform(
        owner, session, request, work, git.step, git.remote_step)
    assert second[0] is True, second
    assert second[2] is False
    return FakeGit(work)


def store_owner_dir(owner):
    root = git_actions.remote_store_root()
    assert root, "临时配置下应当有远端登记目录"
    return os.path.join(root, str(owner))


# ------------------------------------------------------------------ 接口与身份


def test_接口签名与模块边界():
    assert list(inspect.signature(git_actions.perform).parameters) == [
        "owner",
        "session",
        "request",
        "work",
        "step",
        "remote_step",
    ]
    source = Path(git_actions.__file__).read_text(encoding="utf-8")
    for token in ("subprocess", "os.system", "os.popen", "urlopen", "socket.socket"):
        assert token not in source, token


def test_只接受四种操作和可信请求(tmp_path):
    admin, session = admin_account()
    work = make_work(tmp_path)
    git = FakeGit(work)
    for request in (None, {"action": "pull"}, object()):
        with pytest.raises(git_actions.ActionDenied):
            git_actions.perform(
                admin["id"], session, request, work, git.step, git.remote_step)
    for action in ("clone", "init", "status", "add", "commit", "pull "):
        with pytest.raises(git_actions.ActionDenied):
            git_actions.perform(
                admin["id"], session, GitRequest(action, PATH), work,
                git.step, git.remote_step)
    with pytest.raises(git_actions.ActionDenied):
        git_actions.perform(
            admin["id"], session, GitRequest("remote", PATH), work,
            git.step, git.remote_step)
    with pytest.raises(git_actions.ActionDenied):
        git_actions.perform(
            admin["id"], session, GitRequest("pull", PATH, branch=BRANCH),
            work, None, git.remote_step)
    with pytest.raises(git_actions.ActionDenied):
        git_actions.perform(
            admin["id"], session, GitRequest("pull", PATH, branch=BRANCH),
            work, git.step, None)


@pytest.mark.parametrize("owner", [None, True, False, 0, -1, "1", 1.5, [1]])
def test_身份必须是服务端正整数(owner, tmp_path):
    _, session = admin_account()
    work = make_work(tmp_path)
    git = FakeGit(work)
    with pytest.raises(git_actions.ActionDenied):
        git_actions.perform(
            owner, session, GitRequest("pull", PATH, branch=BRANCH),
            work, git.step, git.remote_step)


@pytest.mark.parametrize("session", [None, "", "   ", "no-such-session", 123, b"x"])
def test_会话必须真实归属当前账号(session, tmp_path):
    admin, _ = admin_account()
    work = make_work(tmp_path)
    git = FakeGit(work)
    with pytest.raises(git_actions.ActionDenied):
        git_actions.perform(
            admin["id"], session, GitRequest("restore", PATH,
                                             files=("README.md",)),
            work, git.step, git.remote_step)


def test_不能使用别人的会话(tmp_path):
    admin, _ = admin_account()
    _, other_session = user_account("carol")
    work = make_work(tmp_path)
    git = FakeGit(work)
    with pytest.raises(git_actions.ActionDenied):
        git_actions.perform(
            admin["id"], other_session,
            GitRequest("restore", PATH, files=("README.md",)),
            work, git.step, git.remote_step)


def test_普通用户不能远端操作但可以恢复(tmp_path):
    user, session = user_account()
    work = make_work(tmp_path)
    git = FakeGit(work)
    for request in (
        GitRequest("remote", PATH, url=REMOTE),
        GitRequest("pull", PATH, branch=BRANCH),
        GitRequest("push", PATH, branch=BRANCH),
    ):
        with pytest.raises(git_actions.ActionDenied):
            git_actions.perform(
                user["id"], session, request, work, git.step, git.remote_step)
    assert git.remote_calls == []
    ok, info, writeback = git_actions.perform(
        user["id"], session,
        GitRequest("restore", PATH, files=("README.md",)),
        work, git.step, git.remote_step)
    assert ok is False and writeback is False
    assert "确认" in info


def test_权限在批准后实时复核(tmp_path):
    admin, session = admin_account()
    work = make_work(tmp_path)
    git = register_origin(admin["id"], session, work)
    request = GitRequest("pull", PATH, branch=BRANCH)
    base = git_actions.perform(
        admin["id"], session, request, work, git.step, git.remote_step)
    assert base[0] is False
    approve_pending(admin["id"], session)
    execution_policy.admin_update(admin["id"], {"network_enabled": False})
    called = len(git.remote_calls)
    with pytest.raises(git_actions.ActionDenied):
        git_actions.perform(
            admin["id"], session, request, work, git.step, git.remote_step)
    assert len(git.remote_calls) == called
    assert not git.has_local("merge")


# ------------------------------------------------------------------ remote


def test_remote待批不登记批准后原子登记在存储同级(tmp_path):
    admin, session = admin_account()
    work = make_work(tmp_path)
    git = FakeGit(work)
    request = GitRequest("remote", PATH, url=REMOTE)
    ok, info, writeback = git_actions.perform(
        admin["id"], session, request, work, git.step, git.remote_step)
    assert (ok, writeback) == (False, False)
    assert "确认" in info

    root = git_actions.remote_store_root()
    store_root = git_store.store_root()
    assert root and store_root
    assert os.path.dirname(root) == os.path.dirname(store_root)
    real_root = os.path.realpath(root)
    real_store = os.path.realpath(store_root)
    assert real_root != real_store
    assert not real_root.startswith(real_store + os.sep)
    assert not real_store.startswith(real_root + os.sep)

    record = git_actions.origin_record_path(admin["id"], PATH)
    assert not os.path.exists(record)

    summary = approve_pending(admin["id"], session)
    assert summary["action"] == "remote"
    assert summary["remote"] == REMOTE

    ok, info, writeback = git_actions.perform(
        admin["id"], session, request, work, git.step, git.remote_step)
    assert (ok, writeback) == (True, False)
    assert REMOTE in info

    info_stat = os.lstat(record)
    assert stat.S_ISREG(info_stat.st_mode)
    assert stat.S_IMODE(info_stat.st_mode) == 0o600
    assert info_stat.st_nlink == 1
    data = json.loads(Path(record).read_text(encoding="utf-8"))
    assert data["owner"] == admin["id"]
    assert data["path"] == PATH
    assert data["remote"] == REMOTE
    leftovers = [name for name in os.listdir(os.path.dirname(record))
                 if name.startswith(".")]
    assert leftovers == []


def test_remote地址规范化后登记(tmp_path):
    admin, session = admin_account()
    work = make_work(tmp_path)
    git = FakeGit(work)
    request = GitRequest("remote", PATH, url="https://github.com/alice/demo")
    assert git_actions.perform(
        admin["id"], session, request, work, git.step, git.remote_step)[0] is False
    approve_pending(admin["id"], session)
    assert git_actions.perform(
        admin["id"], session, request, work, git.step, git.remote_step)[0] is True
    record = git_actions.origin_record_path(admin["id"], PATH)
    data = json.loads(Path(record).read_text(encoding="utf-8"))
    assert data["remote"] == REMOTE


@pytest.mark.parametrize(
    "url",
    [
        "",
        "origin",
        "http://github.com/alice/demo.git",
        "ssh://github.com/alice/demo.git",
        "git@github.com:alice/demo.git",
        "https://user@github.com/alice/demo.git",
        "https://user:pass@github.com/alice/demo.git",
        "https://github.com:443/alice/demo.git",
        "https://GitHub.com/alice/demo.git",
        "https://github.com/alice/demo.git?x=1",
        "https://github.com/alice/demo.git#frag",
        "https://github.com/alice/demo.git/extra",
        "https://github.com/alice/../demo.git",
        "https://127.0.0.1/alice/demo.git",
        "https://gitlab.com/alice/demo.git",
        " https://github.com/alice/demo.git",
        "https://github.com/alice/demo.git\n",
    ],
)
def test_remote拒绝不合法地址(url, tmp_path):
    admin, session = admin_account()
    work = make_work(tmp_path)
    git = FakeGit(work)
    with pytest.raises(git_actions.ActionDenied):
        git_actions.perform(
            admin["id"], session, GitRequest("remote", PATH, url=url),
            work, git.step, git.remote_step)
    assert git_approval.pending_approvals(admin["id"], session) == []
    record = git_actions.origin_record_path(admin["id"], PATH)
    assert not os.path.exists(record)


def test_存储目录不可用时remote也不登记(tmp_path, monkeypatch):
    admin, session = admin_account()
    work = make_work(tmp_path)
    git = FakeGit(work)
    monkeypatch.setenv("TAFFY_GIT_STORE", "relative/git-store")
    assert git_actions.remote_store_root() == ""
    with pytest.raises(git_actions.ActionDenied):
        git_actions.perform(
            admin["id"], session, GitRequest("remote", PATH, url=REMOTE),
            work, git.step, git.remote_step)
    assert git_approval.pending_approvals(admin["id"], session) == []


def test_登记被链接或放宽权限即拒绝(tmp_path):
    admin, session = admin_account()
    work = make_work(tmp_path)
    register_origin(admin["id"], session, work)
    record = git_actions.origin_record_path(admin["id"], PATH)
    request = GitRequest("pull", PATH, branch=BRANCH)
    git = FakeGit(work)

    os.chmod(record, 0o644)
    with pytest.raises(git_actions.ActionDenied):
        git_actions.perform(
            admin["id"], session, request, work, git.step, git.remote_step)
    assert git.remote_calls == []

    os.remove(record)
    make_symlink("/dev/null", record)
    with pytest.raises(git_actions.ActionDenied):
        git_actions.perform(
            admin["id"], session, request, work, git.step, git.remote_step)
    assert git.remote_calls == []


# ------------------------------------------------------------------ pull


def test_pull无登记远端时拒绝且不执行任何回调(tmp_path):
    admin, session = admin_account()
    work = make_work(tmp_path)
    git = FakeGit(work)
    with pytest.raises(git_actions.ActionDenied):
        git_actions.perform(
            admin["id"], session, GitRequest("pull", PATH, branch=BRANCH),
            work, git.step, git.remote_step)
    assert git.local_calls == []
    assert git.remote_calls == []
    assert git_approval.pending_approvals(admin["id"], session) == []


def test_pull待批绑定head_target与副本摘要(tmp_path):
    admin, session = admin_account()
    work = make_work(tmp_path)
    register_origin(admin["id"], session, work)
    git = FakeGit(work)
    ok, info, writeback = git_actions.perform(
        admin["id"], session, GitRequest("pull", PATH, branch=BRANCH),
        work, git.step, git.remote_step)
    assert (ok, writeback) == (False, False)
    assert "确认" in info
    summary = approve_pending(admin["id"], session)
    assert summary["action"] == "pull"
    assert summary["path"] == PATH
    assert summary["remote"] == REMOTE
    assert summary["branch"] == BRANCH
    assert summary["head"] == HEAD
    assert summary["target"] == TARGET
    assert len(summary["worktree_digest"]) == 64
    assert all(ch in "0123456789abcdef" for ch in summary["worktree_digest"])
    assert summary["files"] == []
    assert git.remote_kinds == ["lookup"]
    assert not git.has_local("merge")
    assert not git.has_local("fetch")


def test_pull批准后fetch二验目标并快进合并(tmp_path):
    admin, session = admin_account()
    work = make_work(tmp_path)
    register_origin(admin["id"], session, work)
    git = FakeGit(work)
    request = GitRequest("pull", PATH, branch=BRANCH)
    assert git_actions.perform(
        admin["id"], session, request, work, git.step, git.remote_step)[0] is False
    approve_pending(admin["id"], session)
    ok, info, writeback = git_actions.perform(
        admin["id"], session, request, work, git.step, git.remote_step)
    assert (ok, writeback) == (True, True)
    assert BRANCH in info or TARGET in info
    assert git.remote_kinds == ["lookup", "lookup", "fetch"]
    fetch_call = git.remote_calls[2]
    assert fetch_call[0] == REMOTE and fetch_call[1] == "fetch"
    assert fetch_call[2] == BRANCH and fetch_call[3] is None

    argvs = list(git.local_calls)
    merges = [argv for argv in argvs if "merge" in argv]
    assert merges == [[
        "/usr/bin/git", "--no-pager", "merge", "--ff-only", "FETCH_HEAD",
    ]]
    verify_positions = [
        index for index, argv in enumerate(argvs)
        if "rev-parse" in argv and argv[-1] == "FETCH_HEAD"
    ]
    merge_position = argvs.index(merges[0])
    assert verify_positions and verify_positions[0] < merge_position


def test_pull本地内容变化必须重新批准(tmp_path):
    admin, session = admin_account()
    work = make_work(tmp_path)
    register_origin(admin["id"], session, work)
    git = FakeGit(work)
    request = GitRequest("pull", PATH, branch=BRANCH)
    assert git_actions.perform(
        admin["id"], session, request, work, git.step, git.remote_step)[0] is False
    first = approve_pending(admin["id"], session)

    (Path(work) / "README.md").write_text("changed\n", encoding="utf-8")
    ok, info, writeback = git_actions.perform(
        admin["id"], session, request, work, git.step, git.remote_step)
    assert (ok, writeback) == (False, False)
    assert "确认" in info
    pending = git_approval.pending_approvals(admin["id"], session)
    assert len(pending) == 1
    assert pending[0]["operation_digest"] != first["operation_digest"]
    assert not git.has_local("merge")

    approve_pending(admin["id"], session)
    ok, info, writeback = git_actions.perform(
        admin["id"], session, request, work, git.step, git.remote_step)
    assert (ok, writeback) == (True, True)


def test_pull本地HEAD不在目标分支拒绝(tmp_path):
    admin, session = admin_account()
    work = make_work(tmp_path)
    register_origin(admin["id"], session, work)
    git = FakeGit(work)
    git.branch = "dev"
    with pytest.raises(git_actions.ActionDenied):
        git_actions.perform(
            admin["id"], session, GitRequest("pull", PATH, branch=BRANCH),
            work, git.step, git.remote_step)
    assert git_approval.pending_approvals(admin["id"], session) == []
    assert not git.has_local("merge")


def test_pull工作区不干净拒绝(tmp_path):
    admin, session = admin_account()
    work = make_work(tmp_path)
    register_origin(admin["id"], session, work)
    git = FakeGit(work)
    git.status_raw = b" M README.md\x00"
    with pytest.raises(git_actions.ActionDenied):
        git_actions.perform(
            admin["id"], session, GitRequest("pull", PATH, branch=BRANCH),
            work, git.step, git.remote_step)
    assert git_approval.pending_approvals(admin["id"], session) == []
    assert not git.has_local("merge")


def test_工作区状态查询必须包含被忽略文件匹配():
    """普通 status 不输出 ignored；必须带 --ignored=matching 才能发现忽略文件。"""
    assert "--ignored=matching" in git_actions.STATUS_ARGV
    assert git_actions.STATUS_ARGV == (
        "/usr/bin/git",
        "--no-pager",
        "--literal-pathspecs",
        "status",
        "--porcelain=v1",
        "-z",
        "--ignored=matching",
    )


def test_pull被忽略文件也按不干净拒绝(tmp_path):
    """快进合并会覆盖忽略文件：status 带 --ignored=matching 后 !!
    条目必须和普通改动一样拒绝 pull，且不产生审批、不查远端。"""
    admin, session = admin_account()
    work = make_work(tmp_path)
    register_origin(admin["id"], session, work)
    git = FakeGit(work)
    git.ignored_status = b"!! build/output.o\x00"
    with pytest.raises(git_actions.ActionDenied):
        git_actions.perform(
            admin["id"], session, GitRequest("pull", PATH, branch=BRANCH),
            work, git.step, git.remote_step)
    assert git_approval.pending_approvals(admin["id"], session) == []
    assert git.remote_calls == []
    assert not git.has_local("merge")


def test_工作区状态出现忽略标记也拒绝(tmp_path):
    """即使 status 直接给出 !! 记录（防御性回归），也必须按不干净拒绝。"""
    admin, session = admin_account()
    work = make_work(tmp_path)
    register_origin(admin["id"], session, work)
    git = FakeGit(work)
    git.status_raw = b"!! build/output.o\x00"
    with pytest.raises(git_actions.ActionDenied):
        git_actions.perform(
            admin["id"], session, GitRequest("pull", PATH, branch=BRANCH),
            work, git.step, git.remote_step)
    assert git_approval.pending_approvals(admin["id"], session) == []


@pytest.mark.parametrize(
    "lookup",
    [
        (0, b"", False, False, False),
        (0, ("%s\trefs/heads/main" % TARGET).encode("ascii"), False, False, False),
        (0, ("%s\trefs/heads/dev\n" % TARGET).encode("ascii"), False, False, False),
        (0, ("%s\theads/main\n" % TARGET).encode("ascii"), False, False, False),
        (0, ("%s\trefs/heads/main\n%s\trefs/heads/main\n"
             % (TARGET, OTHER)).encode("ascii"), False, False, False),
        (0, b"ABCDEF0123456789ABCDEF0123456789ABCDEF01"
            b"\trefs/heads/main\n", False, False, False),
    ],
)
def test_pull远端分支不存在或输出不合法拒绝(lookup, tmp_path):
    admin, session = admin_account()
    work = make_work(tmp_path)
    register_origin(admin["id"], session, work)
    git = FakeGit(work)
    git.lookup_outcome = lookup
    with pytest.raises(git_actions.ActionDenied):
        git_actions.perform(
            admin["id"], session, GitRequest("pull", PATH, branch=BRANCH),
            work, git.step, git.remote_step)
    assert git_approval.pending_approvals(admin["id"], session) == []


def test_pull_fetch失败或超时返回失败且不合并(tmp_path):
    admin, session = admin_account()
    work = make_work(tmp_path)
    register_origin(admin["id"], session, work)
    request = GitRequest("pull", PATH, branch=BRANCH)

    for outcome in (
        (0, b"", True, False, False),
        (128, b"fatal: couldn't find remote ref main\n", False, False, False),
    ):
        git = FakeGit(work)
        assert git_actions.perform(
            admin["id"], session, request, work,
            git.step, git.remote_step)[0] is False
        approve_pending(admin["id"], session)
        git.fetch_outcome = outcome
        ok, info, writeback = git_actions.perform(
            admin["id"], session, request, work, git.step, git.remote_step)
        assert (ok, writeback) == (False, False)
        assert "失败" in info or "超时" in info
        assert not git.has_local("merge")


def test_pull_fetch后目标被移动则拒绝合并(tmp_path):
    admin, session = admin_account()
    work = make_work(tmp_path)
    register_origin(admin["id"], session, work)
    git = FakeGit(work)
    request = GitRequest("pull", PATH, branch=BRANCH)
    assert git_actions.perform(
        admin["id"], session, request, work, git.step, git.remote_step)[0] is False
    approve_pending(admin["id"], session)
    git.fetched_oid = OTHER
    with pytest.raises(git_actions.ActionDenied):
        git_actions.perform(
            admin["id"], session, request, work, git.step, git.remote_step)
    assert not git.has_local("merge")


def test_merge非快进失败返回失败不回写(tmp_path):
    admin, session = admin_account()
    work = make_work(tmp_path)
    register_origin(admin["id"], session, work)
    git = FakeGit(work)
    request = GitRequest("pull", PATH, branch=BRANCH)
    assert git_actions.perform(
        admin["id"], session, request, work, git.step, git.remote_step)[0] is False
    approve_pending(admin["id"], session)
    git.merge_outcome = (
        128, b"fatal: Not possible to fast-forward, aborting.\n",
        False, False, False,
    )
    ok, info, writeback = git_actions.perform(
        admin["id"], session, request, work, git.step, git.remote_step)
    assert (ok, writeback) == (False, False)
    assert "失败" in info


def test_副本链接和嵌套git拒绝绑定摘要(tmp_path):
    admin, session = admin_account()
    work = make_work(tmp_path)
    register_origin(admin["id"], session, work)
    request = GitRequest("pull", PATH, branch=BRANCH)

    link = os.path.join(work, "link")
    make_symlink("README.md", link)
    git = FakeGit(work)
    with pytest.raises(git_actions.ActionDenied):
        git_actions.perform(
            admin["id"], session, request, work, git.step, git.remote_step)
    assert git_approval.pending_approvals(admin["id"], session) == []
    os.remove(link)

    nested = os.path.join(work, "src", ".git")
    os.mkdir(nested)
    git = FakeGit(work)
    with pytest.raises(git_actions.ActionDenied):
        git_actions.perform(
            admin["id"], session, request, work, git.step, git.remote_step)
    assert git_approval.pending_approvals(admin["id"], session) == []


# ------------------------------------------------------------------ push


def test_push待批只查询不推送且要求管理员(tmp_path):
    admin, session = admin_account()
    work = make_work(tmp_path)
    register_origin(admin["id"], session, work)
    git = FakeGit(work)
    request = GitRequest("push", PATH, branch=BRANCH)
    ok, info, writeback = git_actions.perform(
        admin["id"], session, request, work, git.step, git.remote_step)
    assert (ok, writeback) == (False, False)
    assert "确认" in info
    assert git.remote_kinds == ["lookup"]
    summary = approve_pending(admin["id"], session)
    assert summary["head"] == HEAD and summary["target"] == TARGET


def test_push成功传递审批三元组且不强制不重试(tmp_path):
    admin, session = admin_account()
    work = make_work(tmp_path)
    register_origin(admin["id"], session, work)
    git = FakeGit(work)
    request = GitRequest("push", PATH, branch=BRANCH)
    assert git_actions.perform(
        admin["id"], session, request, work, git.step, git.remote_step)[0] is False
    approve_pending(admin["id"], session)
    ok, info, writeback = git_actions.perform(
        admin["id"], session, request, work, git.step, git.remote_step)
    assert (ok, writeback) == (True, False)
    push_calls = [call for call in git.remote_calls if call[1] == "push"]
    assert len(push_calls) == 1
    remote, kind, branch, approved = push_calls[0]
    assert remote == REMOTE
    assert kind == "push"
    assert branch == BRANCH
    assert approved == (TARGET, HEAD, BRANCH)
    assert not git.has_local("push")

    again = git_actions.perform(
        admin["id"], session, request, work, git.step, git.remote_step)
    assert again[0] is False and again[2] is False
    assert len([call for call in git.remote_calls if call[1] == "push"]) == 1


def test_push需要当前远端写权限(tmp_path):
    admin, session = admin_account()
    work = make_work(tmp_path)
    register_origin(admin["id"], session, work)
    execution_policy.admin_update(
        admin["id"], {"role_defaults": {"admin": {"git_remote_write": False}}})
    git = FakeGit(work)
    with pytest.raises(git_actions.ActionDenied):
        git_actions.perform(
            admin["id"], session, GitRequest("push", PATH, branch=BRANCH),
            work, git.step, git.remote_step)
    assert git.remote_calls == []
    assert git_approval.pending_approvals(admin["id"], session) == []


def test_push远端分支不存在拒绝(tmp_path):
    admin, session = admin_account()
    work = make_work(tmp_path)
    register_origin(admin["id"], session, work)
    git = FakeGit(work)
    git.lookup_outcome = (0, b"", False, False, False)
    with pytest.raises(git_actions.ActionDenied):
        git_actions.perform(
            admin["id"], session, GitRequest("push", PATH, branch=BRANCH),
            work, git.step, git.remote_step)
    assert git_approval.pending_approvals(admin["id"], session) == []


def test_push目标变化必须重新批准(tmp_path):
    admin, session = admin_account()
    work = make_work(tmp_path)
    register_origin(admin["id"], session, work)
    git = FakeGit(work)
    request = GitRequest("push", PATH, branch=BRANCH)
    assert git_actions.perform(
        admin["id"], session, request, work, git.step, git.remote_step)[0] is False
    first = approve_pending(admin["id"], session)
    git.remote_oid = OTHER
    ok, info, writeback = git_actions.perform(
        admin["id"], session, request, work, git.step, git.remote_step)
    assert (ok, writeback) == (False, False)
    pending = git_approval.pending_approvals(admin["id"], session)
    assert len(pending) == 1
    assert pending[0]["operation_digest"] != first["operation_digest"]
    assert pending[0]["target"] == OTHER
    assert not [call for call in git.remote_calls if call[1] == "push"]


def test_push失败不重试也不回写(tmp_path):
    admin, session = admin_account()
    work = make_work(tmp_path)
    register_origin(admin["id"], session, work)
    request = GitRequest("push", PATH, branch=BRANCH)
    for outcome in (
        (1, b"! [rejected] main -> main (non-fast-forward)\n",
         False, False, False),
        (0, b"", False, False, True),
    ):
        git = FakeGit(work)
        assert git_actions.perform(
            admin["id"], session, request, work,
            git.step, git.remote_step)[0] is False
        approve_pending(admin["id"], session)
        git.push_outcome = outcome
        ok, info, writeback = git_actions.perform(
            admin["id"], session, request, work, git.step, git.remote_step)
        assert (ok, writeback) == (False, False)
        assert "失败" in info or "取消" in info
        assert len([call for call in git.remote_calls if call[1] == "push"]) == 1


# ------------------------------------------------------------------ restore


def test_restore固定argv恢复HEAD已跟踪文件(tmp_path):
    user, session = user_account()
    work = make_work(tmp_path)
    git = FakeGit(work)
    request = GitRequest("restore", PATH, files=("src/app.py", "README.md"))
    ok, info, writeback = git_actions.perform(
        user["id"], session, request, work, git.step, git.remote_step)
    assert (ok, writeback) == (False, False)
    assert "确认" in info
    summary = approve_pending(user["id"], session)
    assert summary["action"] == "restore"
    assert summary["remote"] is None and summary["branch"] is None
    assert summary["head"] == HEAD and summary["target"] == HEAD
    assert summary["files"] == ["README.md", "src/app.py"]
    assert len(summary["worktree_digest"]) == 64

    ok, info, writeback = git_actions.perform(
        user["id"], session, request, work, git.step, git.remote_step)
    assert (ok, writeback) == (True, True)
    assert "2" in info
    restores = git.local_with("restore")
    assert restores == [[
        "/usr/bin/git", "--no-pager", "--literal-pathspecs", "restore",
        "--source=HEAD", "--worktree", "--", "README.md", "src/app.py",
    ]]


@pytest.mark.parametrize(
    "files",
    [
        (),
        (),
        ("notes.txt",),
        ("../escape.py",),
        ("/abs.py",),
        (".git/config",),
        ("a\\b.py",),
        ("-x.py",),
        (None,),
        123,
        "README.md",
    ],
)
def test_restore只允许合法文件列表(files, tmp_path):
    user, session = user_account()
    work = make_work(tmp_path)
    git = FakeGit(work)
    with pytest.raises(git_actions.ActionDenied):
        git_actions.perform(
            user["id"], session, GitRequest("restore", PATH, files=files),
            work, git.step, git.remote_step)
    assert git_approval.pending_approvals(user["id"], session) == []


def test_restore拒绝HEAD未跟踪文件(tmp_path):
    user, session = user_account()
    work = make_work(tmp_path)
    git = FakeGit(work)
    git.tracked = (b"README.md",)
    with pytest.raises(git_actions.ActionDenied):
        git_actions.perform(
            user["id"], session,
            GitRequest("restore", PATH, files=("src/app.py",)),
            work, git.step, git.remote_step)
    assert git_approval.pending_approvals(user["id"], session) == []


def test_restore读不到HEAD时拒绝(tmp_path):
    user, session = user_account()
    work = make_work(tmp_path)
    git = FakeGit(work)
    git.head = None
    with pytest.raises(git_actions.ActionDenied):
        git_actions.perform(
            user["id"], session,
            GitRequest("restore", PATH, files=("README.md",)),
            work, git.step, git.remote_step)
    assert git_approval.pending_approvals(user["id"], session) == []


def test_restore摘要绑定文件内容变化后重批(tmp_path):
    user, session = user_account()
    work = make_work(tmp_path)
    git = FakeGit(work)
    request = GitRequest("restore", PATH, files=("README.md", "src/app.py"))
    assert git_actions.perform(
        user["id"], session, request, work, git.step, git.remote_step)[0] is False
    first = approve_pending(user["id"], session)

    (Path(work) / "README.md").write_text("changed\n", encoding="utf-8")
    ok, info, writeback = git_actions.perform(
        user["id"], session, request, work, git.step, git.remote_step)
    assert (ok, writeback) == (False, False)
    pending = git_approval.pending_approvals(user["id"], session)
    assert len(pending) == 1
    assert pending[0]["operation_digest"] != first["operation_digest"]

    approve_pending(user["id"], session)
    ok, info, writeback = git_actions.perform(
        user["id"], session, request, work, git.step, git.remote_step)
    assert (ok, writeback) == (True, True)


def test_restore文件被替换为链接时拒绝(tmp_path):
    user, session = user_account()
    work = make_work(tmp_path)
    readme = Path(work) / "README.md"
    os.remove(readme)
    make_symlink("/etc/passwd", str(readme))
    git = FakeGit(work)
    with pytest.raises(git_actions.ActionDenied):
        git_actions.perform(
            user["id"], session,
            GitRequest("restore", PATH, files=("README.md",)),
            work, git.step, git.remote_step)
    assert git_approval.pending_approvals(user["id"], session) == []


def test_restore执行失败返回失败不回写(tmp_path):
    user, session = user_account()
    work = make_work(tmp_path)
    git = FakeGit(work)
    request = GitRequest("restore", PATH, files=("README.md",))
    assert git_actions.perform(
        user["id"], session, request, work, git.step, git.remote_step)[0] is False
    approve_pending(user["id"], session)
    git.restore_outcome = (1, b"error: path 'README.md' is unmerged\n",
                           False, False, False)
    ok, info, writeback = git_actions.perform(
        user["id"], session, request, work, git.step, git.remote_step)
    assert (ok, writeback) == (False, False)
    assert "失败" in info


# ------------------------------------------------ 回调结果与受限状态


def test_本地执行结果格式不合法拒绝(tmp_path):
    admin, session = admin_account()
    work = make_work(tmp_path)
    register_origin(admin["id"], session, work)

    class BadStep:
        def __call__(self, argv):
            return (0, "not-bytes", False, False, False)

    git = FakeGit(work)
    with pytest.raises(git_actions.ActionDenied):
        git_actions.perform(
            admin["id"], session, GitRequest("pull", PATH, branch=BRANCH),
            work, BadStep(), git.remote_step)


def test_远端执行结果格式不合法拒绝(tmp_path):
    admin, session = admin_account()
    work = make_work(tmp_path)
    register_origin(admin["id"], session, work)

    class BadRemote:
        def __call__(self, remote, kind, branch, *, approved_update=None):
            return None

    git = FakeGit(work)
    with pytest.raises(git_actions.ActionDenied):
        git_actions.perform(
            admin["id"], session, GitRequest("pull", PATH, branch=BRANCH),
            work, git.step, BadRemote())


def test_远端查询超时或截断返回失败(tmp_path):
    admin, session = admin_account()
    work = make_work(tmp_path)
    register_origin(admin["id"], session, work)
    for outcome in (
        (0, b"", False, True, False),
        (0, b"", False, False, True),
    ):
        git = FakeGit(work)
        git.lookup_outcome = outcome
        ok, info, writeback = git_actions.perform(
            admin["id"], session, GitRequest("pull", PATH, branch=BRANCH),
            work, git.step, git.remote_step)
        assert (ok, writeback) == (False, False)
        assert "输出" in info or "取消" in info
    assert git_approval.pending_approvals(admin["id"], session) == []
