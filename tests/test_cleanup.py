"""生成物 TTL 清理：只删「过期 + 单个满 20 MiB」的文件，目录一律不动。

老行为是「超过 TTL 就删」，项目目录和浏览器目录干脆整个 rmtree；现在只清单个大文件：
小文件留着，目录（包括被清空后的空目录）一律保留。
"""
import os
import time

from deck import cleanup

MB = 1024 * 1024
BIG = 20 * MB


def _sparse(path, size, mtime):
    """造一个指定大小的稀疏文件（truncate，不真占盘），mtime 固定成给定值。"""
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "wb") as fp:
        fp.truncate(size)
    os.utime(path, (mtime, mtime))


def _ws(tmp_path, monkeypatch):
    ws = tmp_path / "workspace"
    ws.mkdir()
    monkeypatch.setattr(cleanup, "WORKSPACE", str(ws))
    monkeypatch.setattr(cleanup, "PROJECTS_DIR", str(ws / "projects"))
    return ws


def test_只删过期的大文件(tmp_path, monkeypatch):
    ws = _ws(tmp_path, monkeypatch)
    now = time.time()
    old_ts = now - 13 * 3600
    new_ts = now - 1 * 3600

    _sparse(str(ws / "big_old.pptx"), 21 * MB, old_ts)   # 过期 + 够大 → 删
    _sparse(str(ws / "big_new.pptx"), 21 * MB, new_ts)   # 够大但没过期 → 留
    _sparse(str(ws / "small_old.pptx"), 1 * MB, old_ts)  # 过期但不够大 → 留
    _sparse(str(ws / "big_old.py"), 21 * MB, old_ts)     # 够大但不是生成物 → 留

    assert cleanup.sweep(hours=12, now=now) == (1, 0, 21 * MB)
    assert not (ws / "big_old.pptx").exists()
    assert (ws / "big_new.pptx").exists()
    assert (ws / "small_old.pptx").exists()
    assert (ws / "big_old.py").exists()


def test_刚好20MiB才算(tmp_path, monkeypatch):
    ws = _ws(tmp_path, monkeypatch)
    now = time.time()
    old_ts = now - 13 * 3600
    _sparse(str(ws / "exact.pptx"), BIG, old_ts)              # 正好 20 MiB → 删
    _sparse(str(ws / "just_under.pptx"), BIG - 1, old_ts)     # 差 1 字节 → 留

    files, dirs, freed = cleanup.sweep(hours=12, now=now)
    assert (files, dirs, freed) == (1, 0, BIG)
    assert not (ws / "exact.pptx").exists()
    assert (ws / "just_under.pptx").exists()


def test_项目目录按单文件判断不整目录删(tmp_path, monkeypatch):
    ws = _ws(tmp_path, monkeypatch)
    now = time.time()
    old_ts = now - 13 * 3600
    proj = ws / "projects" / "old_proj"
    # 3 × 12 MiB = 36 MiB，总和早就超了 TTL 该清的量，但每个都不到 20 MiB
    for i in range(3):
        _sparse(str(proj / "svg" / f"part{i}.svg"), 12 * MB, old_ts)
    _sparse(str(proj / "fresh.bin"), 25 * MB, now - 3600)   # 大但按它自己的 mtime 没过期
    _sparse(str(proj / "big.bin"), 25 * MB, old_ts)         # 单个够大又过期 → 只删它
    os.utime(str(proj), (old_ts, old_ts))                   # 目录 mtime 再旧也不看

    files, dirs, freed = cleanup.sweep(hours=12, now=now)
    assert (files, dirs, freed) == (1, 0, 25 * MB)
    assert proj.is_dir() and (proj / "svg").is_dir()
    assert (proj / "svg" / "part0.svg").exists()
    assert (proj / "fresh.bin").exists()
    assert not (proj / "big.bin").exists()


