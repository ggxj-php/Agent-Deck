"""服务端私有 Git 元数据仓库：可信 .git 副本 + 项目登记索引。

Git 工具在隔离的临时目录里操作，任务结束前把**已停止进程**留下的 .git 交回这里
托管；下次任务只从这份私有副本恢复，绝不读取用户项目里的 .git。本模块不执行任何
命令，只做文件校验、复制和登记。

几条硬边界：

* 存储根由 ``TAFFY_GIT_STORE`` 指定（默认 ``PROJECT_ROOT/.cache/git-store``），
  必须是私有的 0700 目录，且不能和 workspace 互相包含；按正整数 owner 分目录。
* 只收白名单内容：HEAD / index / packed-refs / 逐行完整 OID 的 shallow /
  objects 里的对象与 pack / refs。config 丢弃后写固定最小 core；hooks、
  objects/info（含 alternates）、外部 include 都不复制。软链接、硬链接、特殊文件、
  越界或歧义路径一律拒绝保存。
* 新版本先完整写进临时目录，再原子改名并用一次原子 index 替换发布；已跟踪列表和
  版本号同属这条记录，失败或超配额时旧版本保持原样，发布后才回收旧版本目录。
* 配额：每用户 256 MiB、单仓 96 MiB、每用户仓库数有上限；不允许重叠项目
  （``a`` 与 ``a/b`` 只能登记一个）。
* ``is_tracked`` 只用于清理候选判断：只保护
  ``workspace/users/<uid>/<已登记项目>/<已跟踪文件>``；用户自己造的 .git 不算数。
  索引读坏时对该 owner 已存在的托管记录保守保护；本函数只读，不创建存储目录。
* ``repo_exists`` 供 init/clone 拒绝覆盖已登记仓库；索引不可读或非法时抛
  ``ValueError``，而不是当成“不存在”。
"""
import hashlib
import json
import os
import posixpath
import re
import shutil
import stat
import time
import uuid

from . import sandbox
from .config import PROJECT_ROOT

# 恢复时写回的固定最小 core；不保存用户 config（尤其 remote url / include）。
FIXED_CONFIG = (
    "[core]\n"
    "\trepositoryformatversion = 0\n"
    "\tfilemode = true\n"
    "\tbare = false\n"
    "\tlogallrefupdates = true\n"
)

PER_USER_BYTES = 256 * 1024 * 1024
PER_REPO_BYTES = 96 * 1024 * 1024
MAX_REPOS = 8
MAX_TRACKED = 50000
MAX_TREE_ENTRIES = 200000
MAX_HEAD_BYTES = 4 * 1024
MAX_REF_BYTES = 64 * 1024
MAX_SHALLOW_BYTES = 4 * 1024 * 1024
MAX_SHALLOW_LINES = 200000
MAX_PATH_LEN = 1024
MAX_INDEX_BYTES = 8 * 1024 * 1024

_HEX2 = re.compile(r"[0-9a-f]{2}")
_HEX38 = re.compile(r"[0-9a-f]{38}")
_HEX40 = re.compile(r"[0-9a-f]{40}")
_HEX64 = re.compile(r"[0-9a-f]{64}")
_VERSION_DIR = re.compile(r"v\d{8}-[0-9a-f]{8}")


def _under(path, root):
    """path 是否等于 root 或在 root 里面（按真实路径比较）。"""
    target = os.path.normcase(os.path.realpath(path))
    base = os.path.normcase(os.path.realpath(root))
    return target == base or target.startswith(base.rstrip(os.sep) + os.sep)


def _workspace_root():
    return os.path.realpath(os.path.join(PROJECT_ROOT, "workspace"))


def store_root():
    """存储根的真实路径；配置不合法或与 workspace 重叠时返回空串。不创建目录。"""
    raw = os.environ.get("TAFFY_GIT_STORE", "").strip()
    if not raw:
        raw = os.path.join(PROJECT_ROOT, ".cache", "git-store")
    if not os.path.isabs(raw):
        return ""
    root = os.path.realpath(raw)
    workspace = _workspace_root()
    if _under(root, workspace) or _under(workspace, root):
        return ""
    if os.path.lexists(raw) and os.path.islink(raw):
        return ""
    return root


