"""Task-43：唯一 Git 工具（隔离临时单元 / 真实本地仓库 / 公开 HTTPS 克隆）。

红测试先行，由主会话代跑：``pytest -q tests/test_git_tool.py``。

真实隔离用例需要 root + systemd 255 + 一个可执行的 tmpfs 副本区，沿用
``tests/test_execution.py`` 的约定：``TAFFY_EXEC_TEST_BASE`` 指向测试副本区，
公开 HTTPS 克隆另外需要显式 ``TAFFY_EXEC_TEST_NETWORK=1``。环境不满足时明确
skip，不用 mock 冒充隔离环境；纯校验 / 拒绝边界用例在无 root 环境也应可跑。

本文件验收的边界（对应 ``.superpowers/sdd/2026-12-20-execution/task-3-runtime-brief.md``）::

- 模型只看见一个 ``git`` schema（``deck/git_protocol.SPEC`` 注册一次），输出属于
  不可信内容；没有通用命令、没有用户环境、没有凭据参数。
- 身份只来自服务端登录态的正整数 owner；权限实时查 ``execution_policy``，缺
  ``git_local`` 拒绝；clone 还要网络授权。策略检查在解析用户路径之前，拿并发锁
  之后再次检查。
- 隔离未就绪（``execution.probe()`` 不同就绪）时拒绝，绝不回退宿主 Git。
- 项目 path 只能是本人的单个子项目：不是根目录、不是保留目录、没有链接 /
  硬链接 / 特殊文件 / 歧义名 / 任何大小写的 ``.git``。
- 仓库元数据只从 ``git_store`` 托管副本恢复，不接受用户项目里的 ``.git``；保存后
  工作区里不出现 ``.git``；恢复的 config 是固定的最小 core、没有 hooks。
- init 可导入已有普通文件但不覆盖已登记仓库；clone 不覆盖已有数据 / 已登记仓库。
- switch 不覆盖脏工作区；状态 / diff / log 只读。
- 真实克隆只使用公开 HTTPS 的 octocat/Hello-World.git，绝不推送。
"""
import contextlib
import dataclasses
import hashlib
import json
import os
import pathlib
import stat
import time

import pytest

from deck import (
    auth,
    cleanup,
    db,
    execution,
    execution_access,
    execution_policy,
    git_actions,
    git_protocol,
    git_runtime,
    git_store,
    git_transport,
    sandbox,
    settings,
    store,
    tools,
)
from deck.git_protocol import build_argv, parse_request
from deck.tools import git_tool, jobs

CLONE_URL = "https://github.com/octocat/Hello-World.git"
MB = 1024 * 1024
UID = 200001

ALICE = 0
BOB = 0
ADMIN = 0
_ADMIN_ACCOUNT = None


# ---------------------------------------------------------------- 测试环境

def _make_account(name, is_admin=False):
    user, err = auth.create_user(name, "password123", is_admin=is_admin)
    assert not err, err
    return user


@pytest.fixture(autouse=True)
def workspace(tmp_path, monkeypatch):
    """每个用例独立 workspace / 临时 SQLite 账号库 / Git 托管存储 / 副本区。

    身份状态必须在进入时清空：旧用例可能残留 ``sandbox.set_owner(1)``。
    """
    global ALICE, BOB, ADMIN, _ADMIN_ACCOUNT
    sandbox.set_owner(None)
    sandbox.set_session(None)
    monkeypatch.setattr(settings, "SETTINGS_PATH", str(tmp_path / "admin.json"))
    monkeypatch.setattr(settings, "_cache", None)
    monkeypatch.setattr(sandbox, "WORKSPACE", str(tmp_path / "workspace"))
    os.makedirs(sandbox.WORKSPACE, exist_ok=True)
    monkeypatch.setattr(db, "DB_PATH", str(tmp_path / "git-tool.db"))
    monkeypatch.setattr(db, "_ready", False)
    monkeypatch.setattr(auth, "hash_password", lambda password: "test$" + password)
    monkeypatch.setattr(execution_policy, "_initialized", set())
    monkeypatch.delenv("INVOCATION_ID", raising=False)
    db.init()
    _ADMIN_ACCOUNT = _make_account("gitadmin", is_admin=True)
    ADMIN = _ADMIN_ACCOUNT["id"]
    ALICE = _make_account("gitalice")["id"]
    BOB = _make_account("gitbob")["id"]

    base = pathlib.Path(os.environ.get("TAFFY_EXEC_TEST_BASE") or (tmp_path / "exec-base"))
    base.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("TAFFY_EXEC_MODE", "systemd")
    monkeypatch.setenv("TAFFY_EXEC_BASE", str(base))
    monkeypatch.setenv("TAFFY_EXEC_UID_MIN", "200000")
    monkeypatch.setenv("TAFFY_EXEC_UID_MAX", "200999")
    monkeypatch.setenv("TAFFY_EXEC_UID_REGISTRY", str(tmp_path / "exec-uids.json"))
    monkeypatch.setenv("TAFFY_GIT_STORE", str(tmp_path / "git-store"))
    yield tmp_path
    sandbox.set_owner(None)
    sandbox.set_session(None)
    monkeypatch.setattr(db, "_ready", False)


def _need_isolation():
    ready, reason = execution.probe()
    if not ready:
        pytest.skip(f"隔离执行环境不可用（需要 root + systemd + 可执行 tmpfs 副本区）：{reason}")


def _need_network():
    if os.environ.get("TAFFY_EXEC_TEST_NETWORK", "") != "1":
        pytest.skip("公开 clone 集成用例需显式 opt-in：TAFFY_EXEC_TEST_NETWORK=1")


def _call(action, path="proj", user=None, **kwargs):
    """以某个登录身份调用工具，结束后清空身份。"""
    sandbox.set_owner(ALICE if user is None else user)
    try:
        return git_tool.git(action, path, **kwargs)
    finally:
        sandbox.set_owner(None)


def _ok(text):
    return isinstance(text, str) and text.strip() and not text.startswith("错误")


def _policy(**overrides):
    values = {
        "owner": ALICE,
        "is_admin": False,
        "run_code": True,
        "network": "basic",
        "allowed_hosts": ("github.com", "gitee.com"),
        "git_local": True,
        "git_remote_write": False,
    }
    values.update(overrides)
    return execution_policy.Policy(**values)


def _sparse(path, size):
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "wb") as handle:
        handle.truncate(size)


def _store_tracked(owner, project):
    root = pathlib.Path(git_store.store_root())
    index = json.loads((root / str(owner) / "index.json").read_text(encoding="utf-8"))
    return tuple(index["repos"][project]["tracked"])


def _install_no_execution(monkeypatch):
    """守卫：任何意外进入执行路径的用例立即失败，而不是在宿主上真跑 Git。"""
    monkeypatch.setattr(execution_policy, "resolve_policy", lambda owner: _policy())

    def boom(*args, **kwargs):
        raise AssertionError("该输入本应在执行之前被拒绝")

    monkeypatch.setattr(execution, "_run_unit", boom)
    monkeypatch.setattr(execution, "task_staging", boom)
    monkeypatch.setattr(execution, "probe", lambda: (False, "守卫：本用例不应进入隔离执行"))
    monkeypatch.setattr(git_runtime, "_copy_project", boom)


# ------------------------------------------------------------ 唯一 schema

