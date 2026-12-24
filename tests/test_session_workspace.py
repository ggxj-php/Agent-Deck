"""账号 + 会话级工作区隔离：沙箱根、浏览器映射和后台任务都绑定同一对身份。"""
import json
import os
import threading
from pathlib import Path

import pytest

from deck import sandbox
from deck.tools import files, jobs


@pytest.fixture(autouse=True)
def identity(monkeypatch, tmp_path):
    """把 workspace 换到临时目录，测试前后复位线程身份。"""
    ws = tmp_path / "workspace"
    ws.mkdir()
    monkeypatch.setattr(sandbox, "WORKSPACE", str(ws))
    monkeypatch.setattr(jobs, "_RESULT_DIR", str(tmp_path / "job_results"))
    old_owner, old_session = sandbox.current_owner(), sandbox.current_session()
    sandbox.set_owner(None)
    sandbox.set_session(None)
    yield ws
    sandbox.set_session(None)
    sandbox.set_owner(None)
    sandbox.set_session(old_session)
    sandbox.set_owner(old_owner)


def _use(owner, session):
    sandbox.set_owner(owner)
    sandbox.set_session(session)


def test_session_root(identity):
    ws = identity
    alice_a = sandbox.user_workspace("alice", session_id="A")
    alice_b = sandbox.user_workspace("alice", session_id="B")
    bob_a = sandbox.user_workspace("bob", session_id="A")
    assert len({os.path.realpath(p) for p in (alice_a, alice_b, bob_a)}) == 3
    assert alice_a.endswith(os.path.join("users", "alice", "sessions", "A"))
    assert alice_b.endswith(os.path.join("users", "alice", "sessions", "B"))
    assert bob_a.endswith(os.path.join("users", "bob", "sessions", "A"))
    assert isinstance(sandbox.user_container("alice"), str)
    assert os.path.realpath(sandbox.user_container("alice")) == os.path.realpath(
        os.path.join(ws, "users", "alice"))
    with pytest.raises(ValueError):
        sandbox.user_container(None)

    # 线程里的身份就是默认身份；显式 session_id 可以覆盖线程会话供服务回查。
    _use("alice", "A")
    assert sandbox.user_workspace() == alice_a
    assert sandbox.user_workspace("alice", session_id="B") == alice_b
    assert sandbox.safe_path("note.txt", owner="alice", session_id="B") == \
        os.path.join(os.path.realpath(alice_b), "note.txt")

    # 同用户两个会话、不同用户同名会话，写同名文件互不串读，同会话续聊仍在。
    files.write_file("report.txt", "alice-A-secret")
    _use("alice", "B")
    files.write_file("report.txt", "alice-B-secret")
    assert files.read_file("report.txt") == "alice-B-secret"
    _use("bob", "A")
    files.write_file("report.txt", "bob-A-secret")
    assert files.read_file("report.txt") == "bob-A-secret"
    _use("alice", "A")
    assert files.read_file("report.txt") == "alice-A-secret"

    # 跨会话 / 跨用户的相对路径、绝对路径和前缀都不能通过。
    for bad in ("../B/report.txt", os.path.join(alice_b, "report.txt"),
                "users/bob/sessions/A/report.txt"):
        with pytest.raises(ValueError):
            files.read_file(bad)
        with pytest.raises(ValueError):
            files.write_file(bad, "pwn")
    with pytest.raises(ValueError):
        files.delete_file(os.path.join(alice_b, "report.txt"))
    assert files.read_file("report.txt") == "alice-A-secret"

    # 拒绝非法会话标识。
    for bad_sid in ("..", ".", "../x", "a/b", "a\\b", "x\x00y"):
        with pytest.raises(ValueError):
            sandbox.user_workspace("alice", session_id=bad_sid)


def test_standalone_root_is_independent_of_session_dirs(identity):
    ws = identity
    _use("alice", None)
    standalone = sandbox.user_workspace()
    assert os.path.realpath(standalone) == os.path.realpath(
        os.path.join(ws, "users", "alice", "standalone"))
    assert os.path.realpath(standalone) != os.path.realpath(
        os.path.join(ws, "users", "alice"))
    files.write_file("compat.txt", "standalone-only")
    _use("alice", "A")
    assert "不存在" in files.read_file("compat.txt")
    files.write_file("session.txt", "session-only")
    _use("alice", None)
    assert "不存在" in files.read_file("session.txt")
    assert "已写入" in files.write_file("compat.txt", "still-standalone")
    assert files.read_file("compat.txt") == "still-standalone"