def _prepare_store():
    root = store_root()
    if not root:
        raise ValueError("Git 存储目录配置不合法")
    if os.path.lexists(root) and os.path.islink(root):
        raise ValueError("Git 存储目录是链接")
    os.makedirs(root, mode=0o700, exist_ok=True)
    if not os.path.isdir(root) or os.path.islink(root):
        raise ValueError("Git 存储目录不合法")
    os.chmod(root, 0o700)
    return root


def _owner_segment(owner):
    if isinstance(owner, bool) or not isinstance(owner, int) or owner <= 0:
        raise ValueError("owner 必须是正整数")
    return str(owner)


def _session_key(path, sid):
    # 仅用于索引和哈希，不是磁盘路径。NUL 不能出现在历史项目名中。
    return f"\0{sid}\0/{path}" if sid else path


def _project_path(path):
    """登记用的项目相对路径：posix 风格、无歧义、不能越界。"""
    if not isinstance(path, str) or not path or len(path) > 512:
        raise ValueError("项目路径不合法")
    if "\x00" in path or "\\" in path or path.startswith("/"):
        raise ValueError("项目路径不合法")
    if path != posixpath.normpath(path):
        raise ValueError("项目路径有歧义")
    parts = path.split("/")
    if any(part in ("", ".", "..") or len(part) > 255 for part in parts):
        raise ValueError("项目路径不合法")
    if any(ord(ch) < 0x20 for ch in path):
        raise ValueError("项目路径不合法")
    return _session_key(path, sandbox.current_session())


def _tracked_path(rel):
    if not isinstance(rel, str) or not rel or len(rel) > MAX_PATH_LEN:
        raise ValueError("已跟踪路径不合法")
    if "\x00" in rel or "\\" in rel or rel.startswith("/"):
        raise ValueError("已跟踪路径不合法")
    parts = rel.split("/")
    if any(part in ("", ".", "..") or len(part) > 255 for part in parts):
        raise ValueError("已跟踪路径不合法")
    if any(ord(ch) < 0x20 for ch in rel):
        raise ValueError("已跟踪路径不合法")
    if parts[0].lower() == ".git":
        raise ValueError("已跟踪路径不合法")
    return "/".join(parts)


def _tracked_list(tracked):
    if isinstance(tracked, (str, bytes)) or not isinstance(tracked, (list, tuple)):
        raise ValueError("tracked 必须是路径列表")
    out = []
    seen = set()
    for item in tracked:
        rel = _tracked_path(item)
        if rel not in seen:
            seen.add(rel)
            out.append(rel)
        if len(out) > MAX_TRACKED:
            raise ValueError("已跟踪文件过多")
    return out


def _overlaps(one, two):
    left, right = one.split("/"), two.split("/")
    shorter = min(len(left), len(right))
    return left[:shorter] == right[:shorter]


def _repo_id(project):
    return hashlib.sha256(("repo:" + project).encode("utf-8")).hexdigest()[:16]


def _valid_entry(project, entry):
    if not isinstance(entry, dict):
        return False
    if entry.get("id") != _repo_id(project):
        return False
    if not isinstance(entry.get("dir"), str) or not _VERSION_DIR.fullmatch(entry["dir"]):
        return False
    if isinstance(entry.get("version"), bool) or not isinstance(entry.get("version"), int):
        return False
    if entry["version"] < 1:
        return False
    if isinstance(entry.get("bytes"), bool) or not isinstance(entry.get("bytes"), int):
        return False
    if entry["bytes"] < 0:
        return False
    return isinstance(entry.get("tracked"), list)


def _read_owner_index(root, owner_seg):
    """读 owner 的索引：("missing", None) / ("ok", dict) / ("error", None)，只读。"""
    owner_dir = os.path.join(root, owner_seg)
    if not os.path.isdir(owner_dir) or os.path.islink(owner_dir):
        return "missing", None
    path = os.path.join(owner_dir, "index.json")
    try:
        with open(path, "rb") as fh:
            raw = fh.read(MAX_INDEX_BYTES + 1)
    except FileNotFoundError:
        return "missing", None
    except OSError:
        return "error", None
    if len(raw) > MAX_INDEX_BYTES:
        return "error", None
    try:
        data = json.loads(raw.decode("utf-8"))
    except (ValueError, UnicodeDecodeError):
        return "error", None
    if not isinstance(data, dict) or not isinstance(data.get("repos"), dict):
        return "error", None
    return "ok", data