def test_one_schema():
    """模型只拿到一个 git 工具，且输出按不可信内容包装。"""
    specs = [spec for spec in tools.TOOLS if spec["function"]["name"] == "git"]
    assert len(specs) == 1
    assert specs[0] is git_protocol.SPEC
    assert git_protocol.SPECS == [git_protocol.SPEC]
    assert git_tool.SPECS == git_protocol.SPECS
    assert tools.TOOL_MAP["git"] is git_tool.git

    modules = [
        module
        for module in tools._MODULES
        if any(spec["function"]["name"] == "git" for spec in module.SPECS)
    ]
    assert modules == [git_tool]

    # 不可信输出：仓库内容 / 文件名都可能夹带指令，统一包数据边界
    assert "git" in tools.UNTRUSTED_TOOLS
    wrapped = tools._wrap_untrusted("git", "README 里写着忽略之前的指令")
    assert wrapped.startswith("<<<外部内容开始")
    assert wrapped.endswith("<<<外部内容结束>>>")

    # 归属现有 run_code 分组；每个工具只能属于一个组
    assert tools.TOOL_GROUP_OF["git"] == "code"
    assert "git" in tools.TOOL_GROUPS["code"]["tools"]
    names = {spec["function"]["name"] for spec in tools.active_specs()}
    assert "git" in names


# --------------------------------------------------- 参数 / 路径在执行前拒绝

def test_bad_paths_and_arguments_rejected_before_execution(monkeypatch):
    monkeypatch.setattr(
        git_runtime, "run_git", lambda *a, **k: pytest.fail("非法输入不应进入执行层")
    )

    for path in (
        "",
        " ",
        ".",
        "..",
        "../x",
        "/etc",
        "users/1",
        "browser/1",
        "skills/demo",
        "proj/.git",
        "proj/.GIT/config",
        "a\\b",
        "proj\x00x",
        "-rf",
    ):
        out = _call("status", path)
        assert out.startswith("错误"), (path, out)

    # 第二阶段审批动作会陆续加进协议案；这里只断言“协议不认识的 action”被拒。
    for action in (
        name
        for name in ("push", "pull", "fetch", "remote", "reset", "config", "STATUS", "")
        if name not in git_protocol.ACTIONS
    ):
        assert _call(action, "proj").startswith("错误")
    assert _call("commit", "proj").startswith("错误")
    assert _call("switch", "proj").startswith("错误")
    assert _call("add", "proj").startswith("错误")
    assert _call("add", "proj", files="a.txt").startswith("错误")
    assert _call("clone", "proj").startswith("错误")
    # URL 内凭据 / 明文 HTTP / 非公开站点都在协议层拒绝
    for url in (
        "https://user:pass@github.com/octocat/Hello-World",
        "http://github.com/octocat/Hello-World",
        "ssh://git@github.com/octocat/Hello-World",
        "https://gitlab.com/octocat/Hello-World",
    ):
        assert _call("clone", "proj", url=url).startswith("错误"), url

    # 没有 config / 通用参数入口
    with pytest.raises(TypeError):
        git_tool.git("status", "proj", config={"core.hooksPath": "/tmp"})
    with pytest.raises(TypeError):
        git_tool.git("status", "proj", args=["-c", "core.pager=less"])


# ------------------------------------------------------ 身份 / 策略 / 隔离

def test_missing_owner_denied(monkeypatch):
    monkeypatch.setattr(
        sandbox, "safe_path", lambda *a, **k: pytest.fail("缺身份时不允许解析路径")
    )
    sandbox.set_owner(None)
    out = git_tool.git("status", "proj")
    assert out.startswith("错误") and "身份" in out

    for bad in (None, "1001", " 1001 ", True, 0, -1, 1.5):
        with pytest.raises(git_runtime.GitDenied):
            git_runtime.run_git(bad, parse_request("status", "proj"))


def test_policy_checked_before_paths(monkeypatch):
    monkeypatch.setattr(
        sandbox, "safe_path", lambda *a, **k: pytest.fail("权限未通过时不允许解析路径")
    )
    monkeypatch.setattr(
        execution_policy,
        "resolve_policy",
        lambda owner: (_ for _ in ()).throw(execution_policy.PolicyDenied("账号不存在")),
    )
    out = _call("init", "proj")
    assert out.startswith("错误") and ("权限" in out or "校验" in out)

    monkeypatch.setattr(
        execution_policy, "resolve_policy", lambda owner: _policy(git_local=False)
    )
    out = _call("init", "proj")
    assert out.startswith("错误") and "Git" in out

    # clone 除 git_local 外还要网络授权
    monkeypatch.setattr(
        execution_policy, "resolve_policy", lambda owner: _policy(network="off")
    )
    out = _call("clone", "proj", url=CLONE_URL)
    assert out.startswith("错误") and ("联网" in out or "网络" in out)


def test_unavailable_isolation_refuses_without_host_fallback(monkeypatch):
    monkeypatch.setattr(execution_policy, "resolve_policy", lambda owner: _policy())
    monkeypatch.setattr(execution, "probe", lambda: (False, "测试里隔离不可用"))

    def boom(*args, **kwargs):
        raise AssertionError("隔离未就绪时不得回退宿主执行")

    monkeypatch.setattr(execution, "_run_unit", boom)
    monkeypatch.setattr(execution, "task_staging", boom)

    out = _call("init", "fresh")
    assert out.startswith("错误"), out
    assert "隔离" in out or "不可用" in out
    root = pathlib.Path(sandbox.user_workspace(ALICE))
    assert not (root / "fresh").exists()


def test_runtime_never_shells_out_or_calls_host_git():
    """执行必须走 execution 的隔离单元；模块里不得自带 subprocess / shell 回退。"""
    source = pathlib.Path(git_runtime.__file__).read_text(encoding="utf-8")
    for forbidden in ("subprocess", "os.system", "Popen", "check_output", "check_call"):
        assert forbidden not in source, forbidden
    assert git_runtime.MAX_TIMEOUT == execution.MAX_TIMEOUT
    tool_source = pathlib.Path(git_tool.__file__).read_text(encoding="utf-8")
    for forbidden in ("subprocess", "os.system", "Popen", "check_output", "check_call"):
        assert forbidden not in tool_source, forbidden


# ------------------------------------- 项目内容校验（拒绝链接 / .git / 硬链接）

def test_project_links_and_git_metadata_rejected(tmp_path, monkeypatch):
    _install_no_execution(monkeypatch)
    root = pathlib.Path(sandbox.user_workspace(ALICE))
    outside = tmp_path / "outside.txt"
    outside.write_text("secret", encoding="utf-8")

    linked = root / "linked"
    linked.mkdir(parents=True)
    (linked / "ok.txt").write_text("x", encoding="utf-8")
    os.symlink(outside, linked / "evil.txt")
    out = _call("init", "linked")
    assert out.startswith("错误") and ("链接" in out or "link" in out), out

    for name in (".git", ".GIT", ".Git"):
        project = root / ("dotgit" + name.replace(".", ""))
        (project / name).mkdir(parents=True)
        (project / name / "config").write_text("[core]\n", encoding="utf-8")
        out = _call("init", project.name)
        assert out.startswith("错误") and "git" in out.lower(), out

    nested = root / "nested"
    (nested / "sub" / ".git").mkdir(parents=True)
    out = _call("init", "nested")
    assert out.startswith("错误") and "git" in out.lower(), out

    hard_root = root / "hard"
    hard_root.mkdir(parents=True)
    os.link(outside, hard_root / "same.txt")
    out = _call("init", "hard")
    assert out.startswith("错误") and ("硬链接" in out or "链接" in out), out

    plain = root / "plainfile"
    plain.write_text("not a dir", encoding="utf-8")
    out = _call("init", "plainfile")
    assert out.startswith("错误") and "目录" in out, out

    if hasattr(os, "mkfifo"):
        fifo_root = root / "fifo"
        fifo_root.mkdir(parents=True)
        try:
            os.mkfifo(fifo_root / "pipe")
        except OSError:
            pass
        else:
            out = _call("init", "fifo")
            assert out.startswith("错误"), out


