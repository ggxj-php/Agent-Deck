"""上传图片：只认真图、剥 EXIF、限制数量、TTL 清理。"""
import base64
import io
import json
import os
import time
from pathlib import Path

import pytest
from PIL import Image

from deck import uploads

MB = 1024 * 1024


@pytest.fixture(autouse=True)
def isolated(tmp_path, monkeypatch):
    # 本组使用无身份维护入口，不继承其他测试线程遗留的用户或会话。
    monkeypatch.setattr(uploads.sandbox, 'current_owner', lambda: None)
    monkeypatch.setattr(uploads.sandbox, 'current_session', lambda: None)
    monkeypatch.setattr(uploads, "upload_dir", lambda owner=None, **kw: str(tmp_path / "uploads"))
    monkeypatch.setattr(uploads, "INDEX_PATH", str(tmp_path / "index.json"))
    return tmp_path


def image_url(fmt="PNG", size=(64, 64), color=(200, 40, 40), exif=None):
    img = Image.new("RGB", size, color)
    buf = io.BytesIO()
    if exif is not None:
        img.save(buf, fmt, exif=exif)
    else:
        img.save(buf, fmt)
    mime = "image/png" if fmt == "PNG" else "image/jpeg"
    return "data:" + mime + ";base64," + base64.b64encode(buf.getvalue()).decode()


def test_真图能存下并记索引(isolated):
    refs, notes = uploads.save([image_url()])
    assert len(refs) == 1 and not notes
    ref = refs[0]
    assert ref["path"].startswith("uploads/")
    assert (isolated / "uploads" / ref["path"].split("/", 1)[1]).is_file()
    index = json.loads((isolated / "index.json").read_text(encoding="utf-8"))
    assert ref["id"] in index
    assert uploads.data_url(ref["id"]).startswith("data:image/")


@pytest.mark.parametrize("bad, keyword", [
    ("data:image/png;base64," + base64.b64encode(b"not an image at all" * 10).decode(), "真图片"),
    ("data:image/png;base64,!!!!notbase64!!!!", "base64"),
    ("https://evil.example/x.png", "内联"),
])
def test_假图片被拒(bad, keyword):
    refs, notes = uploads.save([bad])
    assert refs == []
    assert notes and keyword in notes[0]


def test_空输入直接返回空():
    refs, notes = uploads.save([])
    assert refs == [] and notes == []
    refs, notes = uploads.save([""])
    assert refs == [] and notes == []


def test_超过上限只收前六张():
    url = image_url()
    refs, notes = uploads.save([url] * 10)
    assert len(refs) == uploads.MAX_COUNT


def test_重新编码会剥掉_EXIF(isolated):
    exif = Image.Exif()
    exif[0x010F] = "TaffyPrivateCam"   # Make
    exif[0x0112] = 6                   # Orientation
    refs, _ = uploads.save([image_url(fmt="JPEG", size=(120, 120), exif=exif)])
    assert refs
    stored = isolated / "uploads" / refs[0]["path"].split("/", 1)[1]
    with Image.open(stored) as img:
        tags = dict(img.getexif())
    assert 0x010F not in tags, "EXIF 没剥干净，设备信息会泄露"


# ---------------- 定时清理：只看文件 mtime + 单个 20 MiB ----------------

def _add_upload(fid, size, *, mtime, ts=None, owner=None):
    """造一条「索引 + 稀疏文件」的附件记录，返回文件路径（truncate，不真占盘）。"""
    udir = uploads.upload_dir(owner)
    os.makedirs(udir, exist_ok=True)
    path = os.path.join(udir, fid + ".bin")
    with open(path, "wb") as fp:
        fp.truncate(size)
    os.utime(path, (mtime, mtime))
    index = _stored_index()
    index[fid] = {"file": fid + ".bin", "ts": time.time() if ts is None else ts,
                  "owner": owner, "kind": "file", "name": fid + ".bin",
                  "size": size, "ext": ".bin"}
    _write_index(index)
    return path


def _stored_index():
    path = Path(uploads.INDEX_PATH)
    return json.loads(path.read_text(encoding="utf-8")) if path.exists() else {}


def _write_index(index):
    Path(uploads.INDEX_PATH).write_text(json.dumps(index, ensure_ascii=False), encoding="utf-8")


def test_过期的超大附件才清掉(isolated):
    old = time.time() - uploads.TTL_SECONDS - 60
    big = _add_upload("bigfile", 21 * MB, mtime=old)
    small = _add_upload("smallfile", 1 * MB, mtime=old)

    assert uploads.sweep() == 1
    assert not os.path.exists(big)                 # 过期 + 够大 → 删
    assert os.path.exists(small)                   # 过期但小 → 留着
    assert set(_stored_index()) == {"smallfile"}   # 小附件的索引也留着
    assert uploads.data_url("smallfile")           # 还读得回来
    assert uploads.data_url("bigfile") == ""


