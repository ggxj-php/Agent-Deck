"""端到端验收：唯一 Git 工具 → 一次性审批 → 隔离单元里的真实 Git / 回环桥 / GitBroker。

team task-51（``tests/test_git_integration.py``，红灯先行，由主会话代跑）::

    pytest -q tests/test_git_integration.py

本文件只验收**接线完成后的完整链路**，不实现任何功能：

- 真实 systemd 临时单元（root + 可执行 tmpfs 副本区），沿用
  ``tests/test_git_tool.py`` 的 ``TAFFY_EXEC_TEST_BASE`` / ``TAFFY_EXEC_MODE=systemd``
  约定；环境不满足时明确 skip，不用 mock 冒充隔离环境；
- 真实隔离账号（``auth.create_user``）、真实会话（``store.create``）、真实
  ``execution_policy`` 与真实 ``git_approval`` 内存状态。审批决定只调用
  ``git_approval.decide_approval(owner, session, approval_id, approved)``：这是未来
  受鉴权 Web 端点的语义，模型参数里没有任何「已批准」入口；
- 真实 Git 二进制在临时单元里执行；远端步骤经 ``egress_bridge.py`` 回环桥
  （127.0.0.1:18080）交给任务专属 ``GitBroker``，再向上游转发；
- **唯一**允许替身的地方是 ``GitBroker._call_upstream``（类级 monkeypatch）：返回
  合成的 pkt-line advertisement / report-status，完全拦截真实网络。绝不访问真实
  远端、不做外部推送、不读真实凭据；凭据文件是临时目录里的合成内容。

活动契约（模型只能这样调用）::

    git(action="remote",  path="demo", url="https://github.com/fixture/test.git")
    git(action="pull",    path="demo", branch="main")    # 不传 url
    git(action="push",    path="demo", branch="main")    # 不传 url；仅管理员
    git(action="restore", path="demo", files=["hello.txt"])

remote / pull / push / restore 第一次调用只登记待确认审批并返回非成功结果；用户在
网页端确认（本测试直接调用 ``git_approval.decide_approval``）后，模型用**同样参数
再次调用**，运行时重新构造 Operation、重新计算摘要并一次性消费，只有消费成功才
执行真实 Git。

两组验收：

1. restore：init + commit 后改动文件 → 申请确认 → 错误会话不能决定 → 正确会话批准
   → 确认后内容又被改动，旧批准不得被消费（必须重新申请）→ 重新批准后才恢复；
2. 管理员 remote(url) 确认、pull(main) 与 push(main) 审批：remote 只登记受信远端、
   不联网；pull/push 批准前只做 lookups（绝不 POST），批准后真实 Git 经回环桥与
   ``GitBroker`` 执行，push 恰好一次 receive-pack POST 并返回 ``unpack ok`` /
   ``ok refs/heads/main``。

凭据口径（与重构后的 ``GitBroker._credential_allowed`` 一致）：

- 公开分支发现 / lookup **一律匿名**：即使合成凭据文件存在，也不读、不带
  ``Authorization``；
- fetch 只有**消费过 pull 审批**的调用才带凭据（``approved_read=True``）；
- push 的 receive-pack advertisement 与 POST 只有**消费过 push 审批**
  （``approved_update``）才带凭据；
- 测试唯一改的 ``GitBroker._call_upstream`` 伪造上游会记录 broker 实际传入的
  ``credential``，用来断言上面的匿名 / 凭据边界；凭据绝不回显进工具结果。
- 成功判定从严：结果里出现「错误 / 失败 / 确认 / 审批 / 取消 / 超时 / 拒绝」等
  一律不算成功；push 只认「已推送」回执。断言失败诊断只输出计数、方法和服务名，
  不打印合成凭据或原始请求体。

红灯原因：``deck/git_runtime.py`` 尚未把审批动作交给 ``deck/git_actions.py`` 编排，
也没有接上 ``deck/git_transport.broker_step`` 的 remote_step，``GitBroker`` 还不认
``approved_read``；因此四个审批动作当前在 ``build_argv`` 就被拒绝。接线完成后本
文件应转绿，除非实现违反上面的契约。
"""
import base64
import importlib
import json
import os
import pathlib