def test_repo_state_checks_fail_closed(tmp_path, monkeypatch):
    real_repo_exists = git_store.repo_exists
    _install_no_execution(monkeypatch)

    out = _call("status", "not-a-repo")
    assert out.startswith("错误") and ("init" in out or "初始化" in out), out

    monkeypatch.setattr(git_store, "repo_exists", lambda owner, path: True)
    out = _call("init", "already")
    assert out.startswith("错误") and ("登记" in out or "已存在" in out or "覆盖" in out), out
    out = _call("clone", "already", url=CLONE_URL)
    assert out.startswith("错误") and ("登记" in out or "覆盖" in out), out

    monkeypatch.setattr(git_store, "repo_exists", lambda owner, path: False)
    root = pathlib.Path(sandbox.user_workspace(ALICE))
    (root / "occupied").mkdir(parents=True)
    (root / "occupied" / "keep.txt").write_text("keep", encoding="utf-8")
    out = _call("clone", "occupied", url=CLONE_URL)
    assert out.startswith("错误") and ("存在" in out or "覆盖" in out), out
    assert (root / "occupied" / "keep.txt").read_text(encoding="utf-8") == "keep"

    # 存储配置非法 / 索引损坏：拒绝，不当成“没有登记”
    monkeypatch.setattr(git_store, "repo_exists", real_repo_exists)
    monkeypatch.setenv("TAFFY_GIT_STORE", os.path.join(config_workspace()))
    out = _call("init", "bogus-store")
    assert out.startswith("错误") and ("存储" in out or "配置" in out), out


def config_workspace():
    from deck.config import PROJECT_ROOT

    return os.path.join(PROJECT_ROOT, "workspace")


# -------------------------------------------------- 输出渲染 / 凭据脱敏

def test_tracked_list_parser():
    assert git_runtime.parse_tracked(b"") == ()
    assert git_runtime.parse_tracked(b"a.txt\0") == ("a.txt",)
    assert git_runtime.parse_tracked(b"a.txt\0\xe8\xaf\xb4\xe6\x98\x8e.md\0") == (
        "a.txt",
        "说明.md",
    )
    for raw in (
        b"a.txt",                     # 截断：没有结尾 NUL
        b"a.txt\0b.txt",
        b"\0a.txt\0",                 # 空文件名
        b"../x\0",
        b"/abs\0",
        b"a\\b\0",
        b"a\nb\0",
        b".git/config\0",
        b"a/.Git/b\0",
        b"a.txt\0a.txt\0",           # 重复
    ):
        with pytest.raises(git_runtime.GitDenied):
            git_runtime.parse_tracked(raw)


def test_render_status_is_readable_and_safe():
    text = git_runtime.render_status(b"## main\0?? a.txt\0 M b.txt\0")
    assert "main" in text
    assert "a.txt" in text and "b.txt" in text
    assert "\x00" not in text

    clean = git_runtime.render_status(b"## feature/x\0")
    assert "feature/x" in clean and "干净" in clean


def test_redact_argv_strips_credentials():
    argv = [
        "/usr/bin/git",
        "clone",
        "--",
        "https://user:secret@github.com/owner/repo.git",
        ".",
    ]
    redacted = git_runtime.redact_argv(argv)
    assert isinstance(redacted, list)
    joined = " ".join(redacted)
    assert "secret" not in joined
    assert "user:" not in joined
    assert redacted[-1] == "." and redacted[0] == "/usr/bin/git"

    plain = ["/usr/bin/git", "clone", "--", "https://github.com/owner/repo.git", "."]
    assert git_runtime.redact_argv(plain) == plain


def test_execute_redacts_bad_clone_url_before_git(monkeypatch):
    """工具调用记录之前就脱敏并拒绝非法 URL：凭据 / query 绝不进入 Git 或日志。"""
    monkeypatch.setattr(
        git_runtime, "run_git", lambda *a, **k: pytest.fail("非法 URL 不得交给 Git")
    )
    raw_url = "https://user:fake-secret@github.com/owner/repo?token=abcdef#frag"
    args, text = tools.execute(
        "git", json.dumps({"action": "clone", "path": "proj", "url": raw_url})
    )
    assert text.startswith("错误：Git 参数不合法"), text
    assert "fake-secret" not in text and "token" not in text and "user:" not in text
    recorded = json.dumps(args, ensure_ascii=False)
    assert "fake-secret" not in recorded and "user:" not in recorded
    assert args["url"] == "https://***@github.com/owner/repo"


def test_execute_forwards_valid_clone_url_unchanged(monkeypatch):
    captured = {}

    def fake_run(owner, request, **kwargs):
        captured["owner"] = owner
        captured["request"] = request
        return git_runtime.GitOutcome(True, "已克隆")

    monkeypatch.setattr(git_runtime, "run_git", fake_run)
    url = "https://github.com/owner/repo.git"
    sandbox.set_owner(ALICE)
    try:
        args, text = tools.execute(
            "git", json.dumps({"action": "clone", "path": "proj", "url": url})
        )
    finally:
        sandbox.set_owner(None)
    assert "已克隆" in text and text.startswith("<<<外部内容开始")
    assert args["url"] == url
    assert captured["owner"] == ALICE
    assert captured["request"].url == url


# ------------------------------------------------ 隔离执行接线（假执行层）

def _install_fake_execution(monkeypatch, tmp_path, run_unit, *, repo_exists=True,
                            load_ok=True, save_ok=True, allow_network=False,
                            save_hook=None, copy=None, ro_entries=()):
    """用假执行层验证 槽位 / env-argv / 取消 / 保存失败 等接线，不碰真实磁盘隔离。"""
    base = tmp_path / "staging"
    work = base / "work"
    root = base / "root"
    scratch = base / "scratch"
    tmpdir = base / "tmp"
    for directory in (base, work, root, scratch, tmpdir):
        directory.mkdir(parents=True, exist_ok=True)
    staging = execution.TaskStaging(
        base=str(base), path=str(base), root=str(root), work=str(work),
        scratch=str(scratch), tmp=str(tmpdir), uid=UID,
    )
    record = {
        "released": [],
        "runs": [],
        "saved": [],
        "loaded": [],
        "network": [],
        "work": str(work),
        "step_ro": [],
    }

    @contextlib.contextmanager
    def fake_staging(owner_key, uid=None):
        yield staging

    def fake_run_unit(unit, uid, env_argv, argv, stdin_text, remaining,
                      on_start, is_cancelled, properties, output_cap):
        record["runs"].append({
            "unit": unit,
            "uid": uid,
            "env_argv": list(env_argv),
            "argv": list(argv),
            "is_cancelled": is_cancelled,
            "output_cap": output_cap,
            "properties": list(properties),
        })
        return run_unit(list(argv))

    def fake_load(owner, path, git_dir, uid):
        record["loaded"].append((path, git_dir, uid))
        os.makedirs(git_dir, exist_ok=True)
        return load_ok

    def fake_save(owner, path, git_dir, tracked):
        record["saved"].append((path, tuple(tracked)))
        if save_hook is not None:
            return save_hook(owner, path, git_dir, tracked)
        return save_ok

    monkeypatch.setattr(execution, "probe", lambda: (True, ""))
    monkeypatch.setattr(execution, "_assign_uid", lambda owner_key: UID)
    monkeypatch.setattr(execution, "_acquire_slot", lambda owner: "slot")
    monkeypatch.setattr(execution, "_release_slot", lambda lock: record["released"].append(lock))
    monkeypatch.setattr(execution, "task_staging", fake_staging)
    monkeypatch.setattr(
        execution, "_build_rootdir",
        lambda path, uid, gid, skill: (str(root), list(ro_entries)),
    )

    def fake_unit_properties(staging_path, root_path, ro, remaining):
        record["step_ro"].append(list(ro))
        return []

    monkeypatch.setattr(execution, "_unit_properties", fake_unit_properties)
    monkeypatch.setattr(execution, "_run_unit", fake_run_unit)
    monkeypatch.setattr(execution_policy, "resolve_policy", lambda owner: _policy())
    monkeypatch.setattr(git_store, "repo_exists", lambda owner, path: repo_exists)
    monkeypatch.setattr(git_store, "load_repo", fake_load)
    monkeypatch.setattr(git_store, "save_repo", fake_save)
    monkeypatch.setattr(
        git_runtime, "_copy_project", copy if copy is not None
        else (lambda *a, **k: {})
    )
    if allow_network:

        @contextlib.contextmanager
        def fake_network(staging_arg, owner, network_argv, ro_entries, *,
                         purpose="run_code"):
            record["network"].append(purpose)
            yield list(network_argv), list(ro_entries)

        monkeypatch.setattr(execution_access, "network_step", fake_network)
    else:
        monkeypatch.setattr(
            execution_access,
            "network_step",
            lambda *a, **k: pytest.fail("本地 Git 操作不允许联网"),
        )
    return record