def test_只看文件mtime不看上传时间(isolated):
    now = time.time()
    old = now - uploads.TTL_SECONDS - 60
    _add_upload("ts_new", 21 * MB, mtime=old, ts=now)        # 上传时间新、文件旧 → 删
    _add_upload("ts_old", 21 * MB, mtime=now - 60, ts=old)   # 上传时间旧、文件新 → 留

    assert uploads.sweep() == 1
    assert set(_stored_index()) == {"ts_old"}
    assert os.path.exists(os.path.join(uploads.upload_dir(), "ts_old.bin"))


def test_正好72小时算到期(isolated):
    now = time.time()
    _add_upload("exact", 21 * MB, mtime=now - uploads.TTL_SECONDS)
    _add_upload("fresh", 21 * MB, mtime=now - uploads.TTL_SECONDS + 3600)

    assert uploads.sweep() == 1
    assert set(_stored_index()) == {"fresh"}


def test_文件没了就清掉孤儿索引(isolated):
    now = time.time()
    _add_upload("gone", 21 * MB, mtime=now)
    os.remove(os.path.join(uploads.upload_dir(), "gone.bin"))

    assert uploads.sweep() == 1
    assert _stored_index() == {}


def test_符号链接不碰也不跟进去删(isolated):
    old = time.time() - uploads.TTL_SECONDS - 60
    udir = uploads.upload_dir()
    os.makedirs(udir, exist_ok=True)
    target = isolated / "outside.bin"
    with open(target, "wb") as fp:
        fp.truncate(21 * MB)
    os.utime(target, (old, old))
    os.symlink(str(target), os.path.join(udir, "link.bin"))
    _write_index({"link": {"file": "link.bin", "ts": old, "owner": None,
                           "kind": "file", "size": 21 * MB}})

    assert uploads.sweep() == 0
    assert target.exists()                         # 链接指的文件没被顺藤摸瓜删掉
    assert os.path.islink(os.path.join(udir, "link.bin"))
    assert "link" in _stored_index()


def test_上传目录是链接就跳过(isolated, monkeypatch):
    old = time.time() - uploads.TTL_SECONDS - 60
    real = isolated / "real_uploads"
    real.mkdir()
    stored = real / "big.bin"
    with open(stored, "wb") as fp:
        fp.truncate(21 * MB)
    os.utime(stored, (old, old))
    link = isolated / "linked_uploads"
    os.symlink(str(real), str(link))
    monkeypatch.setattr(uploads, "upload_dir", lambda owner=None, **kw: str(link))
    _write_index({"big": {"file": "big.bin", "ts": old, "owner": None, "kind": "file"}})

    assert uploads.sweep() == 0
    assert stored.exists()
    assert "big" in _stored_index()


def test_带路径的文件名不认(isolated):
    old = time.time() - uploads.TTL_SECONDS - 60
    victim = isolated / "victim.bin"
    with open(victim, "wb") as fp:
        fp.truncate(21 * MB)
    os.utime(victim, (old, old))
    _write_index({"escape": {"file": "../victim.bin", "ts": old, "owner": None,
                             "kind": "file"}})

    assert uploads.sweep() == 0
    assert victim.exists()
    assert "escape" in _stored_index()


def test_读不动时保留索引(isolated, monkeypatch):
    old = time.time() - uploads.TTL_SECONDS - 60
    path = _add_upload("locked", 21 * MB, mtime=old)
    real_lstat = os.lstat

    def fake_lstat(target, *args, **kwargs):
        if str(target) == path:
            raise PermissionError(13, "denied")
        return real_lstat(target, *args, **kwargs)

    monkeypatch.setattr(os, "lstat", fake_lstat)

    assert uploads.sweep() == 0
    assert os.path.exists(path)
    assert "locked" in _stored_index()


def test_重复运行不再删且计数准确(isolated):
    old = time.time() - uploads.TTL_SECONDS - 60
    _add_upload("a", 20 * MB, mtime=old)
    _add_upload("b", 30 * MB, mtime=old)

    assert uploads.sweep() == 2
    assert uploads.sweep() == 0


def test_标记文本带路径和摘要():
    refs = [{"id": "abc123def456", "path": "uploads/abc123def456.jpg", "mime": "image/jpeg"}]
    text = uploads.marker_text(refs, {"abc123def456": "一张红色方块"})
    assert "abc123def456" in text
    assert "uploads/abc123def456.jpg" in text
    assert "一张红色方块" in text