import pytest

from deck import (
    auth,
    db,
    execution,
    execution_policy,
    git_approval,
    git_broker,
    git_store,
    sandbox,
    settings,
    store,
)
from deck.tools import git_tool

PROJECT = "demo"
BRANCH = "main"
REMOTE = "https://github.com/fixture/test.git"
CREDENTIAL_TEXT = "fixture-user:fixture-secret"

ADMIN_ID = 0
SESSION_ID = ""
SECOND_SESSION_ID = ""


# ---------------------------------------------------------------- 测试环境


def _write_credential(directory):
    """合成凭据文件：文件名必须与 ``GitBroker.credential_path`` 完全一致。"""
    path = pathlib.Path(git_broker.credential_path(str(directory), ADMIN_ID, REMOTE))
    path.write_bytes((CREDENTIAL_TEXT + "\n").encode("utf-8"))
    os.chmod(path, 0o600)


@pytest.fixture(autouse=True)
def workspace(tmp_path, monkeypatch):
    """每个用例独立 workspace / 临时账号库 / Git 托管存储 / 副本区 / 合成凭据。

    身份、会话与审批状态必须在进入时清空：旧用例可能残留 owner / session，
    ``git_approval`` 是单进程内存状态，reload 模拟干净进程。
    """
    global ADMIN_ID, SESSION_ID, SECOND_SESSION_ID
    sandbox.set_owner(None)
    sandbox.set_session(None)
    monkeypatch.setattr(settings, "SETTINGS_PATH", str(tmp_path / "admin.json"))
    monkeypatch.setattr(settings, "_cache", None)
    monkeypatch.setattr(sandbox, "WORKSPACE", str(tmp_path / "workspace"))
    os.makedirs(sandbox.WORKSPACE, exist_ok=True)
    monkeypatch.setattr(db, "DB_PATH", str(tmp_path / "git-integration.db"))
    monkeypatch.setattr(db, "_ready", False)
    monkeypatch.setattr(auth, "hash_password", lambda password: "test$" + password)
    monkeypatch.setattr(execution_policy, "_initialized", set())
    monkeypatch.delenv("INVOCATION_ID", raising=False)
    importlib.reload(git_approval)
    db.init()

    admin, err = auth.create_user("gitadmin", "password123", is_admin=True)
    assert not err, err
    ADMIN_ID = admin["id"]
    SESSION_ID = store.create(ADMIN_ID)["id"]
    SECOND_SESSION_ID = store.create(ADMIN_ID)["id"]

    base = pathlib.Path(os.environ.get("TAFFY_EXEC_TEST_BASE") or (tmp_path / "exec-base"))
    base.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("TAFFY_EXEC_MODE", "systemd")
    monkeypatch.setenv("TAFFY_EXEC_BASE", str(base))
    monkeypatch.setenv("TAFFY_EXEC_UID_MIN", "200000")
    monkeypatch.setenv("TAFFY_EXEC_UID_MAX", "200999")
    monkeypatch.setenv("TAFFY_EXEC_UID_REGISTRY", str(tmp_path / "exec-uids.json"))
    monkeypatch.setenv("TAFFY_GIT_STORE", str(tmp_path / "git-store"))

    credential_dir = tmp_path / "credentials"
    credential_dir.mkdir()
    monkeypatch.setenv(git_broker.CREDENTIAL_ENV, str(credential_dir))
    _write_credential(credential_dir)

    yield tmp_path
    sandbox.set_owner(None)
    sandbox.set_session(None)
    importlib.reload(git_approval)
    monkeypatch.setattr(db, "_ready", False)


def _need_isolation():
    ready, reason = execution.probe()
    if not ready:
        pytest.skip(
            "隔离执行环境不可用（需要 root + systemd + 可执行 tmpfs 副本区）：%s" % reason)


# ---------------------------------------------------------------- 工具调用与审批