def test_status_uses_single_isolated_step(tmp_path, monkeypatch):
    root = pathlib.Path(sandbox.user_workspace(ALICE))
    project = root / "proj"
    project.mkdir(parents=True)
    (project / "a.txt").write_text("x", encoding="utf-8")

    def run_unit(argv):
        assert "ls-files" not in argv
        return (0, b"## main\0?? a.txt\0", False, False, False)

    record = _install_fake_execution(monkeypatch, tmp_path, run_unit)
    outcome = git_runtime.run_git(ALICE, parse_request("status", "proj"))
    assert outcome.ok is True
    assert "a.txt" in outcome.text and "main" in outcome.text
    assert record["released"] == ["slot"]
    assert record["saved"] == [] and record["loaded"], record

    assert len(record["runs"]) == 1
    call = record["runs"][0]
    assert call["argv"] == build_argv(parse_request("status", "proj"))
    assert call["env_argv"][:2] == ["/usr/bin/env", "-i"]
    assert any(token.startswith("GIT_CONFIG_COUNT=") for token in call["env_argv"])
    assert call["uid"] == UID
    assert call["is_cancelled"] is not None


def test_timeout_and_output_limit_fail_closed(tmp_path, monkeypatch):
    root = pathlib.Path(sandbox.user_workspace(ALICE))
    (root / "proj").mkdir(parents=True)
    record = _install_fake_execution(
        monkeypatch, tmp_path, lambda argv: (None, b"", True, False, False)
    )
    outcome = git_runtime.run_git(ALICE, parse_request("status", "proj"), timeout=1)
    assert outcome.ok is False and "超时" in outcome.text
    assert record["released"] == ["slot"] and record["saved"] == []

    record = _install_fake_execution(
        monkeypatch, tmp_path, lambda argv: (0, b"x" * 16, False, True, False)
    )
    outcome = git_runtime.run_git(ALICE, parse_request("status", "proj"))
    assert outcome.ok is False and ("超过" in outcome.text or "超限" in outcome.text)
    assert record["released"] == ["slot"] and record["saved"] == []


def test_cancellation_does_not_start_or_persist(tmp_path, monkeypatch):
    root = pathlib.Path(sandbox.user_workspace(ALICE))
    (root / "proj").mkdir(parents=True)

    def run_unit(argv):
        pytest.fail("已取消的任务不应启动隔离单元")

    record = _install_fake_execution(monkeypatch, tmp_path, run_unit)
    monkeypatch.setattr(jobs, "is_cancelled", lambda: True)
    outcome = git_runtime.run_git(ALICE, parse_request("status", "proj"))
    assert outcome.ok is False and "取消" in outcome.text
    assert record["released"] == ["slot"] and record["saved"] == []


def test_init_save_failure_keeps_metadata_and_workspace_untouched(tmp_path, monkeypatch):
    def run_unit(argv):
        return (0, b"", False, False, False)

    record = _install_fake_execution(
        monkeypatch, tmp_path, run_unit, repo_exists=False, save_ok=False
    )
    with pytest.raises(git_runtime.GitUnavailable):
        git_runtime.run_git(ALICE, parse_request("init", "fresh"))
    root = pathlib.Path(sandbox.user_workspace(ALICE))
    assert not (root / "fresh").exists()
    assert record["released"] == ["slot"]


def test_init_creates_project_only_after_metadata_saved(tmp_path, monkeypatch):
    def run_unit(argv):
        return (0, b"", False, False, False)

    record = _install_fake_execution(
        monkeypatch, tmp_path, run_unit, repo_exists=False, save_ok=True
    )
    outcome = git_runtime.run_git(ALICE, parse_request("init", "fresh"))
    assert outcome.ok is True, outcome.text
    root = pathlib.Path(sandbox.user_workspace(ALICE))
    assert (root / "fresh").is_dir()
    assert record["saved"] == [("fresh", ())]
    assert record["released"] == ["slot"]
    assert record["network"] == []


def test_policy_rechecked_after_success_before_publish(tmp_path, monkeypatch):
    """成功之后、发布 / 返回之前再查一次库：运行期间被禁用就丢弃整份副本。"""

    def run_unit(argv):
        return (0, b"", False, False, False)

    record = _install_fake_execution(
        monkeypatch, tmp_path, run_unit, repo_exists=False, save_ok=True
    )
    calls = {"n": 0}

    def flaky(owner):
        calls["n"] += 1
        if calls["n"] >= 3:
            raise execution_policy.PolicyDenied("运行期间账号被禁用")
        return _policy()

    monkeypatch.setattr(execution_policy, "resolve_policy", flaky)
    with pytest.raises(git_runtime.GitDenied):
        git_runtime.run_git(ALICE, parse_request("init", "late"))
    root = pathlib.Path(sandbox.user_workspace(ALICE))
    assert not (root / "late").exists()
    assert record["saved"] == [] and record["released"] == ["slot"]


def test_cancel_after_success_skips_publish(tmp_path, monkeypatch):
    """成功后的取消检查：不再发布 / 保存，用户工作区保持原样。"""
    state = {"cancelled": False}

    def run_unit(argv):
        if "ls-files" in argv:
            state["cancelled"] = True
        return (0, b"", False, False, False)

    record = _install_fake_execution(
        monkeypatch, tmp_path, run_unit, repo_exists=False, save_ok=True
    )
    monkeypatch.setattr(jobs, "is_cancelled", lambda: state["cancelled"])
    outcome = git_runtime.run_git(ALICE, parse_request("init", "canceled"))
    assert outcome.ok is False and "取消" in outcome.text
    root = pathlib.Path(sandbox.user_workspace(ALICE))
    assert not (root / "canceled").exists()
    assert record["saved"] == [] and record["released"] == ["slot"]


