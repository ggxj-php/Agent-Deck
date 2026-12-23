"""执行副本、回写与 Git 项目根都绑定服务端会话身份。"""
import contextlib
import os
from types import SimpleNamespace

import pytest

from deck import execution, git_actions, git_runtime, sandbox

OWNER = 1001
SESSION_A = "session-a"
SESSION_B = "session-b"


def _write(path, text="print('ok')\n"):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as handle:
        handle.write(text)


@pytest.fixture(autouse=True)
def workspace(tmp_path, monkeypatch):
    sandbox.set_owner(None)
    sandbox.set_session(None)
    monkeypatch.setattr(sandbox, "WORKSPACE", str(tmp_path / "workspace"))
    os.makedirs(sandbox.WORKSPACE, exist_ok=True)
    yield
    sandbox.set_owner(None)
    sandbox.set_session(None)


def test_resolve_source_is_scoped_to_current_session():
    sandbox.set_owner(OWNER)
    sandbox.set_session(SESSION_A)
    root_a = sandbox.user_workspace(OWNER, session_id=SESSION_A)
    root_b = sandbox.user_workspace(OWNER, session_id=SESSION_B)
    _write(os.path.join(root_a, "only-a.py"))

    spec = execution.TaskSpec(owner=OWNER, language="python", path="only-a.py")
    full, rel, is_skill = execution._resolve_source(spec, str(OWNER), "python")
    assert full == os.path.realpath(os.path.join(root_a, "only-a.py"))
    assert rel == "only-a.py"
    assert is_skill is False

    sandbox.set_session(SESSION_B)
    with pytest.raises(execution.ExecutionDenied):
        execution._resolve_source(spec, str(OWNER), "python")
    assert not os.path.exists(os.path.join(root_b, "only-a.py"))


def test_copy_and_writeback_keep_the_captured_session(monkeypatch):
    sandbox.set_owner(OWNER)
    sandbox.set_session(SESSION_A)
    root_a = os.path.realpath(sandbox.user_workspace(OWNER, session_id=SESSION_A))
    root_b = os.path.realpath(sandbox.user_workspace(OWNER, session_id=SESSION_B))
    _write(os.path.join(root_a, "main.py"))
    seen = {}

    @contextlib.contextmanager
    def fake_staging(_owner, uid=None):
        yield SimpleNamespace(
            path=os.path.join(root_a, "fake-task"),
            work=os.path.join(root_a, "fake-work"),
            scratch=os.path.join(root_a, "fake-scratch"),
            uid=uid or 200001,
        )

    def fake_copy(src_root, _work, _uid, _gid, _excludes):
        seen["copy"] = os.path.realpath(src_root)
        # 任务执行期间线程身份漂移也不能把副本改去另一个会话。
        sandbox.set_session(SESSION_B)
        return {}, {"links": 0, "special": 0, "entries": 1}

    def fake_writeback(writeback_root, _work, _baseline, _excludes, **_kwargs):
        seen["writeback"] = os.path.realpath(writeback_root)
        return ["ok"]

    monkeypatch.setattr(execution, "isolation_enabled", lambda: True)
    monkeypatch.setattr(execution, "_authorized_policy", lambda _owner: object())
    monkeypatch.setattr(execution, "_require_network_allowed", lambda *_args: None)
    monkeypatch.setattr(execution, "effective_network", lambda *_args: False)
    monkeypatch.setattr(execution, "probe", lambda: (True, ""))
    monkeypatch.setattr(execution, "_assign_uid", lambda _owner: 200001)
    monkeypatch.setattr(execution, "_acquire_slot", lambda _owner: object())
    monkeypatch.setattr(execution, "_release_slot", lambda _lock: None)
    monkeypatch.setattr(execution, "task_staging", fake_staging)
    monkeypatch.setattr(execution, "_copy_workspace", fake_copy)
    monkeypatch.setattr(execution, "_build_rootdir", lambda *_args: ("fake-root", []))
    monkeypatch.setattr(
        execution, "_build_steps",
        lambda *_args: [{"argv": ["python"], "compile": False, "stdin": "keep"}],
    )
    monkeypatch.setattr(execution, "_env_argv", lambda _skill: [])
    monkeypatch.setattr(execution, "_unit_properties", lambda *_args: [])
    monkeypatch.setattr(
        execution, "_run_unit",
        lambda *_args: (0, b"", False, False, False),
    )
    monkeypatch.setattr(execution, "_write_back", fake_writeback)

    result = execution.run_task(
        execution.TaskSpec(owner=OWNER, language="python", path="main.py")
    )

    assert result.exit_code == 0
    assert seen == {"copy": root_a, "writeback": root_a}
    assert seen["copy"] != root_b


def test_git_project_root_uses_current_session():
    sandbox.set_owner(OWNER)
    sandbox.set_session(SESSION_A)
    root_a = os.path.realpath(sandbox.user_workspace(OWNER, session_id=SESSION_A))
    os.makedirs(os.path.join(root_a, "project"))
    project_a = git_runtime._resolve_project(OWNER, "project")

    sandbox.set_session(SESSION_B)
    root_b = os.path.realpath(sandbox.user_workspace(OWNER, session_id=SESSION_B))
    project_b = git_runtime._resolve_project(OWNER, "project")

    assert project_a == os.path.join(root_a, "project")
    assert project_b == os.path.join(root_b, "project")
    assert project_a != project_b


def test_git_approval_uses_the_captured_session(monkeypatch):
    sandbox.set_owner(OWNER)
    sandbox.set_session(SESSION_B)
    seen = {}

    def fake_perform(owner, session, request, work, step, remote_step):
        seen["session"] = session
        return False, "未批准", False

    monkeypatch.setattr(git_actions, "perform", fake_perform)
    result = git_runtime._execute_approval(
        OWNER,
        SimpleNamespace(action="remote", path="project"),
        staging=SimpleNamespace(work="/tmp/git-work"),
        project="/tmp/git-project",
        baseline={},
        step=lambda *_args: None,
        ro_entries=[],
        session=SESSION_A,
    )

    assert seen["session"] == SESSION_A
    assert result.ok is False