def _call(action, path=PROJECT, *, session=None, **kwargs):
    """以服务端登录身份 + 会话调用唯一 git 工具，结束后清空身份。"""
    sandbox.set_owner(ADMIN_ID)
    sandbox.set_session(SESSION_ID if session is None else session)
    try:
        return git_tool.git(action, path, **kwargs)
    finally:
        sandbox.set_owner(None)
        sandbox.set_session(None)


# 工具结果里出现这些词就绝不算成功：待确认审批、执行失败、取消都不是成功。
_NOT_SUCCESS_MARKERS = (
    "错误",
    "失败",
    "确认",
    "审批",
    "取消",
    "超时",
    "超限",
    "超过限制",
    "拒绝",
    "不可用",
    "未授权",
)


def _ok(text):
    """严格成功判定：空串、错误 / 失败 / 待确认审批 / 取消等一律不算成功。"""
    if not isinstance(text, str) or not text.strip():
        return False
    return not any(marker in text for marker in _NOT_SUCCESS_MARKERS)


def _pending(action=None):
    pending = git_approval.pending_approvals(ADMIN_ID, SESSION_ID)
    if action is not None:
        pending = [item for item in pending if item["action"] == action]
    return pending


def _begin_approval(out, action):
    """断言工具这次只提交了待确认审批，返回该审批的公开摘要。"""
    assert isinstance(out, str) and "确认" in out, out
    pending = _pending(action)
    assert len(pending) == 1, pending
    return pending[0]


def _approve(action):
    """模拟真实用户在受鉴权 Web 端点里确认：只走公开的 decide_approval。"""
    pending = _pending(action)
    assert len(pending) == 1, pending
    summary = git_approval.decide_approval(
        ADMIN_ID, SESSION_ID, pending[0]["approval_id"], True)
    assert summary["status"] == "approved"
    return summary


# ---------------------------------------------------------------- 托管仓库读取


def _store_head(project=PROJECT):
    """从服务端托管副本读取当前 ``refs/heads/main`` 的完整 OID（测试用真实 Git 结果）。"""
    root = pathlib.Path(git_store.store_root())
    index = json.loads(
        (root / str(ADMIN_ID) / "index.json").read_text(encoding="utf-8"))
    entry = index["repos"][git_store._session_key(project, SESSION_ID)]
    version = root / str(ADMIN_ID) / entry["id"] / entry["dir"]
    ref = version / "refs" / "heads" / BRANCH
    if ref.is_file():
        return ref.read_text(encoding="ascii").strip()
    packed = version / "packed-refs"
    if packed.is_file():
        for line in packed.read_text(encoding="utf-8").splitlines():
            fields = line.split()
            if len(fields) == 2 and fields[1] == "refs/heads/" + BRANCH:
                return fields[0]
    head = (version / "HEAD").read_text(encoding="ascii").strip()
    if head.startswith("ref: "):
        nested = version.joinpath(*head[5:].split("/"))
        if nested.is_file():
            return nested.read_text(encoding="ascii").strip()
    if len(head) in (40, 64):
        return head
    raise AssertionError("无法从托管仓库读取 %r 的 HEAD" % BRANCH)


# ---------------------------------------------------------------- 合成 smart HTTP

# v0 advertisement：Git 只认固定本地 URL，服务端返回真实的 refs/heads/<branch> OID。
_UPLOAD_CAPS = (
    "multi_ack_detailed thin-pack no-progress include-tag "
    "symref=HEAD:refs/heads/main object-format=sha1"
)
_RECEIVE_CAPS = "report-status delete-refs ofs-delta object-format=sha1"


def _pkt(payload):
    assert len(payload) <= 0xFFFF - 4
    return b"%04x" % (len(payload) + 4) + payload


def _advertisement(service, oid):
    """``<service>\n`` + flush + 一条 ref 行 + flush 的 pkt-line advertisement。"""
    caps = _UPLOAD_CAPS if service == "git-upload-pack" else _RECEIVE_CAPS
    header = _pkt(("# service=%s\n" % service).encode("ascii"))
    ref = (oid + " refs/heads/" + BRANCH + "\x00" + caps + "\n").encode("ascii")
    return header + b"0000" + _pkt(ref) + b"0000"


