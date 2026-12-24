"""删除会话时同步删除其私有工作区与上传索引，且隔离其他会话/用户。"""
import importlib.util
import json
import os
import sys
import types
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi import HTTPException

from deck import auth, db, sandbox, store, uploads


def _import_web_app():
    """只为 import 期补上与本测试无关的环境缺口（同 test_session_uploads）。"""
    if "deck.web.app" in sys.modules:
        return sys.modules["deck.web.app"]
    stubbed_ws = None
    if importlib.util.find_spec("websockets") is None:
        stubbed_ws = types.ModuleType("websockets")
        sys.modules["websockets"] = stubbed_ws
    real_isdir = os.path.isdir
    os.path.isdir = lambda path: True if str(path) == "/usr/share/novnc" else real_isdir(path)
    try:
        from deck.web import app as app_module
    finally:
        os.path.isdir = real_isdir
        if stubbed_ws is not None:
            sys.modules.pop("websockets", None)
    return app_module


web_app = _import_web_app()


@pytest.fixture
def env(tmp_path, monkeypatch):
    ws = tmp_path / "workspace"
    ws.mkdir()
    monkeypatch.setattr(sandbox, "WORKSPACE", str(ws))
    monkeypatch.setattr(uploads, "INDEX_PATH", str(tmp_path / "upload_index.json"))
    monkeypatch.setattr(uploads, "STAGING_DIR", str(tmp_path / "staging"))
    monkeypatch.setattr(db, "DB_PATH", str(tmp_path / "test.db"))
    monkeypatch.setattr(db, "_ready", False)
    db.init()
    user, err = auth.create_user("alice", "password123")
    assert not err, err
    monkeypatch.setattr(web_app, "hub", SimpleNamespace(live=lambda sid: None))
    old_owner, old_session = sandbox.current_owner(), sandbox.current_session()
    sandbox.set_owner(None)
    sandbox.set_session(None)
    yield tmp_path, user
    sandbox.set_owner(old_owner)
    sandbox.set_session(old_session)


def _request(user):
    return SimpleNamespace(
        state=SimpleNamespace(user=user),
        headers={},
        cookies={},
        client=SimpleNamespace(host="127.0.0.1"),
        url=SimpleNamespace(scheme="http"),
    )


def test_delete_session_removes_only_its_workspace_and_upload_records(env):
    tmp_path, user = env
    sess = store.create(user["id"], "带工作区的会话")
    other = store.create(user["id"], "另一个会话")
    root = Path(sandbox.user_workspace(user["id"], session_id=sess["id"]))
    other_root = Path(sandbox.user_workspace(user["id"], session_id=other["id"]))
    (root / "uploads").mkdir(parents=True)
    (root / "report.txt").write_text("target", encoding="utf-8")
    (root / "uploads" / "u1.txt").write_text("u1", encoding="utf-8")
    (other_root / "uploads").mkdir(parents=True)
    (other_root / "uploads" / "u2.txt").write_text("u2", encoding="utf-8")

    index = {
        "u1": {"file": "u1.txt", "owner": user["id"], "session": sess["id"], "kind": "file", "ts": 1},
        "u2": {"file": "u2.txt", "owner": user["id"], "session": other["id"], "kind": "file", "ts": 1},
        "u3": {"file": "u3.txt", "owner": user["id"], "kind": "file", "ts": 1},
    }
    Path(uploads.INDEX_PATH).write_text(json.dumps(index), encoding="utf-8")

    assert web_app.delete_session(sess["id"], _request(user)) == {"ok": True}

    assert not root.exists()
    assert (other_root / "uploads" / "u2.txt").is_file()
    assert store.get(user["id"], sess["id"]) is None
    assert store.get(user["id"], other["id"]) is not None
    left = json.loads(Path(uploads.INDEX_PATH).read_text(encoding="utf-8"))
    assert set(left) == {"u2", "u3"}

    # 上传索引清理后，后台 sweep 不应再把已删会话目录创建回来。
    uploads.sweep(ttl=0)
    assert not root.exists()


def test_delete_other_users_session_is_404_and_keeps_workspace(env):
    tmp_path, user = env
    bob, err = auth.create_user("bob", "password123")
    assert not err, err
    bob_sess = store.create(bob["id"], "bob 的会话")
    bob_root = Path(sandbox.user_workspace(bob["id"], session_id=bob_sess["id"]))
    (bob_root / "secret.txt").write_text("bob", encoding="utf-8")

    with pytest.raises(HTTPException) as raised:
        web_app.delete_session(bob_sess["id"], _request(user))
    assert raised.value.status_code == 404
    assert (bob_root / "secret.txt").is_file()
    assert store.get(bob["id"], bob_sess["id"]) is not None


def test_delete_running_session_is_rejected_before_cleanup(env, monkeypatch):
    tmp_path, user = env
    sess = store.create(user["id"], "运行中")
    root = Path(sandbox.user_workspace(user["id"], session_id=sess["id"]))
    (root / "working.txt").write_text("still running", encoding="utf-8")

    class RunningTurn:
        owner_id = user["id"]

        def state(self):
            return {"running": True}

    monkeypatch.setattr(web_app, "hub", SimpleNamespace(live=lambda sid: RunningTurn()))
    with pytest.raises(HTTPException) as raised:
        web_app.delete_session(sess["id"], _request(user))
    assert raised.value.status_code == 409
    assert (root / "working.txt").is_file()
    assert store.get(user["id"], sess["id"]) is not None


def test_delete_session_refuses_symlink_workspace_and_keeps_data(env, tmp_path):
    tmp_path, user = env
    sess = store.create(user["id"], "链接工作区")
    root = Path(sandbox.user_workspace(user["id"], session_id=sess["id"]))
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "keep.txt").write_text("keep", encoding="utf-8")
    os.rmdir(root)
    os.symlink(outside, root)
    index = {"u1": {"file": "u1.txt", "owner": user["id"], "session": sess["id"], "kind": "file", "ts": 1}}
    Path(uploads.INDEX_PATH).write_text(json.dumps(index), encoding="utf-8")

    with pytest.raises(HTTPException) as raised:
        web_app.delete_session(sess["id"], _request(user))
    assert raised.value.status_code == 503
    assert (outside / "keep.txt").read_text(encoding="utf-8") == "keep"
    assert store.get(user["id"], sess["id"]) is not None
    assert "u1" in json.loads(Path(uploads.INDEX_PATH).read_text(encoding="utf-8"))