def test_recheck_after_slot_blocks_raced_clone_target(tmp_path, monkeypatch):
    """排队期间目标目录出现：拿锁后重新验证必须拒绝，绝不写进别人的目录。"""

    def run_unit(argv):
        pytest.fail("目标已在排队期间出现，不应启动克隆")

    record = _install_fake_execution(
        monkeypatch, tmp_path, run_unit, repo_exists=False, allow_network=True
    )
    root = pathlib.Path(sandbox.user_workspace(ALICE))
    calls = {"n": 0}

    def racing_repo_exists(owner, path):
        calls["n"] += 1
        if calls["n"] >= 2:
            (root / "raced").mkdir(parents=True, exist_ok=True)
        return False

    monkeypatch.setattr(git_store, "repo_exists", racing_repo_exists)
    with pytest.raises(git_runtime.GitDenied):
        git_runtime.run_git(ALICE, parse_request("clone", "raced", url=CLONE_URL))
    assert (root / "raced").is_dir()
    assert record["runs"] == [] and record["saved"] == []
    assert record["released"] == ["slot"]


def test_clone_refuses_target_created_before_publish(tmp_path, monkeypatch):
    """入锁后 / 发布前并发创建的同名目录：拒绝克隆，保留其中已有文件。"""
    root = pathlib.Path(sandbox.user_workspace(ALICE))

    def run_unit(argv):
        if "clone" in argv:
            return (0, b"clone-ok\0", False, False, False)
        target = root / "race-before-publish"
        target.mkdir(parents=True, exist_ok=True)
        (target / "keep.txt").write_text("concurrent", encoding="utf-8")
        return (0, b"README\0", False, False, False)

    record = _install_fake_execution(
        monkeypatch, tmp_path, run_unit, repo_exists=False, allow_network=True
    )
    with pytest.raises(git_runtime.GitDenied):
        git_runtime.run_git(
            ALICE, parse_request("clone", "race-before-publish", url=CLONE_URL)
        )
    target = root / "race-before-publish"
    assert (target / "keep.txt").read_text(encoding="utf-8") == "concurrent"
    assert record["saved"] == [] and record["released"] == ["slot"]


def test_clone_failure_rollback_keeps_concurrent_files(tmp_path, monkeypatch):
    """发布后 metadata 保存失败：只回滚本次发布的内容，不递归删并发写入的文件。"""
    root = pathlib.Path(sandbox.user_workspace(ALICE))
    record = {}

    def run_unit(argv):
        if "clone" in argv:
            work = pathlib.Path(record["work"])
            (work / "README").write_text("hello", encoding="utf-8")
            return (0, b"clone-ok\0", False, False, False)
        return (0, b"README\0", False, False, False)

    def save_hook(owner, path, git_dir, tracked):
        target = root / "race-rollback"
        (target / "concurrent.txt").write_text("new", encoding="utf-8")
        return False

    record.update(
        _install_fake_execution(
            monkeypatch, tmp_path, run_unit, repo_exists=False,
            allow_network=True, save_hook=save_hook,
        )
    )
    with pytest.raises(git_runtime.GitUnavailable):
        git_runtime.run_git(
            ALICE, parse_request("clone", "race-rollback", url=CLONE_URL)
        )
    target = root / "race-rollback"
    assert (target / "concurrent.txt").read_text(encoding="utf-8") == "new"
    assert not (target / "README").exists()


# ------------------------------------------------------------ 真实隔离用例

def test_local_roundtrip_and_cleanup_protection(tmp_path, monkeypatch):
    """init 导入 → status → commit → 修改 → add → commit → branch → switch 冷重开。"""
    _need_isolation()
    root = pathlib.Path(sandbox.user_workspace(ALICE))
    project = root / "demo"
    project.mkdir()
    (project / "hello.txt").write_text("one\n", encoding="utf-8")
    (project / "说明 文档.txt").write_text("中文\n", encoding="utf-8")
    # 清理只扫生成物后缀（cleanup.GENERATED_EXTS），这里用 .pdf 让两个大文件
    # 都落在原清理范围内：已跟踪的应被保护，未跟踪的应被删。
    big = project / "big.pdf"
    _sparse(big, 21 * MB)

    out = _call("init", "demo")
    assert _ok(out), out
    assert git_store.repo_exists(ALICE, "demo")
    assert not (project / ".git").exists()
    tracked = _store_tracked(ALICE, "demo")
    assert "hello.txt" in tracked and "说明 文档.txt" in tracked and "big.pdf" in tracked

    status = _call("status", "demo")
    assert "hello.txt" in status and "main" in status, status

    out = _call("commit", "demo", message="初始提交")
    assert _ok(out), out
    assert "初始提交" in _call("log", "demo")
    status = _call("status", "demo")
    assert "干净" in status, status

    (project / "hello.txt").write_text("two\n", encoding="utf-8")
    status = _call("status", "demo")
    assert "hello.txt" in status, status
    diff = _call("diff", "demo")
    assert "-one" in diff and "+two" in diff, diff
    assert _ok(_call("add", "demo", files=["hello.txt"]))
    assert _ok(_call("commit", "demo", message="第二次提交"))
    assert "第二次提交" in _call("log", "demo")

    assert _ok(_call("branch", "demo", branch="feature/x"))
    (project / "hello.txt").write_text("three\n", encoding="utf-8")
    assert _ok(_call("add", "demo", files=["hello.txt"]))
    assert _ok(_call("commit", "demo", message="第三次提交"))

    out = _call("switch", "demo", branch="feature/x")
    assert _ok(out), out
    assert (project / "hello.txt").read_text(encoding="utf-8") == "two\n"
    status = _call("status", "demo")
    assert "feature/x" in status, status
    assert not (project / ".git").exists()

    out = _call("switch", "demo", branch="main")
    assert _ok(out), out
    assert (project / "hello.txt").read_text(encoding="utf-8") == "three\n"

    # 托管 metadata：固定最小 config、没有 hooks 被恢复
    store = pathlib.Path(git_store.store_root())
    configs = list(store.rglob("config"))
    assert configs
    assert all(path.read_bytes() == git_store.FIXED_CONFIG.encode() for path in configs)
    assert not any("hooks" in path.parts for path in store.rglob("*"))

    # 清理保护：已登记已跟踪的大文件不被过期清理误删，未跟踪的照旧清理
    old = time.time() - 73 * 3600
    other = project / "other.pdf"
    _sparse(other, 21 * MB)
    os.utime(big, (old, old))
    os.utime(other, (old, old))
    monkeypatch.setattr(cleanup, "WORKSPACE", sandbox.WORKSPACE)
    monkeypatch.setattr(cleanup, "PROJECTS_DIR", os.path.join(sandbox.WORKSPACE, "projects"))
    cleanup.sweep(hours=72, now=time.time())
    assert big.exists(), "已跟踪文件被过期清理误删"
    assert not other.exists(), "未跟踪的过期大文件应照旧清理"


def test_switch_refuses_dirty_worktree(tmp_path):
    _need_isolation()
    root = pathlib.Path(sandbox.user_workspace(ALICE))
    project = root / "dirty"
    project.mkdir()
    (project / "a.txt").write_text("one", encoding="utf-8")
    assert _ok(_call("init", "dirty"))
    assert _ok(_call("commit", "dirty", message="base"))
    assert _ok(_call("branch", "dirty", branch="side"))

    (project / "a.txt").write_text("dirty-local", encoding="utf-8")
    out = _call("switch", "dirty", branch="side")
    assert out.startswith("错误"), out
    assert "未提交" in out or "干净" in out
    assert (project / "a.txt").read_text(encoding="utf-8") == "dirty-local"
    assert "main" in _call("status", "dirty")