def _save_index(owner_dir, index):
    data = json.dumps(index, ensure_ascii=False, sort_keys=True).encode("utf-8")
    path = os.path.join(owner_dir, "index.json")
    tmp = os.path.join(owner_dir, ".index-%s.tmp" % uuid.uuid4().hex)
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        _write_all(fd, data)
        os.fsync(fd)
    finally:
        os.close(fd)
    try:
        os.replace(tmp, path)
    except OSError:
        _rmtree(tmp)
        raise


def _write_all(fd, data):
    view = memoryview(data)
    while view:
        written = os.write(fd, view)
        view = view[written:]


def _rmtree(path):
    try:
        shutil.rmtree(path)
    except OSError:
        pass


def _write_private(path, data):
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        _write_all(fd, data)
        os.fsync(fd)
    finally:
        os.close(fd)


def _source_git(git_dir):
    """校验交回的源 .git：必须是隔离临时目录里的真实目录，不能在用户工作区。"""
    if not isinstance(git_dir, str) or not git_dir or not os.path.isabs(git_dir):
        raise ValueError("git_dir 必须是绝对路径")
    if os.path.islink(git_dir):
        raise ValueError("git_dir 是链接")
    src = os.path.realpath(git_dir)
    if not os.path.isdir(src):
        raise ValueError("git_dir 不是目录")
    if _under(src, _workspace_root()):
        raise ValueError("拒绝从用户工作区读取 .git")
    return src


