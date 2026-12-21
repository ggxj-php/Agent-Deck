"""生成文件自动清理：workspace 里生成的成品，超过 TTL 自动删。

跟上传附件分开：附件（uploads/）是 72 小时 TTL，这里管的是「生成给他下载的成品」，
默认保留 72 小时（可在 config.py 里用 GENERATED_TTL_HOURS 改）。

只清**单个**够大的文件：一个文件自己长到 20 MiB、又过了 TTL 才删。小文件（小图、
小配置、工程里的碎文件）一律留着，目录也一律不删——项目目录里一堆小文件加起来很大
也不动，避免一次扫描把整个工作区扫空。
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


def _in_subproject(full, projects_root):
    """projects/<子项目>/ 里面才算工程中间产物；projects/ 根目录下散落的仍按后缀判断。"""
    if not full.startswith(projects_root):
        return False
    return os.sep in full[len(projects_root):]


def sweep(hours=None, now=None):
    """删掉过期且单个满 20 MiB 的文件，返回 (删了几个文件, 删了几个目录, 释放字节)。

    判断全看文件自己：大小 >= MIN_SWEEP_BYTES、mtime 早于 TTL。目录不整目录删，
    也不移空目录，所以第二个返回值恒为 0，只为兼容旧的三元组返回值。
    """
    ttl = (GENERATED_TTL_HOURS if hours is None else hours) * 3600
    now = time.time() if now is None else now
    files = freed = 0

    projects_root = os.path.join(PROJECTS_DIR, "")
    # browser/ 里什么都可能有（视频、图片包），整个子树按单文件判断；projects/ 只在
    # 子项目里头才不限后缀——projects/ 根目录下散落的东西原本就只清生成物后缀。
    browser_root = os.path.join(WORKSPACE, "browser", "")

    for dirpath, dirnames, filenames in os.walk(WORKSPACE):
        dirnames[:] = [d for d in dirnames if d not in SKIP_DIRS]
        for fname in filenames:
            full = os.path.join(dirpath, fname)
            try:
                st = os.lstat(full)          # 不跟链接：符号链接和特殊文件直接跳过
            except OSError:
                continue
            if not stat.S_ISREG(st.st_mode):
                continue
            if st.st_size < MIN_SWEEP_BYTES or now - st.st_mtime < ttl:
                continue
            free_zone = full.startswith(browser_root) or _in_subproject(full, projects_root)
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

    return files, 0, freed