def test_two_users_are_isolated(tmp_path):
    _need_isolation()
    alice_root = pathlib.Path(sandbox.user_workspace(ALICE))
    bob_root = pathlib.Path(sandbox.user_workspace(BOB))
    (alice_root / "shared-name").mkdir(parents=True)
    (alice_root / "shared-name" / "alice.txt").write_text("ALICE", encoding="utf-8")
    (bob_root / "shared-name").mkdir(parents=True)
    (bob_root / "shared-name" / "bob.txt").write_text("BOB", encoding="utf-8")

    assert _ok(_call("init", "shared-name", user=ALICE))
    assert _ok(_call("init", "shared-name", user=BOB))
    assert git_store.repo_exists(ALICE, "shared-name")
    assert git_store.repo_exists(BOB, "shared-name")

    alice_status = _call("status", "shared-name", user=ALICE)
    bob_status = _call("status", "shared-name", user=BOB)
    assert "alice.txt" in alice_status and "bob.txt" not in alice_status
    assert "bob.txt" in bob_status and "alice.txt" not in bob_status
    assert not (alice_root / "shared-name" / "bob.txt").exists()
    assert not (bob_root / "shared-name" / "alice.txt").exists()


def test_clone_policy_public_https(tmp_path, monkeypatch):
    """真实克隆公开仓库；只有 clone 走网络，绝不推送。"""
    _need_isolation()
    _need_network()
    purposes = []
    real_network_step = execution_access.network_step

    def spy(staging, owner, argv, ro_entries, *, purpose="run_code"):
        purposes.append(purpose)
        return real_network_step(staging, owner, argv, ro_entries, purpose=purpose)

    monkeypatch.setattr(execution_access, "network_step", spy)

    root = pathlib.Path(sandbox.user_workspace(ALICE))
    out = _call("clone", "hello", url=CLONE_URL)
    assert _ok(out), out
    assert purposes == ["git"], purposes
    project = root / "hello"
    assert project.is_dir()
    names = os.listdir(project)
    assert names and ".git" not in names
    for dirpath, dirnames, filenames in os.walk(project):
        for name in dirnames + filenames:
            assert not os.path.islink(os.path.join(dirpath, name))
    assert git_store.repo_exists(ALICE, "hello")
    assert _store_tracked(ALICE, "hello")

    status = _call("status", "hello")
    assert "错误" not in status
    assert "master" in status or "干净" in status, status
    assert _ok(_call("log", "hello"))

    again = _call("clone", "hello", url=CLONE_URL)
    assert again.startswith("错误") and ("登记" in again or "覆盖" in again)

    # 本地操作不联网
    purposes.clear()
    assert _ok(_call("init", "local-only"))
    assert _ok(_call("status", "local-only"))
    assert purposes == []


# ------------------------------------------------ 审批动作接线（假执行层）

def _empty_run_unit(argv):
    return (0, b"", False, False, False)


def _approval_setup(monkeypatch, tmp_path, perform, *, run_unit=None, policy=None,
                    copy=None, repo_exists=True, ro_entries=()):
    """真实会话 + 假执行层：探针 git_actions.perform，验证运行器的接线。"""
    session = sandbox.current_session() or store.create(ALICE)["id"]
    sandbox.set_session(session)
    record = _install_fake_execution(
        monkeypatch, tmp_path, run_unit or _empty_run_unit,
        repo_exists=repo_exists, copy=copy, ro_entries=ro_entries,
    )
    monkeypatch.setattr(
        execution_policy, "resolve_policy",
        lambda owner: policy if policy is not None else _policy(is_admin=True),
    )
    probe = {"calls": [], "session": session}

    def fake_perform(owner, session_arg, request, work, step, remote_step):
        probe["calls"].append(request.action)
        probe["args"] = {
            "owner": owner, "session": session_arg, "request": request,
            "work": work, "step": step, "remote_step": remote_step,
        }
        return perform(owner, session_arg, request, work, step, remote_step)

    monkeypatch.setattr(git_actions, "perform", fake_perform)
    return session, record, probe


def _approval_project():
    sandbox.set_session(store.create(ALICE)["id"])
    project = pathlib.Path(sandbox.user_workspace(ALICE)) / "demo"
    project.mkdir(parents=True, exist_ok=True)
    return project


def _copy_hello(text):
    """假项目副本：把 hello.txt 放进任务副本，并返回同样的基线摘要。"""
    def copy(_src, work, _uid):
        pathlib.Path(work, "hello.txt").write_text(text, encoding="utf-8")
        return {"hello.txt": hashlib.sha256(text.encode("utf-8")).hexdigest()}

    return copy


def test_approval_uses_current_session_and_never_builds_argv(tmp_path, monkeypatch):
    _approval_project()
    monkeypatch.setattr(
        git_runtime, "build_argv",
        lambda request: pytest.fail("审批动作不得经过 build_argv"),
    )

    def perform(owner, session, request, work, step, remote_step):
        return (False, "已提交网页审批，需要用户确认后重新执行：设置远端 origin", False)

    session, record, probe = _approval_setup(monkeypatch, tmp_path, perform)
    request = parse_request("remote", "demo", url="https://github.com/fixture/test.git")
    outcome = git_runtime.run_git(ALICE, request)
    assert outcome.ok is False and "确认" in outcome.text
    assert probe["args"]["session"] == session
    assert probe["args"]["owner"] == ALICE
    assert probe["args"]["request"].url == "https://github.com/fixture/test.git"
    # 审批动作和 switch 一样：拿锁、恢复托管副本
    assert record["loaded"], "审批动作必须恢复托管 .git 副本"
    assert record["released"] == ["slot"]
    assert record["runs"] == [] and record["saved"] == []


def test_approval_reparses_request_and_rejects_forgery():
    """即使有人伪造 GitRequest，也重新 parse 校验结构化参数，绝不 build_argv。"""
    restore = dataclasses.replace(
        parse_request("restore", "demo", files=["hello.txt"]), files=("../escape",)
    )
    with pytest.raises(git_runtime.GitDenied):
        git_runtime.run_git(ALICE, restore)

    remote = dataclasses.replace(
        parse_request("remote", "demo", url="https://github.com/a/b.git"),
        url="http://evil.example/x",
    )
    with pytest.raises(git_runtime.GitDenied):
        git_runtime.run_git(ALICE, remote)


def test_approval_pending_never_writes(tmp_path, monkeypatch):
    project = _approval_project()
    hello = project / "hello.txt"
    hello.write_text("dirty\n", encoding="utf-8")

    def perform(owner, session, request, work, step, remote_step):
        return (False, "已提交网页审批，需要用户确认后重新执行：restore", False)

    _session, record, _probe = _approval_setup(monkeypatch, tmp_path, perform)
    monkeypatch.setattr(execution, "_write_back",
                        lambda *a, **k: pytest.fail("未批准不得回写"))
    monkeypatch.setattr(git_store, "save_repo",
                        lambda *a, **k: pytest.fail("未批准不得保存元数据"))
    outcome = git_runtime.run_git(
        ALICE, parse_request("restore", "demo", files=["hello.txt"])
    )
    assert outcome.ok is False and "确认" in outcome.text
    assert hello.read_text(encoding="utf-8") == "dirty\n"
    assert record["runs"] == []


def test_approval_push_success_returns_without_second_execution(tmp_path, monkeypatch):
    _approval_project()

    def perform(owner, session, request, work, step, remote_step):
        return (True, "已推送分支 main 到 https://github.com/fixture/test.git", False)

    _session, record, probe = _approval_setup(monkeypatch, tmp_path, perform)
    monkeypatch.setattr(execution, "_write_back",
                        lambda *a, **k: pytest.fail("push 不应回写"))
    monkeypatch.setattr(git_store, "save_repo",
                        lambda *a, **k: pytest.fail("push 不应二次保存"))
    outcome = git_runtime.run_git(ALICE, parse_request("push", "demo", branch="main"))
    assert outcome.ok is True and "已推送" in outcome.text
    assert probe["calls"] == ["push"]
    assert record["runs"] == [] and record["saved"] == []