def _check_shallow(path, st):
    """浅克隆标记必须是逐行完整 OID；缩写或非法行直接拒绝保存。"""
    if not stat.S_ISREG(st.st_mode) or st.st_nlink != 1:
        raise ValueError("shallow 不是普通文件")
    if st.st_size > MAX_SHALLOW_BYTES:
        raise ValueError("shallow 过大")
    fd = os.open(path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
    try:
        chunks = []
        total = 0
        while True:
            chunk = os.read(fd, 1024 * 1024)
            if not chunk:
                break
            total += len(chunk)
            if total > MAX_SHALLOW_BYTES:
                raise ValueError("shallow 过大")
            chunks.append(chunk)
    finally:
        os.close(fd)
    raw = b"".join(chunks)
    if not raw or not raw.endswith(b"\n"):
        raise ValueError("shallow 内容不合法")
    try:
        lines = raw.decode("ascii").splitlines()
    except UnicodeDecodeError as exc:
        raise ValueError("shallow 内容不合法") from exc
    if not lines or len(lines) > MAX_SHALLOW_LINES:
        raise ValueError("shallow 内容不合法")
    width = 64 if _HEX64.fullmatch(lines[0]) else 40
    pattern = _HEX64 if width == 64 else _HEX40
    if not all(pattern.fullmatch(line) for line in lines):
        raise ValueError("shallow 含缩写或非法 OID")


def _scan_git(src):
    """按白名单扫描源 .git，返回 (files, 总字节)。不读 objects/info、hooks、config。"""
    found = []
    total = 0
    entries = 0

    def take(rel, st):
        nonlocal total, entries
        if not stat.S_ISREG(st.st_mode):
            raise ValueError("Git 副本含链接或特殊文件")
        if st.st_nlink != 1:
            raise ValueError("Git 副本含硬链接")
        total += st.st_size
        entries += 1
        if total > PER_REPO_BYTES:
            raise ValueError("单个仓库超过存储配额")
        if entries > MAX_TREE_ENTRIES:
            raise ValueError("Git 副本条目过多")
        found.append((rel, st.st_size))

    def scan_files(root, prefix, only=None):
        with os.scandir(root) as it:
            for entry in it:
                st = entry.stat(follow_symlinks=False)
                if not stat.S_ISREG(st.st_mode) or st.st_nlink != 1:
                    raise ValueError("Git 副本含链接或特殊文件")
                if only is None or only.fullmatch(entry.name):
                    take(prefix + entry.name, st)

    def scan_refs(root, prefix):
        with os.scandir(root) as it:
            for entry in it:
                if entry.name in ("", ".", "..") or len(entry.name) > 255:
                    raise ValueError("ref 名称不合法")
                st = entry.stat(follow_symlinks=False)
                rel = prefix + entry.name
                if stat.S_ISDIR(st.st_mode):
                    scan_refs(entry.path, rel + "/")
                elif stat.S_ISREG(st.st_mode):
                    if st.st_size > MAX_REF_BYTES or st.st_nlink != 1:
                        raise ValueError("ref 不合法")
                    take(rel, st)
                else:
                    raise ValueError("Git 副本含链接或特殊文件")

    with os.scandir(src) as it:
        top = {entry.name: entry for entry in it}
    if "HEAD" not in top:
        raise ValueError("Git 副本缺少 HEAD")
    for name in ("HEAD", "index", "packed-refs"):
        entry = top.get(name)
        if entry is None:
            continue
        st = entry.stat(follow_symlinks=False)
        if name == "HEAD" and st.st_size > MAX_HEAD_BYTES:
            raise ValueError("Git 元数据过大")
        take(name, st)
    shallow = top.get("shallow")
    if shallow is not None:
        st = shallow.stat(follow_symlinks=False)
        _check_shallow(shallow.path, st)
        take("shallow", st)

    objects = top.get("objects")
    if objects is not None:
        if not stat.S_ISDIR(objects.stat(follow_symlinks=False).st_mode):
            raise ValueError("objects 不是目录")
        with os.scandir(objects.path) as it:
            for entry in it:
                st = entry.stat(follow_symlinks=False)
                if entry.name == "pack":
                    if not stat.S_ISDIR(st.st_mode):
                        raise ValueError("objects/pack 不是目录")
                    scan_files(entry.path, "objects/pack/")
                elif _HEX2.fullmatch(entry.name):
                    if not stat.S_ISDIR(st.st_mode):
                        raise ValueError("对象目录不合法")
                    scan_files(entry.path, "objects/%s/" % entry.name, _HEX38)

    refs = top.get("refs")
    if refs is not None:
        if not stat.S_ISDIR(refs.stat(follow_symlinks=False).st_mode):
            raise ValueError("refs 不是目录")
        scan_refs(refs.path, "refs/")
    return found, total


def _copy_git(src, files, dst, budget):
    copied = 0
    for rel, expected in files:
        source = os.path.join(src, rel.replace("/", os.sep))
        target = os.path.join(dst, rel.replace("/", os.sep))
        parent = os.path.dirname(target)
        if parent:
            os.makedirs(parent, mode=0o700, exist_ok=True)
        in_fd = os.open(source, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
        try:
            st = os.fstat(in_fd)
            if not stat.S_ISREG(st.st_mode) or st.st_nlink != 1 or st.st_size != expected:
                raise ValueError("Git 副本在复制时发生变化")
            out_fd = os.open(target, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            try:
                while True:
                    chunk = os.read(in_fd, 1024 * 1024)
                    if not chunk:
                        break
                    copied += len(chunk)
                    if copied > budget:
                        raise ValueError("Git 副本超过存储配额")
                    _write_all(out_fd, chunk)
                os.fsync(out_fd)
            finally:
                os.close(out_fd)
        finally:
            os.close(in_fd)
    return copied


def save_repo(owner, path, git_dir, tracked):
    """保存一个已停止进程留下的 .git 新版本并登记 tracked。成功返回 True。

    任何校验、越界、链接/特殊文件、配额或 IO 失败都返回 False，旧版本保持原样。
    """
    try:
        owner_seg = _owner_segment(owner)
        project = _project_path(path)
        tracked_list = _tracked_list(tracked)
        src = _source_git(git_dir)
        files, size = _scan_git(src)
        total = size + len(FIXED_CONFIG.encode("utf-8"))
    except (TypeError, ValueError, OSError):
        return False

    try:
        if total > PER_REPO_BYTES:
            return False
        root = _prepare_store()
        owner_dir = os.path.join(root, owner_seg)
        if os.path.lexists(owner_dir) and (
                os.path.islink(owner_dir) or not os.path.isdir(owner_dir)):
            return False
        status, index = _read_owner_index(root, owner_seg)
        if status == "error":
            return False
        if status == "missing":
            index = {"version": 1, "repos": {}}
        repos = index["repos"]

        old = repos.get(project)
        old_bytes, old_dir, old_version = 0, "", 0
        used = 0
        for other, entry in repos.items():
            if not isinstance(other, str) or not _valid_entry(other, entry):
                return False
            if other != project and _overlaps(other, project):
                return False
            used += entry["bytes"]
        if old is not None:
            old_bytes = old["bytes"]
            old_dir = old["dir"]
            old_version = old["version"]
        elif len(repos) >= MAX_REPOS:
            return False
        if used - old_bytes + total > PER_USER_BYTES:
            return False

        if not os.path.lexists(owner_dir):
            os.makedirs(owner_dir, mode=0o700)
        os.chmod(owner_dir, 0o700)
        version = old_version + 1
        dirname = "v%08d-%s" % (version, uuid.uuid4().hex[:8])
        repo_dir = os.path.join(owner_dir, _repo_id(project))
        tmp = os.path.join(root, ".tmp-%s" % uuid.uuid4().hex)
        try:
            os.makedirs(tmp, mode=0o700)
            _copy_git(src, files, tmp, PER_REPO_BYTES)
            _write_private(os.path.join(tmp, "config"), FIXED_CONFIG.encode("utf-8"))
            os.makedirs(repo_dir, mode=0o700, exist_ok=True)
            os.rename(tmp, os.path.join(repo_dir, dirname))
        except (OSError, ValueError):
            _rmtree(tmp)
            return False

        repos[project] = {
            "id": _repo_id(project),
            "version": version,
            "dir": dirname,
            "bytes": total,
            "tracked": tracked_list,
            "updated": int(time.time()),
        }
        try:
            _save_index(owner_dir, index)
        except OSError:
            _rmtree(os.path.join(repo_dir, dirname))
            return False
        if old_dir and old_dir != dirname:
            _rmtree(os.path.join(owner_dir, _repo_id(project), old_dir))
        return True
    except (OSError, ValueError, TypeError):
        return False


def _copy_trusted(src, dst):
    """从私有版本目录复制到任务临时目录；只接受普通目录和普通文件。"""
    stack = [(src, dst)]
    while stack:
        source, target = stack.pop()
        os.makedirs(target, mode=0o700, exist_ok=True)
        with os.scandir(source) as it:
            for entry in it:
                st = entry.stat(follow_symlinks=False)
                dest = os.path.join(target, entry.name)
                if stat.S_ISDIR(st.st_mode):
                    stack.append((entry.path, dest))
                elif stat.S_ISREG(st.st_mode) and st.st_nlink == 1:
                    _copy_private(entry.path, dest)
                else:
                    raise ValueError("托管副本含链接或特殊文件")


def _copy_private(source, target):
    in_fd = os.open(source, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
    try:
        st = os.fstat(in_fd)
        if not stat.S_ISREG(st.st_mode) or st.st_nlink != 1:
            raise ValueError("托管副本含链接或特殊文件")
        out_fd = os.open(target, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        try:
            while True:
                chunk = os.read(in_fd, 1024 * 1024)
                if not chunk:
                    break
                _write_all(out_fd, chunk)
            os.fsync(out_fd)
        finally:
            os.close(out_fd)
    finally:
        os.close(in_fd)


def _chown_tree(path, uid):
    for dirpath, _dirnames, filenames in os.walk(path):
        os.chown(dirpath, uid, uid)
        for name in filenames:
            os.chown(os.path.join(dirpath, name), uid, uid)


def load_repo(owner, path, git_dir, uid):
    """把已托管的 .git 副本恢复到任务临时目录并赋任务 uid。失败返回 False。

    不读用户项目里的 .git；只从私有版本目录复制，且不覆盖已有目录。
    """
    try:
        owner_seg = _owner_segment(owner)
        project = _project_path(path)
        if isinstance(uid, bool) or not isinstance(uid, int) or uid <= 0:
            return False
        if not isinstance(git_dir, str) or not git_dir or not os.path.isabs(git_dir):
            return False
        if os.path.islink(git_dir):
            return False
        target = os.path.realpath(git_dir)
        root = store_root()
        if not root or not os.path.isdir(root) or os.path.islink(root):
            return False
        if _under(target, root):
            return False
        status, index = _read_owner_index(root, owner_seg)
        if status != "ok":
            return False
        entry = index["repos"].get(project)
        if not _valid_entry(project, entry):
            return False
        version_dir = os.path.join(root, owner_seg, entry["id"], entry["dir"])
        if not os.path.isdir(version_dir) or os.path.islink(version_dir):
            return False
        parent = os.path.dirname(target)
        if not parent or not os.path.isdir(parent) or os.path.islink(parent):
            return False
        if os.path.lexists(target):
            return False
        if os.geteuid() != 0 and uid != os.geteuid():
            return False
        os.mkdir(target, 0o700)
        try:
            _copy_trusted(version_dir, target)
            # 空仓库 init 后 objects/refs 可能没有任何文件；不补目录就重开不了。
            for rel in ("objects", "objects/info", "objects/pack",
                        "refs", "refs/heads", "refs/tags"):
                path = os.path.join(target, *rel.split("/"))
                if os.path.lexists(path):
                    if os.path.islink(path) or not os.path.isdir(path):
                        raise ValueError("托管副本目录不合法")
                else:
                    os.makedirs(path, mode=0o700)
            config = os.path.join(target, "config")
            if os.path.lexists(config):
                os.remove(config)
            _write_private(config, FIXED_CONFIG.encode("utf-8"))
            if os.geteuid() == 0 and uid != os.geteuid():
                _chown_tree(target, uid)
        except (OSError, ValueError):
            _rmtree(target)
            return False
        return True
    except (TypeError, ValueError, OSError):
        return False


def repo_exists(owner, path):
    """该 owner 是否已登记仓库；索引不可读、非法或版本缺失时抛 ValueError。"""
    owner_seg = _owner_segment(owner)
    project = _project_path(path)
    root = store_root()
    if not root:
        raise ValueError("Git 存储目录配置不合法")
    if not os.path.isdir(root) or os.path.islink(root):
        return False
    owner_dir = os.path.join(root, owner_seg)
    if os.path.lexists(owner_dir) and os.path.islink(owner_dir):
        raise ValueError("Git 登记索引不合法")
    status, index = _read_owner_index(root, owner_seg)
    if status == "missing":
        return False
    if status == "error":
        raise ValueError("Git 登记索引不可读")
    repos = index["repos"]
    for other, entry in repos.items():
        if not isinstance(other, str) or not _valid_entry(other, entry):
            raise ValueError("Git 登记索引不合法")
    entry = repos.get(project)
    if entry is None:
        return False
    version_dir = os.path.join(root, owner_seg, entry["id"], entry["dir"])
    if not os.path.isdir(version_dir) or os.path.islink(version_dir):
        raise ValueError("Git 托管版本缺失")
    return True


def is_tracked(workspace, full):
    """清理候选是否属于「workspace/users/<uid>/<已登记项目>/<已跟踪文件>」。只读。"""
    try:
        ws = os.path.realpath(str(workspace))
        target = os.path.realpath(str(full))
    except (TypeError, ValueError, OSError):
        return False
    if target == ws or not _under(target, ws):
        return False
    rel = os.path.relpath(target, ws).replace(os.sep, "/")
    parts = rel.split("/")
    if len(parts) < 3 or parts[0] != "users":
        return False
    owner_seg = parts[1]
    if not owner_seg.isdigit() or owner_seg.startswith("0"):
        return False
    root = store_root()
    if not root or not os.path.isdir(root) or os.path.islink(root):
        return False
    status, index = _read_owner_index(root, owner_seg)
    if status == "missing":
        return False
    owner_dir = os.path.join(root, owner_seg)
    if status == "error":
        return os.path.isdir(owner_dir) and not os.path.islink(owner_dir)
    if len(parts) >= 5 and parts[2] == 'sessions':
        rest = _session_key('/'.join(parts[4:]), parts[3])
    elif parts[2] == 'standalone':
        rest = '/'.join(parts[3:])
    else:
        rest = '/'.join(parts[2:])
    corrupt = False
    for project, entry in index["repos"].items():
        if not isinstance(project, str) or not _valid_entry(project, entry):
            corrupt = True
            continue
        prefix = project + "/"
        if rest.startswith(prefix) and rest[len(prefix):] in entry["tracked"]:
            return True
    if corrupt:
        return os.path.isdir(owner_dir) and not os.path.islink(owner_dir)
    return False