def test_links_in_roots_are_rejected(identity):
    ws = identity
    # 会话根里的链接逃逸到另一个会话。
    _use("alice", "A")
    alice_a = sandbox.user_workspace()
    _use("alice", "B")
    alice_b = sandbox.user_workspace()
    files.write_file("leak.txt", "b-secret")
    _use("alice", "A")
    os.symlink(alice_b, os.path.join(alice_a, "leak"))
    with pytest.raises(ValueError):
        files.read_file("leak/leak.txt")
    with pytest.raises(ValueError):
        files.write_file("leak/pwn.txt", "pwn")

    # standalone 指向旧用户根（或会话根）的链接必须拒绝。
    old_carol = os.path.join(ws, "users", "carol")
    os.makedirs(old_carol, exist_ok=True)
    os.symlink(old_carol, os.path.join(old_carol, "standalone"))
    _use("carol", None)
    with pytest.raises(ValueError):
        sandbox.user_workspace()

    # sessions 容器是链接时，新会话根拒绝。
    dave = os.path.join(ws, "users", "dave")
    os.makedirs(dave, exist_ok=True)
    os.symlink(dave, os.path.join(dave, "sessions"))
    with pytest.raises(ValueError):
        sandbox.user_workspace("dave", session_id="A")

    # 旧用户根本身是链接：用户可见根和内部 user_container 都不能信任它。
    bob_real = os.path.join(ws, "users", "bob-real")
    os.makedirs(bob_real, exist_ok=True)
    os.symlink(bob_real, os.path.join(ws, "users", "eve"))
    with pytest.raises(ValueError):
        sandbox.user_workspace("eve", session_id="A")
    with pytest.raises(ValueError):
        sandbox.user_container("eve")


def test_delete_session_workspace_is_scoped_idempotent_and_link_safe(identity, tmp_path):
    alice_a = sandbox.user_workspace("alice", session_id="A")
    alice_b = sandbox.user_workspace("alice", session_id="B")
    bob_a = sandbox.user_workspace("bob", session_id="A")
    for root, name in ((alice_a, "a.txt"), (alice_b, "b.txt"), (bob_a, "a.txt")):
        with open(os.path.join(root, "nested-" + name), "w", encoding="utf-8") as fh:
            fh.write(name)
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "keep.txt").write_text("keep", encoding="utf-8")
    # 目标工作区里的链接只删链接本身，不能把外部目录或另一个会话带走。
    os.symlink(alice_b, os.path.join(alice_a, "link-to-b"))
    os.symlink(outside, os.path.join(alice_a, "link-outside"))

    assert sandbox.delete_session_workspace("alice", "A") is True
    assert not os.path.lexists(alice_a)
    assert (Path(alice_b) / "nested-b.txt").read_text(encoding="utf-8") == "b.txt"
    assert (Path(bob_a) / "nested-a.txt").read_text(encoding="utf-8") == "a.txt"
    assert (outside / "keep.txt").read_text(encoding="utf-8") == "keep"
    assert sandbox.delete_session_workspace("alice", "A") is False
    assert not os.path.lexists(alice_a)

    # 会话根本身是链接：拒绝删除链接指向的内容。
    alice_c = sandbox.user_workspace("alice", session_id="C")
    os.rmdir(alice_c)
    os.symlink(outside, alice_c)
    with pytest.raises(ValueError):
        sandbox.delete_session_workspace("alice", "C")
    assert (outside / "keep.txt").read_text(encoding="utf-8") == "keep"
    with pytest.raises(ValueError):
        sandbox.delete_session_workspace("alice", "../C")