def _report_status():
    """receive-pack POST 的 report-status：unpack ok + ok refs/heads/main。"""
    return (
        _pkt(b"unpack ok\n")
        + _pkt(("ok refs/heads/" + BRANCH + "\n").encode("ascii"))
        + b"0000"
    )


def _basic_credential():
    token = base64.b64encode(CREDENTIAL_TEXT.encode("utf-8")).decode("ascii")
    return "Basic " + token


def _is_expected_credential(value):
    """只返回布尔：断言失败时不把模拟凭据的基串打印到诊断里。"""
    return value == _basic_credential()


def _is_anonymous(item):
    return item["credential"] is None


def _leaks_secret(text):
    """工具结果是否回显合成 secret：只返回布尔，失败诊断里不打印 secret。"""
    return CREDENTIAL_TEXT.split(":", 1)[1] in text


def _assert_anonymous(requests):
    """公开分支发现 / 未批准的请求必须完全匿名（合成凭据文件始终存在）。"""
    for item in requests:
        assert _is_anonymous(item), (
            "lookup / 未批准请求不得携带凭据：%r"
            % ((item["method"], item["service"]),))


class FakeUpstream:
    """只替换宿主侧上游转发：Git、回环桥、GitBroker 全是真的，真实网络被拦死。

    用合成已存在本地 base OID 构造 advertisement：远端 ``refs/heads/main`` 就指向
    本地已有提交，因此 pull（已同步目标）不需要 pack；push 的目标是同一 base 的子
    提交，receive-pack 返回合成的 report-status。
    """

    def __init__(self, base_oid):
        self.base_oid = base_oid
        self.requests = []

    def record_and_reply(self, request, policy, credential, deadline, push):
        """匹配重构后的 ``_call_upstream(request, policy, credential, deadline, push)``。"""
        self.requests.append({
            "method": request.method,
            "service": request.service,
            "body": request.body,
            "policy": policy,
            "credential": credential,
            "deadline": deadline,
            "push": push,
        })
        if request.method == "GET":
            return (
                _advertisement(request.service, self.base_oid),
                "application/x-%s-advertisement" % request.service,
            )
        assert request.service == "git-receive-pack", (
            "已同步目标不应 POST upload-pack：%r" % (request.service,))
        return _report_status(), "application/x-git-receive-pack-result"

    def posts(self):
        return [item for item in self.requests if item["method"] == "POST"]

    def service_set(self):
        return {item["service"] for item in self.requests}


def _first_push_command(body):
    """解析 receive-pack 正文第一条 pkt-line：old_oid new_oid refs/heads/<branch>。"""
    assert len(body) >= 4, body
    size = int(body[:4], 16)
    assert 12 <= size <= len(body), (size, len(body))
    payload = body[4:size]
    command, _separator, _caps = payload.partition(b"\x00")
    old_oid, new_oid, ref = command.decode("ascii").split(" ")
    return old_oid, new_oid, ref


# ---------------------------------------------------------------- 一：restore