def test_浏览器目录按单文件判断且不移空目录(tmp_path, monkeypatch):
    ws = _ws(tmp_path, monkeypatch)
    now = time.time()
    old_ts = now - 13 * 3600
    dl = ws / "browser" / "dl"
    _sparse(str(dl / "video.mp4"), 21 * MB, old_ts)
    _sparse(str(dl / "blob.unknown"), 21 * MB, old_ts)   # 浏览器目录里不限后缀
    _sparse(str(dl / "shot.png"), 1 * MB, old_ts)        # 小图留着

    files, dirs, freed = cleanup.sweep(hours=12, now=now)
    assert (files, dirs, freed) == (2, 0, 42 * MB)
    assert dl.is_dir()                                   # 没删空目录
    assert (dl / "shot.png").exists()


def test_普通子目录仍限生成物后缀(tmp_path, monkeypatch):
    ws = _ws(tmp_path, monkeypatch)
    now = time.time()
    old_ts = now - 13 * 3600
    _sparse(str(ws / "out" / "deck.pdf"), 21 * MB, old_ts)   # 原清理范围 → 删
    _sparse(str(ws / "out" / "data.bin"), 21 * MB, old_ts)   # 不在原范围 → 不扩大

    assert cleanup.sweep(hours=12, now=now) == (1, 0, 21 * MB)
    assert not (ws / "out" / "deck.pdf").exists()
    assert (ws / "out" / "data.bin").exists()


def test_排除目录和符号链接都不碰(tmp_path, monkeypatch):
    ws = _ws(tmp_path, monkeypatch)
    now = time.time()
    old_ts = now - 13 * 3600
    for name in ("uploads", "skills", ".git"):
        _sparse(str(ws / name / "big.pptx"), 25 * MB, old_ts)

    outside = tmp_path / "outside.pptx"
    _sparse(str(outside), 25 * MB, old_ts)
    os.symlink(str(outside), str(ws / "link.pptx"))      # 链接指着一个过期大文件

    assert cleanup.sweep(hours=12, now=now) == (0, 0, 0)
    for name in ("uploads", "skills", ".git"):
        assert (ws / name / "big.pptx").exists()
    assert outside.exists()
    assert (ws / "link.pptx").is_symlink()


def test_计数准且重复运行不再删(tmp_path, monkeypatch):
    ws = _ws(tmp_path, monkeypatch)
    now = time.time()
    old_ts = now - 13 * 3600
    _sparse(str(ws / "a.pptx"), 20 * MB, old_ts)
    _sparse(str(ws / "projects" / "p" / "c.mov"), 30 * MB, old_ts)

    first = cleanup.sweep(hours=12, now=now)
    assert first == (2, 0, 50 * MB)
    assert len(first) == 3                               # 返回值还是三元组
    assert cleanup.sweep(hours=12, now=now) == (0, 0, 0)


def test_没到时间什么都不删(tmp_path, monkeypatch):
    ws = _ws(tmp_path, monkeypatch)
    now = time.time()
    _sparse(str(ws / "a.pptx"), 30 * MB, now - 3600)
    _sparse(str(ws / "projects" / "p" / "b.pptx"), 30 * MB, now - 3600)
    _sparse(str(ws / "browser" / "v.mp4"), 30 * MB, now - 3600)

    assert cleanup.sweep(hours=12, now=now) == (0, 0, 0)
    assert (ws / "a.pptx").exists()


def test_项目根目录散落的文件仍按后缀(tmp_path, monkeypatch):
    ws = _ws(tmp_path, monkeypatch)
    now = time.time()
    old_ts = now - 13 * 3600
    _sparse(str(ws / "projects" / "loose.bin"), 21 * MB, old_ts)      # 根目录：不扩后缀
    _sparse(str(ws / "projects" / "loose.pdf"), 21 * MB, old_ts)      # 根目录：原范围 → 删
    _sparse(str(ws / "projects" / "p" / "mid.bin"), 21 * MB, old_ts)  # 子项目内：不限后缀

    assert cleanup.sweep(hours=12, now=now) == (2, 0, 42 * MB)
    assert (ws / "projects" / "loose.bin").exists()
    assert not (ws / "projects" / "loose.pdf").exists()
    assert not (ws / "projects" / "p" / "mid.bin").exists()
