"""生成文件自动清理：workspace 里生成的成品，超过 TTL 自动删。

跟上传附件分开：附件（uploads/）是 72 小时 TTL，这里管的是「生成给他下载的成品」，
默认保留 72 小时（可在 config.py 里用 GENERATED_TTL_HOURS 改）。

只清**单个**够大的文件：一个文件自己长到 20 MiB、又过了 TTL 才删。小文件（小图、
小配置、工程里的碎文件）一律留着，目录也一律不删——项目目录里一堆小文件加起来很大
也不动，避免一次扫描把整个工作区扫空。

新布局会按每个用户的每个会话根分别遍历（standalone 也单独处理）；旧 users/<uid>/ 下
直接存放的历史文件不在新会话根里，保持原样，不批量搬动或删除。遍历不跟随目录/文件链接，
每个根的 projects/ 子项目规则独立判断。
"""
import os
import stat
import time

from . import git_store
from .config import GENERATED_TTL_HOURS, PROJECT_ROOT

WORKSPACE = os.path.join(PROJECT_ROOT, "workspace")
PROJECTS_DIR = os.path.join(WORKSPACE, "projects")

# 单个文件到这么大才参与自动清理。上传附件那边（deck/uploads.py）也用这个值。
MIN_SWEEP_BYTES = 20 * 1024 * 1024

# 哪些后缀算「生成物」，要参与 TTL 清理
GENERATED_EXTS = (".pptx", ".ppt", ".pdf", ".docx", ".xlsx",
                  # 浏览器下载的视频/图片/压缩包
                  ".mp4", ".m3u8", ".webm", ".flv", ".mov", ".zip",
                  ".jpg", ".jpeg", ".png", ".webp")

# 这些目录不管里面多大都不碰（附件有自己的清理、技能目录和 .git 是源）
SKIP_DIRS = ("uploads", "skills", ".git")


def _under(path, root):
    target = os.path.normcase(os.path.realpath(path))
    base = os.path.normcase(os.path.realpath(root))
    return target == base or target.startswith(base.rstrip(os.sep) + os.sep)


def _in_subproject(full, projects_root):
    """projects/<子项目>/ 里面才算工程中间产物；projects/ 根目录下散落的仍按后缀判断。"""
    projects = os.path.realpath(projects_root)
    target = os.path.realpath(full)
    if not target.startswith(projects.rstrip(os.sep) + os.sep):
        return False
    return os.sep in os.path.relpath(target, projects)


def _real_dir(path):
    """只认真实目录（lstat），链接和特殊文件都不当遍历根。"""
    try:
        return stat.S_ISDIR(os.lstat(path).st_mode)
    except OSError:
        return False


def _session_roots():
    """发现 users/<uid>/sessions/<sid> 和 users/<uid>/standalone，逐层拒绝链接。

    返回 (根路径, 是否是带会话的根)；会话根内的 browser/ 随会话隔离，按浏览器
    自由区规则处理，standalone 没有这个内部自由区。
    """
    roots = []
    users = os.path.join(WORKSPACE, "users")
    if not _real_dir(users):
        return roots
    try:
        owners = list(os.scandir(users))
    except OSError:
        return roots
    for owner in owners:
        try:
            if not owner.is_dir(follow_symlinks=False):
                continue
        except OSError:
            continue
        standalone = os.path.join(owner.path, "standalone")
        if _real_dir(standalone):
            roots.append((standalone, False))
        sessions = os.path.join(owner.path, "sessions")
        if not _real_dir(sessions):
            continue
        try:
            entries = list(os.scandir(sessions))
        except OSError:
            continue
        for entry in entries:
            try:
                if entry.is_dir(follow_symlinks=False):
                    roots.append((entry.path, True))
            except OSError:
                continue
    return roots


def _sweep_root(root, ttl, now, browser_root, projects_root, *, skip_users=False):
    """在一个独立工作区根内按原规则清理；不跟随任何链接。"""
    files = freed = 0
    root = os.path.realpath(root)
    if not os.path.isdir(root):
        return files, freed
    for dirpath, dirnames, filenames in os.walk(root, followlinks=False):
        prune = set()
        for name in dirnames:
            full_dir = os.path.join(dirpath, name)
            if name in SKIP_DIRS:
                prune.add(name)
            elif dirpath == root and skip_users and name == "users":
                prune.add(name)
            elif os.path.islink(full_dir) or not os.path.isdir(full_dir):
                prune.add(name)
        dirnames[:] = [name for name in dirnames if name not in prune]
        for fname in filenames:
            full = os.path.join(dirpath, fname)
            try:
                st = os.lstat(full)          # 不跟链接：符号链接和特殊文件直接跳过
            except OSError:
                continue
            if not stat.S_ISREG(st.st_mode):
                continue
            if not _under(full, root):
                continue
            if st.st_size < MIN_SWEEP_BYTES or now - st.st_mtime < ttl:
                continue
            free_zone = _in_subproject(full, projects_root)
            if browser_root is not None and _under(full, browser_root):
                free_zone = True
            if not free_zone and not fname.lower().endswith(GENERATED_EXTS):
                continue
            # 已登记仓库里被 Git 跟踪的文件不参与过期清理；只认服务端私有登记，
            # 用户自己造的 .git 不算数。判断失败时保守地当作受保护。
            if git_store.is_tracked(WORKSPACE, full):
                continue
            try:
                os.remove(full)
            except OSError:
                continue
            files += 1
            freed += st.st_size
    return files, freed


def sweep(hours=None, now=None):
    """删掉过期且单个满 20 MiB 的文件，返回 (删了几个文件, 删了几个目录, 释放字节)。

    判断全看文件自己：大小 >= MIN_SWEEP_BYTES、mtime 早于 TTL。目录不整目录删，
    也不移空目录，所以第二个返回值恒为 0，只为兼容旧的三元组返回值。
    """
    ttl = (GENERATED_TTL_HOURS if hours is None else hours) * 3600
    now = time.time() if now is None else now
    files = freed = 0

    # 全局根继续保留旧的维护/CLI 行为，但 users/ 整棵交给会话遍历，避免重复和误删旧数据。
    # browser/ 里什么都可能有（视频、图片包），整个子树按单文件判断；projects/ 只在
    # 子项目里头才不限后缀——projects/ 根目录下散落的东西原本就只清生成物后缀。
    global_root = os.path.realpath(WORKSPACE)
    browser_root = os.path.realpath(os.path.join(WORKSPACE, "browser"))
    projects_root = os.path.realpath(PROJECTS_DIR)
    if os.path.isdir(global_root):
        got, freed = _sweep_root(
            global_root, ttl, now, browser_root, projects_root, skip_users=True)
        files += got

    seen = {global_root}
    for root, is_session in _session_roots():
        real_root = os.path.realpath(root)
        if real_root in seen or real_root == global_root or not _under(real_root, global_root):
            continue
        seen.add(real_root)
        root_browser = os.path.join(real_root, "browser") if is_session else None
        got, freed_here = _sweep_root(
            real_root, ttl, now, root_browser, os.path.join(real_root, "projects"))
        files += got
        freed += freed_here

    return files, 0, freed