def test_restore_需真实审批_错误会话不能决定_内容变更后必须重批():
    """restore 绑定身份 / 会话 / HEAD / 文件内容，批准一次性且内容变化即失效。"""
    _need_isolation()
    root = pathlib.Path(sandbox.user_workspace(ADMIN_ID, session_id=SESSION_ID))
    project = root / PROJECT
    project.mkdir()
    hello = project / "hello.txt"
    hello.write_text("one\n", encoding="utf-8")

    assert _ok(_call("init", PROJECT)), "init 失败"
    assert _ok(_call("commit", PROJECT, message="初始提交")), "首次提交失败"
    head_oid = _store_head()
    assert len(head_oid) in (40, 64), head_oid

    # 改动工作区文件后申请恢复：第一次调用只登记审批，绝不改动文件。
    hello.write_text("working-tree-dirty\n", encoding="utf-8")
    out = _call("restore", PROJECT, files=["hello.txt"])
    first = _begin_approval(out, "restore")
    assert first["path"] == PROJECT
    assert first["files"] == ["hello.txt"]
    assert first["head"] == head_oid and first["target"] == head_oid
    assert first["remote"] is None and first["branch"] is None
    assert hello.read_text(encoding="utf-8") == "working-tree-dirty\n", "批准前不得恢复"

    # 错误会话（同账号的另一个真实会话）不能代替用户决定。
    with pytest.raises(git_approval.ApprovalDenied):
        git_approval.decide_approval(
            ADMIN_ID, SECOND_SESSION_ID, first["approval_id"], True)
    assert [item["approval_id"] for item in _pending("restore")] == [
        first["approval_id"]]
    assert hello.read_text(encoding="utf-8") == "working-tree-dirty\n"

    # 正确会话确认后，内容又被改动：旧批准不得被消费，必须重新申请。
    git_approval.decide_approval(ADMIN_ID, SESSION_ID, first["approval_id"], True)
    assert _pending() == []
    hello.write_text("changed-after-approval\n", encoding="utf-8")
    out = _call("restore", PROJECT, files=["hello.txt"])
    assert hello.read_text(encoding="utf-8") == "changed-after-approval\n", (
        "确认后内容变化仍被恢复：旧批准被消费")
    second = _begin_approval(out, "restore")
    assert second["approval_id"] != first["approval_id"]
    assert second["operation_digest"] != first["operation_digest"]
    assert second["worktree_digest"] != first["worktree_digest"]
    # 旧批准没有被偷偷消费：仍可按旧摘要一次性消费掉（只说明工具没有动它）。
    assert git_approval.consume_approval(
        ADMIN_ID, SESSION_ID, first["operation_digest"]) is True

    # 重新批准后，第二次同样参数的调用才真正执行 restore 并写回工作区。
    git_approval.decide_approval(ADMIN_ID, SESSION_ID, second["approval_id"], True)
    out = _call("restore", PROJECT, files=["hello.txt"])
    assert _ok(out), out
    assert hello.read_text(encoding="utf-8") == "one\n"
    assert _pending() == []
    # 第二次批准在执行前被一次性消费，不能重放。
    assert git_approval.consume_approval(
        ADMIN_ID, SESSION_ID, second["operation_digest"]) is False


# ------------------------------------------------------- 二：remote / pull / push