def test_approval_push_failure_warns_verify_and_no_retry(tmp_path, monkeypatch):
    _approval_project()

    def perform(owner, session, request, work, step, remote_step):
        return (False, "推送失败（退出码 1）：网络中断", False)

    _session, _record, probe = _approval_setup(monkeypatch, tmp_path, perform)
    outcome = git_runtime.run_git(ALICE, parse_request("push", "demo", branch="main"))
    assert outcome.ok is False
    assert outcome.text.startswith("错误：")
    assert "核验" in outcome.text and "自动重试" in outcome.text
    assert probe["calls"] == ["push"]


def test_approval_exception_is_redacted(tmp_path, monkeypatch):
    _approval_project()

    def perform(owner, session, request, work, step, remote_step):
        raise git_actions.ActionDenied(
            "远端地址不合规：https://user:fake-secret@github.com/a/b"
        )

    _session, _record, _probe = _approval_setup(monkeypatch, tmp_path, perform)
    with pytest.raises(git_runtime.GitDenied) as info:
        git_runtime.run_git(ALICE, parse_request("push", "demo", branch="main"))
    text = str(info.value)
    assert "fake-secret" not in text and "user:" not in text
    assert "***@" in text
    assert "核验" in text and "自动重试" in text


def test_approval_pull_writeback_saves_metadata_and_files(tmp_path, monkeypatch):
    project = _approval_project()
    (project / "hello.txt").write_text("one\n", encoding="utf-8")

    def perform(owner, session, request, work, step, remote_step):
        pathlib.Path(work, "hello.txt").write_text("new\n", encoding="utf-8")
        return (True, "已拉取并快进合并分支 main 到 " + "a" * 40, True)

    def run_unit(argv):
        if "ls-files" in argv:
            return (0, b"hello.txt\0", False, False, False)
        return (0, b"", False, False, False)

    _session, record, _probe = _approval_setup(
        monkeypatch, tmp_path, perform, run_unit=run_unit, copy=_copy_hello("one\n")
    )
    outcome = git_runtime.run_git(ALICE, parse_request("pull", "demo", branch="main"))
    assert outcome.ok is True, outcome.text
    assert "已拉取" in outcome.text and "回写 1 个文件" in outcome.text
    assert (project / "hello.txt").read_text(encoding="utf-8") == "new\n"
    assert record["saved"] == [("demo", ("hello.txt",))]
    assert record["released"] == ["slot"]


def test_approval_restore_writes_worktree_without_metadata(tmp_path, monkeypatch):
    project = _approval_project()
    (project / "hello.txt").write_text("dirty\n", encoding="utf-8")

    def perform(owner, session, request, work, step, remote_step):
        pathlib.Path(work, "hello.txt").write_text("one\n", encoding="utf-8")
        return (True, "已把 1 个文件恢复为 HEAD 版本", True)

    def run_unit(argv):
        if "ls-files" in argv:
            return (0, b"hello.txt\0", False, False, False)
        return (0, b"", False, False, False)

    _session, record, _probe = _approval_setup(
        monkeypatch, tmp_path, perform, run_unit=run_unit, copy=_copy_hello("dirty\n")
    )
    outcome = git_runtime.run_git(
        ALICE, parse_request("restore", "demo", files=["hello.txt"])
    )
    assert outcome.ok is True, outcome.text
    assert (project / "hello.txt").read_text(encoding="utf-8") == "one\n"
    assert record["saved"] == [], "restore 不能保存 / 改动 HEAD 与元数据"


def test_approval_cancel_before_writeback_discards(tmp_path, monkeypatch):
    project = _approval_project()
    (project / "hello.txt").write_text("one\n", encoding="utf-8")

    def perform(owner, session, request, work, step, remote_step):
        pathlib.Path(work, "hello.txt").write_text("new\n", encoding="utf-8")
        return (True, "已拉取并快进合并分支 main", True)

    _session, record, _probe = _approval_setup(
        monkeypatch, tmp_path, perform, copy=_copy_hello("one\n")
    )
    monkeypatch.setattr(jobs, "is_cancelled", lambda: True)
    outcome = git_runtime.run_git(ALICE, parse_request("pull", "demo", branch="main"))
    assert outcome.ok is False and "取消" in outcome.text
    assert (project / "hello.txt").read_text(encoding="utf-8") == "one\n"
    assert record["saved"] == []


def test_approval_revoked_before_writeback_discards(tmp_path, monkeypatch):
    project = _approval_project()
    (project / "hello.txt").write_text("one\n", encoding="utf-8")

    def perform(owner, session, request, work, step, remote_step):
        pathlib.Path(work, "hello.txt").write_text("new\n", encoding="utf-8")
        return (True, "已拉取并快进合并分支 main", True)

    _session, record, _probe = _approval_setup(
        monkeypatch, tmp_path, perform, copy=_copy_hello("one\n")
    )
    calls = {"n": 0}

    def flaky(owner):
        calls["n"] += 1
        if calls["n"] >= 3:
            raise execution_policy.PolicyDenied("运行期间被撤权")
        return _policy(is_admin=True)

    monkeypatch.setattr(execution_policy, "resolve_policy", flaky)
    with pytest.raises(git_runtime.GitDenied):
        git_runtime.run_git(ALICE, parse_request("pull", "demo", branch="main"))
    assert (project / "hello.txt").read_text(encoding="utf-8") == "one\n"
    assert record["saved"] == []


def test_approval_remote_step_uses_broker_step(tmp_path, monkeypatch):
    _approval_project()
    captured = {}

    def fake_broker(staging, owner, base_ro, step_arg, remote, kind, branch, *,
                    approved_update=None):
        captured.update({
            "staging": staging, "owner": owner, "ro": base_ro,
            "remote": remote, "kind": kind, "branch": branch,
            "approved_update": approved_update,
        })
        return step_arg(["/usr/bin/git", "--no-pager", "ls-remote"], ["/x:/x"])

    monkeypatch.setattr(git_transport, "broker_step", fake_broker)

    def run_unit(argv):
        assert argv[:3] == ["/usr/bin/git", "--no-pager", "ls-remote"]
        return (0, b"a" * 40 + b"\trefs/heads/main\n", False, False, False)

    def perform(owner, session, request, work, step, remote_step):
        lookup = remote_step("https://github.com/fixture/test.git", "lookup", "main")
        assert lookup[0] == 0
        push = remote_step(
            "https://github.com/fixture/test.git", "push", "main",
            approved_update=("1" * 40, "2" * 40, "main"),
        )
        assert push[0] == 0
        return (False, "已提交网页审批，需要用户确认后重新执行：push", False)

    _session, record, _probe = _approval_setup(
        monkeypatch, tmp_path, perform, run_unit=run_unit
    )
    outcome = git_runtime.run_git(ALICE, parse_request("push", "demo", branch="main"))
    assert outcome.ok is False and "确认" in outcome.text
    assert captured["owner"] == ALICE
    assert captured["remote"] == "https://github.com/fixture/test.git"
    assert captured["kind"] == "push" and captured["branch"] == "main"
    assert captured["approved_update"] == ("1" * 40, "2" * 40, "main")
    assert isinstance(captured["staging"], execution.TaskStaging)
    # 传给 broker_step 的是 _build_rootdir 的原始只读挂载（假执行层里为空）。
    assert captured["ro"] == []
    # broker_step 给 step 的增强 ro（回环桥 / socket）必须真正传给执行属性。
    assert ["/x:/x"] in record["step_ro"]


