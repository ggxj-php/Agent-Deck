"""会话隔离下的交付与清理：下载令牌、公网分享、渲染保存、TTL 清理。"""
import json
import os
import time
from pathlib import Path

import pytest

from deck import cleanup, sandbox, share
from deck.tools import download, render

MB = 1024 * 1024
_MISSING = object()


def _raw_thread_local(obj, name):
    return getattr(obj, name, _MISSING)


def _restore_thread_local(obj, name, value):
    if value is _MISSING:
        try:
            delattr(obj, name)
        except AttributeError:
            pass
    else:
        setattr(obj, name, value)


@pytest.fixture(autouse=True)
def _identity():
    """每个用例都从无身份开始，结束后恢复线程本地身份。"""
    old_owner, old_session = sandbox.current_owner(), sandbox.current_session()
    old_dl_owner = _raw_thread_local(download._OWNER, "value")
    old_dl_session = _raw_thread_local(download._SESSION, "value")
    sandbox.set_owner(None)
    sandbox.set_session(None)
    _restore_thread_local(download._OWNER, "value", _MISSING)
    _restore_thread_local(download._SESSION, "value", _MISSING)
    yield
    sandbox.set_owner(old_owner)
    sandbox.set_session(old_session)
    _restore_thread_local(download._OWNER, "value", old_dl_owner)
    _restore_thread_local(download._SESSION, "value", old_dl_session)


def _write(path, data):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(data, encoding="utf-8")
    return path


def _sparse(path, size, mtime):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "wb") as fp:
        fp.truncate(size)
    os.utime(path, (mtime, mtime))
    return path


def test_delivery_scope(tmp_path, monkeypatch):
    monkeypatch.setattr(sandbox, "WORKSPACE", str(tmp_path))
    owner = 1001
    sandbox.set_owner(owner)
    sandbox.set_session("A")
    download.set_owner(owner)

    root_a = Path(sandbox.user_workspace(owner, session_id="A"))
    _write(root_a / "notes" / "same.txt", "from A")
    _write(root_a / "notes" / "only-a.txt", "only A")
    link_a = json.loads(download.make_download_link("notes/same.txt"))
    assert link_a["ok"] and link_a["url"].startswith("/d/")
    token_a = link_a["url"].rsplit("/", 1)[-1]
    item_a = download.lookup(token_a, owner)
    assert item_a and item_a["session"] == "A"

    # 同一账号的另一个会话有同名文件，只能拿到自己的；跨会话相对/绝对路径都发不起链接。
    sandbox.set_session("B")
    root_b = Path(sandbox.user_workspace(owner, session_id="B"))
    _write(root_b / "notes" / "same.txt", "from B")
    link_b = json.loads(download.make_download_link("notes/same.txt"))
    assert link_b["ok"]
    token_b = link_b["url"].rsplit("/", 1)[-1]
    item_b = download.lookup(token_b, owner)
    assert item_b and item_b["session"] == "B"
    for bad in (
        "notes/only-a.txt",
        "../A/notes/only-a.txt",
        str(root_a / "notes" / "only-a.txt"),
    ):
        assert "error" in json.loads(download.make_download_link(bad)), bad

    # 原令牌绑定创建时的 A 会话路径：此时线程在 B，仍然只能读 A 的原文件。
    assert Path(download.file_path(item_a)).resolve() == (root_a / "notes" / "same.txt").resolve()
    assert Path(download.file_path(item_a)).read_text(encoding="utf-8") == "from A"
    assert Path(download.file_path(item_b)).resolve() == (root_b / "notes" / "same.txt").resolve()
    assert Path(download.file_path(item_b)).read_text(encoding="utf-8") == "from B"

    # 模拟 HTTP 入口：线程里没有会话身份，原下载依旧有效。
    sandbox.set_session(None)
    assert download.lookup(token_a, owner) is not None
    assert Path(download.file_path(item_a)).resolve() == (root_a / "notes" / "same.txt").resolve()


def test_download_browser_file_roundtrip(tmp_path, monkeypatch):
    monkeypatch.setattr(sandbox, "WORKSPACE", str(tmp_path))
    owner = 1002
    sandbox.set_owner(owner)
    sandbox.set_session("A")
    download.set_owner(owner)

    browser_dir = Path(sandbox.browser_workspace(owner, session_id="A"))
    _write(browser_dir / "shot.png", "browser-shot")
    link = json.loads(download.make_download_link(f"browser/{owner}/shot.png"))
    assert link["ok"]
    item = download.lookup(link["url"].rsplit("/", 1)[-1], owner)
    assert item and item["path"] == "browser/shot.png"

    # HTTP 回查没有线程会话，仍按令牌记录的会话根找回会话浏览器里的原文件。
    sandbox.set_session(None)
    full = download.file_path(item)
    assert Path(full).resolve() == (browser_dir / "shot.png").resolve()
    assert Path(full).read_text(encoding="utf-8") == "browser-shot"