def test_管理员remote_pull_push_经真实回环桥与GitBroker(monkeypatch):
    """remote 确认绑定 origin；pull/push 批准前不 POST，批准后真实 Git 只 POST 一次。"""
    _need_isolation()
    root = pathlib.Path(sandbox.user_workspace(ADMIN_ID, session_id=SESSION_ID))
    project = root / PROJECT
    project.mkdir()
    hello = project / "hello.txt"
    hello.write_text("one\n", encoding="utf-8")
    assert _ok(_call("init", PROJECT)), "init 失败"
    assert _ok(_call("commit", PROJECT, message="初始提交")), "首次提交失败"
    base_oid = _store_head()

    upstream = FakeUpstream(base_oid)
    # 唯一替身：宿主侧上游转发。Git 仍经回环桥连真实 GitBroker，真实网络被拦死。
    monkeypatch.setattr(
        git_broker.GitBroker, "_call_upstream", upstream.record_and_reply)

    # --- remote(url)：管理员确认后只在服务端登记受信 origin，不联网、不写远端 ---
    out = _call("remote", PROJECT, url=REMOTE)
    remote_summary = _begin_approval(out, "remote")
    assert remote_summary["remote"] == REMOTE
    assert remote_summary["branch"] is None
    assert len(upstream.requests) == 0, (
        "remote 只登记绑定，不做任何远端请求（当前 %d 次）" % len(upstream.requests))
    assert len(upstream.posts()) == 0, (
        "remote 批准前不得 POST（当前 %d 次）" % len(upstream.posts()))
    _approve("remote")
    out = _call("remote", PROJECT, url=REMOTE)
    assert _ok(out) and REMOTE in out, out
    assert len(upstream.requests) == 0, (
        "remote 登记不应产生远端请求（当前 %d 次）" % len(upstream.requests))
    assert len(upstream.posts()) == 0, (
        "remote 不写远端（当前 POST %d 次）" % len(upstream.posts()))
    assert _pending() == []
    assert git_approval.consume_approval(
        ADMIN_ID, SESSION_ID, remote_summary["operation_digest"]) is False

    # --- pull(main)：批准前只 lookup（GET advertisement），匿名且绝不 POST ---
    pull_request_start = len(upstream.requests)
    out = _call("pull", PROJECT, branch=BRANCH)
    pull_summary = _begin_approval(out, "pull")
    assert pull_summary["remote"] == REMOTE
    assert pull_summary["branch"] == BRANCH
    assert pull_summary["head"] == base_oid
    assert pull_summary["target"] == base_oid
    assert len(upstream.posts()) == 0, (
        "批准前不得 POST（当前 %d 次）" % len(upstream.posts()))
    lookup_phase = upstream.requests[pull_request_start:]
    assert lookup_phase, "pull 审批前应先 lookup 远端分支"
    assert all(item["method"] == "GET" for item in lookup_phase)
    _assert_anonymous(lookup_phase)

    pull_execute_start = len(upstream.requests)
    _approve("pull")
    out = _call("pull", PROJECT, branch=BRANCH)
    assert _ok(out), out
    assert hello.read_text(encoding="utf-8") == "one\n"
    # 同一已同步目标（advertisement 的 main 就是本地 base）不需要 pack。
    assert len(upstream.posts()) == 0, (
        "已同步目标不应 POST（当前 %d 次）" % len(upstream.posts()))
    assert _pending() == []
    execute_phase = upstream.requests[pull_execute_start:]
    assert execute_phase, "批准后应 fetch"
    _assert_anonymous(execute_phase[:-1])          # 执行前的 lookup 仍然匿名
    fetch_request = execute_phase[-1]
    assert fetch_request["method"] == "GET"
    assert fetch_request["service"] == "git-upload-pack"
    assert fetch_request["push"] is False
    assert _is_expected_credential(fetch_request["credential"]), (
        "已消费 pull 审批的 fetch 才允许带凭据")
    # pull 批准在执行 fetch 前被一次性消费，不能重放。
    assert git_approval.consume_approval(
        ADMIN_ID, SESSION_ID, pull_summary["operation_digest"]) is False

    # --- push(main)：本地新提交；批准前绝不 POST，批准后恰好一次 receive-pack POST ---
    hello.write_text("two\n", encoding="utf-8")
    assert _ok(_call("add", PROJECT, files=["hello.txt"]))
    assert _ok(_call("commit", PROJECT, message="第二次提交"))
    new_oid = _store_head()
    assert new_oid != base_oid
    assert len(upstream.posts()) == 0, (
        "提交不产生远端请求（当前 POST %d 次）" % len(upstream.posts()))

    push_request_start = len(upstream.requests)
    out = _call("push", PROJECT, branch=BRANCH)
    push_summary = _begin_approval(out, "push")
    assert push_summary["remote"] == REMOTE
    assert push_summary["branch"] == BRANCH
    assert push_summary["head"] == new_oid
    assert push_summary["target"] == base_oid
    assert len(upstream.posts()) == 0, (
        "批准前不得 POST（当前 %d 次）" % len(upstream.posts()))
    lookup_phase = upstream.requests[push_request_start:]
    assert lookup_phase, "push 审批前应先 lookup 远端分支"
    assert all(item["method"] == "GET" for item in lookup_phase)
    _assert_anonymous(lookup_phase)

    push_execute_start = len(upstream.requests)
    _approve("push")
    out = _call("push", PROJECT, branch=BRANCH)
    # 成功回执只认「已推送」；失败 / 待确认审批文案（即使不带「错误」前缀）不算成功。
    assert "已推送" in out, out
    posts = upstream.posts()
    assert len(posts) == 1, "receive-pack POST 次数=%d" % len(posts)

    # 批准后真实 push 恰好一次 receive-pack POST；lookup 仍匿名，只有 receive-pack
    # 的 advertisement / POST 才允许带「已消费 push 审批」的凭据。
    execute_phase = upstream.requests[push_execute_start:]
    upload_phase = [
        item for item in execute_phase if item["service"] == "git-upload-pack"]
    receive_phase = [
        item for item in execute_phase if item["service"] == "git-receive-pack"]
    assert upload_phase, "push 执行前仍要 lookup"
    _assert_anonymous(upload_phase)
    assert [item["method"] for item in receive_phase] == ["GET", "POST"], (
        "receive-pack 请求方法=%r" % [item["method"] for item in receive_phase])
    assert all(_is_expected_credential(item["credential"])
               for item in receive_phase), (
        "已消费 push 审批的 receive-pack 广告与 POST 才允许带凭据")
    assert [item["push"] for item in receive_phase] == [False, True]
    assert _pending() == []
    # push 批准在执行 receive-pack 前被一次性消费，不能重放。
    assert git_approval.consume_approval(
        ADMIN_ID, SESSION_ID, push_summary["operation_digest"]) is False

    old_oid, pushed_oid, ref = _first_push_command(posts[0]["body"])
    assert old_oid == base_oid
    assert pushed_oid == new_oid
    assert ref == "refs/heads/main"

    # 合成凭据只在宿主侧用于上游 Authorization，绝不回显给模型。
    assert _is_expected_credential(posts[0]["credential"]), (
        "推送 POST 未使用已消费审批的合成凭据")
    assert posts[0]["push"] is True
    assert posts[0]["policy"].is_admin is True
    assert not _leaks_secret(out), "工具结果回显了模拟凭据"
    # 真实 Git 确实经回环桥访问了两种 smart HTTP 服务。
    assert upstream.service_set() == {"git-upload-pack", "git-receive-pack"}
    assert any(item["method"] == "GET" and item["service"] == "git-receive-pack"
               for item in upstream.requests)