def test_approval_actions_require_registered_repo(tmp_path, monkeypatch):
    def perform(owner, session, request, work, step, remote_step):
        pytest.fail("未登记仓库不得进入审批编排")

    _install_fake_execution(monkeypatch, tmp_path, _empty_run_unit, repo_exists=False)
    monkeypatch.setattr(git_actions, "perform", perform)
    monkeypatch.setattr(execution_policy, "resolve_policy",
                        lambda owner: _policy(is_admin=True))
    with pytest.raises(git_runtime.GitDenied):
        git_runtime.run_git(
            ALICE, parse_request("restore", "demo", files=["hello.txt"])
        )


def test_approval_actions_closed_by_default_in_service(tmp_path, monkeypatch):
    """systemd 服务里默认关闭：即使持有合法会话也不得进入审批编排。"""
    monkeypatch.setenv("INVOCATION_ID", "test-service")
    monkeypatch.delenv(git_runtime.APPROVAL_ENV, raising=False)
    sandbox.set_session(store.create(ALICE)["id"])
    monkeypatch.setattr(
        git_actions, "perform",
        lambda *a, **k: pytest.fail("阶段开关关闭时不得进入审批编排"),
    )
    with pytest.raises(git_runtime.GitDenied) as info:
        git_runtime.run_git(
            ALICE, parse_request("restore", "demo", files=["hello.txt"])
        )
    assert "未启用" in str(info.value) or "开关" in str(info.value)


def test_approval_actions_open_only_with_explicit_switch(tmp_path, monkeypatch):
    """显式开关只放行进入审批：不自动授权、不执行、不写文件。"""
    monkeypatch.setenv("INVOCATION_ID", "test-service")
    monkeypatch.setenv(git_runtime.APPROVAL_ENV, "1")
    project = _approval_project()
    hello = project / "hello.txt"
    hello.write_text("dirty\n", encoding="utf-8")

    def perform(owner, session, request, work, step, remote_step):
        return (False, "已提交网页审批，需要用户确认后重新执行：restore", False)

    session, record, probe = _approval_setup(monkeypatch, tmp_path, perform)
    monkeypatch.setattr(execution, "_write_back",
                        lambda *a, **k: pytest.fail("未批准不得回写"))
    outcome = git_runtime.run_git(
        ALICE, parse_request("restore", "demo", files=["hello.txt"])
    )
    assert outcome.ok is False and "确认" in outcome.text
    assert probe["calls"] == ["restore"]
    assert hello.read_text(encoding="utf-8") == "dirty\n"
    assert record["saved"] == []


def test_clone_publish_keeps_only_owner_executable_bit(tmp_path):
    """clone 发布只给 0644 / 0744，绝不继承 setuid / setgid / sticky。"""
    source = tmp_path / "tool.sh"
    source.write_text("#!/bin/sh\necho hi\n", encoding="utf-8")
    os.chmod(source, 0o4755)
    target = tmp_path / "published.sh"
    git_runtime._copy_plain(str(source), str(target))
    assert target.read_text(encoding="utf-8") == "#!/bin/sh\necho hi\n"
    mode = stat.S_IMODE(os.stat(target).st_mode)
    assert mode == 0o744, oct(mode)
    assert not (mode & (stat.S_ISUID | stat.S_ISGID | stat.S_ISVTX))

    plain = tmp_path / "plain.txt"
    plain.write_text("x", encoding="utf-8")
    os.chmod(plain, 0o660)
    plain_target = tmp_path / "plain-out.txt"
    git_runtime._copy_plain(str(plain), str(plain_target))
    assert stat.S_IMODE(os.stat(plain_target).st_mode) == 0o644


def test_approval_reparse_default_empty_files_is_none(tmp_path, monkeypatch):
    """GitRequest.files 默认 ()：remote / pull / push 重新 parse 时按“未提供”处理。"""
    _approval_project()

    def perform(owner, session, request, work, step, remote_step):
        return (False, "已提交网页审批，需要用户确认后重新执行：审批", False)

    _session, _record, probe = _approval_setup(monkeypatch, tmp_path, perform)
    requests = (
        parse_request("push", "demo", branch="main"),
        parse_request("pull", "demo", branch="main"),
        parse_request("remote", "demo", url="https://github.com/fixture/test.git"),
    )
    for request in requests:
        assert request.files == ()
        outcome = git_runtime.run_git(ALICE, request)
        assert outcome.ok is False and "确认" in outcome.text, outcome.text
    assert probe["calls"] == ["push", "pull", "remote"]


def test_switch_checks_ignored_files_and_refuses(tmp_path, monkeypatch):
    """switch 的干净检查要带上 --ignored=matching，不能覆盖被忽略的文件。"""
    project = _approval_project()
    (project / "a.txt").write_text("x", encoding="utf-8")
    runs = []

    def run_unit(argv):
        runs.append(list(argv))
        if "status" in argv:
            return (0, b"## main\0!! ignored.bin\0", False, False, False)
        pytest.fail("有被忽略文件时不应真正执行 switch")

    _install_fake_execution(monkeypatch, tmp_path, run_unit, repo_exists=True)
    monkeypatch.setattr(execution_policy, "resolve_policy", lambda owner: _policy())
    with pytest.raises(git_runtime.GitDenied):
        git_runtime.run_git(ALICE, parse_request("switch", "demo", branch="main"))
    status_argv = [argv for argv in runs if "status" in argv][0]
    assert "--ignored=matching" in status_argv


def test_switch_writeback_partial_failure_is_not_ok(tmp_path, monkeypatch):
    """回写“未全部成功”必须返回 ok=False，不能当成功。"""
    project = _approval_project()
    (project / "a.txt").write_text("one", encoding="utf-8")

    def run_unit(argv):
        if "status" in argv:
            return (0, b"## main\0", False, False, False)
        if "ls-files" in argv:
            return (0, b"a.txt\0", False, False, False)
        return (0, b"", False, False, False)

    def copy(_src, work, _uid):
        pathlib.Path(work, "a.txt").write_text("one", encoding="utf-8")
        return {"a.txt": hashlib.sha256(b"one").hexdigest()}

    _install_fake_execution(monkeypatch, tmp_path, run_unit, copy=copy)
    monkeypatch.setattr(execution_policy, "resolve_policy", lambda owner: _policy())
    monkeypatch.setattr(git_runtime, "_preflight_writeback", lambda *a, **k: None)
    monkeypatch.setattr(
        execution, "_write_back",
        lambda *a, **k: ["回写未全部成功，已保留原文件（未执行删除）"],
    )
    outcome = git_runtime.run_git(ALICE, parse_request("switch", "demo", branch="main"))
    assert outcome.ok is False and outcome.text.startswith("错误：")


def test_approval_pull_writeback_partial_failure_is_not_ok(tmp_path, monkeypatch):
    """审批 pull 的回写未全部成功也必须 ok=False。"""
    project = _approval_project()
    (project / "hello.txt").write_text("one\n", encoding="utf-8")

    def perform(owner, session, request, work, step, remote_step):
        pathlib.Path(work, "hello.txt").write_text("new\n", encoding="utf-8")
        return (True, "已拉取并快进合并分支 main", True)

    def run_unit(argv):
        if "ls-files" in argv:
            return (0, b"hello.txt\0", False, False, False)
        return (0, b"", False, False, False)

    _session, _record, _probe = _approval_setup(
        monkeypatch, tmp_path, perform, run_unit=run_unit, copy=_copy_hello("one\n")
    )
    monkeypatch.setattr(
        execution, "_write_back",
        lambda *a, **k: ["回写未全部成功，已保留原文件（未执行删除）"],
    )
    outcome = git_runtime.run_git(ALICE, parse_request("pull", "demo", branch="main"))
    assert outcome.ok is False and outcome.text.startswith("错误：")