def test_share_scope(tmp_path, monkeypatch):
    monkeypatch.setattr(sandbox, "WORKSPACE", str(tmp_path))
    cache = tmp_path / "shares-cache"
    monkeypatch.setattr(share, "DIR", str(cache))
    monkeypatch.setattr(share, "INDEX", str(tmp_path / "public_links.json"))
    monkeypatch.setattr(share, "base_url", lambda: "https://files.test")
    monkeypatch.setattr(share, "_LINKS", {})
    monkeypatch.setattr(share, "_ORDER", [])
    monkeypatch.setattr(share, "_loaded", False)

    owner = 2001
    sandbox.set_owner(owner)
    sandbox.set_session("A")
    root_a = Path(sandbox.user_workspace(owner, session_id="A"))
    _write(root_a / "clip.mp3", "A-audio")
    info_a, error_a = share.make("clip.mp3")
    assert info_a and not error_a
    token_a = info_a["token"]

    sandbox.set_session("B")
    root_b = Path(sandbox.user_workspace(owner, session_id="B"))
    _write(root_b / "clip.mp3", "B-audio")
    info_b, error_b = share.make("clip.mp3")
    assert info_b and not error_b
    assert info_b["token"] != token_a
    # B 不能用别的会话根当源文件。
    assert share.make("../A/clip.mp3")[0] is None
    assert share.make(str(root_a / "clip.mp3"))[0] is None

    # 分享已复制成独立缓存，切会话/匿名回查不影响原链接。
    sandbox.set_session(None)
    item_a = share.lookup(token_a)
    item_b = share.lookup(info_b["token"])
    assert item_a and item_b
    assert Path(item_a["path"]).read_text(encoding="utf-8") == "A-audio"
    assert Path(item_b["path"]).read_text(encoding="utf-8") == "B-audio"


def test_render_scope(tmp_path, monkeypatch):
    monkeypatch.setattr(sandbox, "WORKSPACE", str(tmp_path))
    owner = 3001
    sandbox.set_owner(owner)
    sandbox.set_session("A")
    root_a = Path(sandbox.user_workspace(owner, session_id="A"))
    aid_a = render._store("<html><body>A</body></html>", "会话渲染 A")
    info_a = render.save_artifact(aid_a, "artifacts/card.html")
    assert info_a["saved_path"] == "artifacts/card.html"
    saved_a = root_a / "artifacts" / "card.html"
    assert saved_a.is_file() and "A" in saved_a.read_text(encoding="utf-8")

    sandbox.set_session("B")
    root_b = Path(sandbox.user_workspace(owner, session_id="B"))
    aid_b = render._store("<html><body>B</body></html>", "会话渲染 B")
    info_b = render.save_artifact(aid_b, "artifacts/card.html")
    assert info_b["saved_path"] == "artifacts/card.html"
    saved_b = root_b / "artifacts" / "card.html"
    assert saved_b.is_file() and "B" in saved_b.read_text(encoding="utf-8")
    assert "A" in saved_a.read_text(encoding="utf-8")

    with pytest.raises(ValueError):
        render.save_artifact(aid_b, "../A/artifacts/card.html")
    assert "A" in saved_a.read_text(encoding="utf-8")


def test_cleanup_scope(tmp_path, monkeypatch):
    ws = tmp_path / "workspace"
    ws.mkdir()
    monkeypatch.setattr(cleanup, "WORKSPACE", str(ws))
    monkeypatch.setattr(cleanup, "PROJECTS_DIR", str(ws / "projects"))
    monkeypatch.setattr(sandbox, "WORKSPACE", str(ws))

    owner = 4001
    root_a = Path(sandbox.user_workspace(owner, session_id="A"))
    root_b = Path(sandbox.user_workspace(owner, session_id="B"))
    standalone = ws / "users" / "4002" / "standalone"
    now = time.time()
    old_ts = now - 13 * 3600
    fresh_ts = now - 3600

    # 这些符合旧清理规则且属于新会话根，应清掉。
    _sparse(root_a / "out.pptx", 21 * MB, old_ts)
    _sparse(root_a / "projects" / "p" / "part.bin", 22 * MB, old_ts)
    _sparse(root_a / "browser" / "blob.unknown", 26 * MB, old_ts)
    _sparse(standalone / "stand.pptx", 23 * MB, old_ts)
    _sparse(ws / "old-root.pptx", 24 * MB, old_ts)

    # 其他会话/旧数据/共享目录/链接目标都必须保持原样。
    _sparse(root_a / "keep.bin", 25 * MB, old_ts)
    _sparse(root_b / "keep.bin", 25 * MB, old_ts)
    _sparse(root_b / "fresh.pptx", 25 * MB, fresh_ts)
    _sparse(ws / "users" / str(owner) / "legacy.pptx", 25 * MB, old_ts)
    _sparse(ws / "skills" / "big.pptx", 25 * MB, old_ts)
    _sparse(ws / "uploads" / "big.pptx", 25 * MB, old_ts)

    outside = tmp_path / "outside"
    _sparse(outside / "big.pptx", 25 * MB, old_ts)
    os.symlink(str(root_b / "keep.bin"), str(root_a / "link.pptx"))
    os.symlink(str(outside), str(root_a / "linked-dir"))

    outside_user = tmp_path / "outside-user"
    _sparse(outside_user / "sessions" / "SX" / "out.pptx", 25 * MB, old_ts)
    os.symlink(str(outside_user), str(ws / "users" / "4003"))

    files, dirs, freed = cleanup.sweep(hours=12, now=now)
    assert (files, dirs, freed) == (5, 0, 116 * MB)
    assert not (root_a / "out.pptx").exists()
    assert not (root_a / "projects" / "p" / "part.bin").exists()
    assert not (root_a / "browser" / "blob.unknown").exists()
    assert not (standalone / "stand.pptx").exists()
    assert not (ws / "old-root.pptx").exists()
    for path in (
        root_a / "keep.bin",
        root_b / "keep.bin",
        root_b / "fresh.pptx",
        ws / "users" / str(owner) / "legacy.pptx",
        ws / "skills" / "big.pptx",
        ws / "uploads" / "big.pptx",
        outside / "big.pptx",
        outside_user / "sessions" / "SX" / "out.pptx",
    ):
        assert path.exists(), path
    assert (root_a / "link.pptx").is_symlink()
    assert (root_a / "linked-dir").is_symlink()
    assert (ws / "users" / "4003").is_symlink()