# ---------------------------------------------------------------- 契约与红灯锚点


def test_审批动作参数契约_缺参数与越权字段被拒绝():
    """模型只能给结构化参数：pull/push 必须 branch 且不传 url；restore 必须 files。"""
    assert _call("pull", PROJECT).startswith("错误")
    assert _call("pull", PROJECT, branch=BRANCH, url=REMOTE).startswith("错误")
    assert _call("push", PROJECT).startswith("错误")
    assert _call("push", PROJECT, branch=BRANCH, url=REMOTE).startswith("错误")
    assert _call("restore", PROJECT).startswith("错误")
    assert _call("restore", PROJECT, files=[]).startswith("错误")
    assert _call("remote", PROJECT).startswith("错误")
    assert _call("remote", PROJECT, url=REMOTE, branch=BRANCH).startswith("错误")

    # 审批只能由 Web 会话决定：唯一 git 工具不接受任何「已批准」参数。
    with pytest.raises(TypeError):
        git_tool.git("restore", PROJECT, files=["hello.txt"], approved=True)
    with pytest.raises(TypeError):
        git_tool.git("push", PROJECT, branch=BRANCH, approval_id="x" * 32)


def test_审批动作必须进入执行编排而不是被协议层直拒():
    """红灯锚点：四个审批动作现在在 build_argv 就被拒，说明编排尚未接线。"""
    outs = {
        "restore": _call("restore", PROJECT, files=["hello.txt"]),
        "pull": _call("pull", PROJECT, branch=BRANCH),
        "push": _call("push", PROJECT, branch=BRANCH),
        "remote": _call("remote", PROJECT, url=REMOTE),
    }
    for action, out in outs.items():
        assert isinstance(out, str) and out, (action, out)
        assert "必须经独立审批入口" not in out, (action, out)