def test_browser_mapping_is_session_scoped(identity):
    ws = identity
    alice_a = sandbox.browser_workspace("alice", session_id="A")
    alice_b = sandbox.browser_workspace("alice", session_id="B")
    assert len({os.path.realpath(alice_a), os.path.realpath(alice_b)}) == 2
    assert os.path.realpath(alice_a) == os.path.realpath(
        os.path.join(sandbox.user_workspace("alice", session_id="A"), "browser"))
    _use("alice", "A")
    assert sandbox.safe_path("browser") == os.path.realpath(alice_a)
    files.write_file("browser/alice/shot.png", "a-shot")
    # 浏览器写入接口返回的真实绝对路径，必须能用文件工具按同一会话读回。
    abs_shot = os.path.join(alice_a, "abs-shot.png")
    with open(abs_shot, "w", encoding="utf-8") as fh:
        fh.write("abs-a-shot")
    assert files.read_file(abs_shot) == "abs-a-shot"
    _use("alice", "B")
    assert "不存在" in files.read_file("browser/alice/shot.png")
    with pytest.raises(ValueError):
        files.read_file(abs_shot)
    files.write_file("browser/alice/shot.png", "b-shot")
    _use("alice", "A")
    assert files.read_file("browser/alice/shot.png") == "a-shot"
    # 会话浏览器根不能借链接跳到另一个会话根。
    os.symlink(alice_b, os.path.join(alice_a, "other"))
    with pytest.raises(ValueError):
        files.read_file("browser/alice/other/shot.png")
    with pytest.raises(ValueError):
        files.read_file("browser/A/shot.png")
    # 无会话保留旧映射 workspace/browser/<uid>，且与会话根分开。
    _use("alice", None)
    legacy = sandbox.browser_workspace()
    assert os.path.realpath(legacy) == os.path.realpath(
        os.path.join(ws, "browser", "alice"))
    assert os.path.realpath(legacy) != os.path.realpath(alice_a)


def test_rejects_access_to_another_users_browser(identity):
    _use("alice", "A")
    with pytest.raises(ValueError):
        files.read_file("browser/bob/shot.png")
    with pytest.raises(ValueError):
        files.write_file("browser/bob/x.txt", "x")


def test_job_scope(identity):
    _use("alice", "A")
    out = json.loads(jobs.start_job("scoped job", lambda: "alice-a-result"))
    jid = out["job_id"]
    assert "alice-a-result" in jobs.job_output(jid, wait=True, timeout_ms=3000)
    assert jid in jobs.job_list()

    # 同用户另一会话：不能列出、取回或取消。
    _use("alice", "B")
    assert "没有后台任务" in jobs.job_list()
    assert "找不到" in jobs.job_output(jid)
    assert "找不到" in jobs.job_kill(jid)
    # 不同用户同名会话也不行。
    _use("bob", "A")
    assert "没有后台任务" in jobs.job_list()
    assert "找不到" in jobs.job_output(jid, wait=True, timeout_ms=100)
    assert "找不到" in jobs.job_kill(jid)
    # 原会话仍可取回。
    _use("alice", "A")
    assert "alice-a-result" in jobs.job_output(jid, wait=True, timeout_ms=3000)
    assert jid in jobs.job_list()


def test_background_job_runs_in_its_own_session(identity):
    _use("alice", "A")
    out = json.loads(jobs.start_job(
        "writes in session", lambda: files.write_file("from-job.txt", "A-job")))
    jid = out["job_id"]
    assert "已写入" in jobs.job_output(jid, wait=True, timeout_ms=3000)
    _use("alice", "A")
    assert files.read_file("from-job.txt") == "A-job"
    _use("alice", "B")
    assert "不存在" in files.read_file("from-job.txt")


def test_concurrent_sessions_do_not_cross_read(identity):
    errors = []

    def worker(session, content):
        try:
            _use("alice", session)
            for index in range(20):
                files.write_file("shared-name.txt", f"{content}-{index}")
                text = files.read_file("shared-name.txt")
                assert text == f"{content}-{index}", (session, text)
                assert "shared-name.txt" in files.list_files(".")
        except Exception as exc:  # noqa: BLE001
            errors.append(exc)

    threads = [
        threading.Thread(target=worker, args=("A", "a")),
        threading.Thread(target=worker, args=("B", "b")),
    ]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=10)
    assert not errors, errors
    assert not any(thread.is_alive() for thread in threads)
