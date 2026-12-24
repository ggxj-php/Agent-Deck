"""工作区沙箱：私有工作区按用户与会话隔离，共享技能目录只读。

路径分三类：

1. **私有工作区** ``workspace/users/<uid>/sessions/<sid>/``：本人可读可写可删；
   别人的、别的会话的一律拒绝。有用户但没有会话时使用同级的独立兼容根
   ``workspace/users/<uid>/standalone/``，它不能成为任何会话目录的祖先。
   旧用户根 ``users/<uid>`` 只通过 ``user_container()`` 给服务内部使用。
2. **共享技能目录** ``workspace/skills``（线上是受管链接，例如指向
   ``/opt/taffy-skills``）：所有用户只读共用，``write=True`` 时一律拒绝。
   这里按**真实路径**做包含检查，目录里的链接不能把访问带出真实共享根。
3. **浏览器目录**：有会话时位于会话私有工作区内的 ``browser/``，由
   ``browser_workspace()`` 给出；无会话的旧调用仍映射到
   ``workspace/browser/<uid>/`` 兼容根。别人的目录拒绝。

``owner=None``（没有登录身份的维护脚本 / 开发 CLI / 已认证的后台管理入口）保持
旧行为：落在全局 ``workspace`` 下，可读写；但共享技能目录仍然只读，不能借“缺
owner”把共享目录退化成可写的全局目录。

读写必须显式区分：读路径用默认 ``write=False``；所有会落盘 / 删除的调用要传
``write=True``，这样共享只读目录和链接逃逸在写路径上一定会被拦住。
"""
import os
import re
import shutil
import stat
import threading

from .config import PROJECT_ROOT

WORKSPACE = os.path.realpath(os.path.join(PROJECT_ROOT, "workspace"))
os.makedirs(WORKSPACE, exist_ok=True)

_OWNER = threading.local()
_SESSION = threading.local()

# 共享技能目录在 workspace 里的名字；解析时始终以它的真实路径为根。
SHARED_SKILLS = "skills"
BROWSER = "browser"
USERS = "users"
SESSIONS = "sessions"
STANDALONE = "standalone"

# owner 必须是安全单一路径段：不能有分隔符 / NUL，也不能是 . / ..（防拼接逃逸）。
_OWNER_BAD = re.compile(r"[\\/\x00]")


def set_owner(owner):
    """当前工具调用属于哪个用户；每个会话线程开始时设置。"""
    _OWNER.value = owner


def current_owner():
    return getattr(_OWNER, "value", None)


def set_session(session_id):
    """当前工具调用属于哪个会话；todo/goal 按会话隔离。"""
    _SESSION.value = session_id


def current_session():
    return getattr(_SESSION, "value", None)


def _owner_segment(owner) -> str:
    """把 owner 转成能安全拼进路径的单一段；不安全的标识直接拒绝。"""
    return _safe_segment(owner, "用户标识")


def _session_segment(session) -> str:
    """把会话 id 转成能安全拼进路径的单一段；不安全的标识直接拒绝。"""
    return _safe_segment(session, "会话标识")


def _safe_segment(value, label) -> str:
    segment = str(value)
    if (not segment or segment in (".", "..") or _OWNER_BAD.search(segment)
            or (os.altsep and os.altsep in segment)):
        raise ValueError(f"{label}不合法，拒绝访问工作区：{value!r}")
    return segment


def _resolve_identity(owner=None, session_id=None):
    """解析出（owner 段，会话段）。显式值优先，缺省取当前线程的真实身份。"""
    uid = current_owner() if owner is None else owner
    if uid is None:
        return None, None
    sid = current_session() if session_id is None else session_id
    if sid is None or sid == "":
        session_segment = None
    else:
        session_segment = _session_segment(sid)
    return _owner_segment(uid), session_segment


def _ensure_dir(path, label):
    """逐段校验并创建可信目录；任何一层是链接都拒绝。"""
    if os.path.islink(path):
        raise ValueError(f"{label}是链接，拒绝访问")
    try:
        os.makedirs(path, exist_ok=True)
    except OSError as exc:
        raise ValueError(f"{label}不合法：{exc}") from exc
    if os.path.islink(path) or not os.path.isdir(path):
        raise ValueError(f"{label}不合法，拒绝访问")
    return path


def _user_container(owner_segment: str) -> str:
    """校验并创建 users/<uid> 旧用户根（不校验会话）。"""
    workspace = os.path.realpath(WORKSPACE)
    container = _ensure_dir(os.path.join(WORKSPACE, USERS), "users 目录")
    container_real = os.path.realpath(container)
    if not _under(container_real, workspace):
        raise ValueError("users 目录不合法，拒绝访问用户工作区")
    user_dir = _ensure_dir(os.path.join(container_real, owner_segment), "用户工作区目录")
    user_real = os.path.realpath(user_dir)
    if (not _under(user_real, container_real)
            or os.path.normcase(user_real) == os.path.normcase(container_real)):
        raise ValueError("用户工作区目录不合法，拒绝访问")
    return user_real


def _user_root(owner_segment: str, session_segment) -> str:
    """按已解析的（用户，可选会话）给出可信私有根。"""
    container = _user_container(owner_segment)
    if session_segment is None:
        standalone = _ensure_dir(os.path.join(container, STANDALONE), "独立兼容工作区目录")
        standalone_real = os.path.realpath(standalone)
        if (not _under(standalone_real, container)
                or os.path.normcase(standalone_real) == os.path.normcase(container)):
            raise ValueError("独立兼容工作区目录不合法，拒绝访问")
        sessions_real = os.path.realpath(os.path.join(container, SESSIONS))
        if _under(sessions_real, standalone_real):
            raise ValueError("独立兼容工作区目录不能包含会话目录")
        return standalone_real
    sessions = _ensure_dir(os.path.join(container, SESSIONS), "会话目录")
    sessions_real = os.path.realpath(sessions)
    if (not _under(sessions_real, container)
            or os.path.normcase(sessions_real) == os.path.normcase(container)):
        raise ValueError("会话目录不合法，拒绝访问")
    root = _ensure_dir(os.path.join(sessions_real, session_segment), "会话工作区目录")
    root_real = os.path.realpath(root)
    if (not _under(root_real, sessions_real)
            or os.path.normcase(root_real) == os.path.normcase(sessions_real)):
        raise ValueError("会话工作区目录不合法，拒绝访问")
    standalone_real = os.path.realpath(os.path.join(container, STANDALONE))
    if _under(root_real, standalone_real):
        raise ValueError("会话工作区不能位于独立兼容根内")
    return root_real


def user_container(owner):
    """旧用户根 ``users/<uid>`` 的真实路径；仅供服务内部迁移/旧数据使用。"""
    if owner is None:
        raise ValueError("user_container 需要明确的用户身份")
    return _user_container(_owner_segment(owner))


def user_workspace(owner=None, *, session_id=None):
    """当前用户的私有工作区。

    owner=None 时用当前线程 owner；主人也没有时回退到全局根（仅维护脚本/后台）。
    session_id=None 时用当前线程会话：有会话落在 users/<uid>/sessions/<sid>，
    有用户无会话落在独立兼容根 users/<uid>/standalone。

    users 容器、用户根、sessions 容器和会话根都必须是普通目录：任何一层是链接
    都拒绝，避免把链接目标当成可信根。owner / session_id 也必须是安全单一路径段。
    """
    owner_segment, session_segment = _resolve_identity(owner, session_id)
    if owner_segment is None:
        return WORKSPACE
    return _user_root(owner_segment, session_segment)


def delete_session_workspace(owner, session_id):
    """删除用户的某个会话工作区；不存在返回 False。

    与 user_workspace 不同，这里**绝不创建目录**，也不遍历链接：users、用户根、
    sessions 容器和会话根只要有一层是链接或不是普通目录就拒绝。目录不存在视为
    已经清理过（幂等）；删除目标内部的符号链接只删除链接本身，不跟随到外部。
    """
    owner_segment = _owner_segment(owner)
    session_segment = _session_segment(session_id)
    workspace = os.path.realpath(WORKSPACE)

    def existing_dir(path, label):
        try:
            st = os.lstat(path)
        except FileNotFoundError:
            return None
        except OSError as exc:
            raise ValueError(f"{label}不合法：{exc}") from exc
        if stat.S_ISLNK(st.st_mode):
            raise ValueError(f"{label}是链接，拒绝访问")
        if not stat.S_ISDIR(st.st_mode):
            raise ValueError(f"{label}不合法，拒绝访问")
        return os.path.realpath(path)

    users_real = existing_dir(os.path.join(workspace, USERS), "users 目录")
    if users_real is None:
        return False
    if not _under(users_real, workspace) or os.path.normcase(users_real) == os.path.normcase(workspace):
        raise ValueError("users 目录不合法，拒绝访问用户工作区")

    owner_real = existing_dir(os.path.join(users_real, owner_segment), "用户工作区目录")
    if owner_real is None:
        return False
    if (not _under(owner_real, users_real)
            or os.path.normcase(owner_real) == os.path.normcase(users_real)):
        raise ValueError("用户工作区目录不合法，拒绝访问")

    sessions_real = existing_dir(os.path.join(owner_real, SESSIONS), "会话目录")
    if sessions_real is None:
        return False
    if (not _under(sessions_real, owner_real)
            or os.path.normcase(sessions_real) == os.path.normcase(owner_real)):
        raise ValueError("会话目录不合法，拒绝访问")

    root_real = existing_dir(os.path.join(sessions_real, session_segment), "会话工作区目录")
    if root_real is None:
        return False
    if (not _under(root_real, sessions_real)
            or os.path.normcase(root_real) == os.path.normcase(sessions_real)):
        raise ValueError("会话工作区目录不合法，拒绝访问")
    standalone_real = os.path.realpath(os.path.join(owner_real, STANDALONE))
    if _under(root_real, standalone_real):
        raise ValueError("会话工作区不能位于独立兼容根内")

    shutil.rmtree(root_real)
    return True


def _browser_root(owner_segment, session_segment) -> str:
    """按已解析身份给出可信浏览器落盘根。"""
    if owner_segment is None:
        root = _ensure_dir(os.path.join(WORKSPACE, BROWSER), "browser 目录")
        return os.path.realpath(root)
    if session_segment is None:
        # 无会话保留旧映射 workspace/browser/<uid>，并拒绝链接。
        browser_dir = _ensure_dir(os.path.join(WORKSPACE, BROWSER), "browser 目录")
        browser_real = os.path.realpath(browser_dir)
        own = _ensure_dir(os.path.join(browser_real, owner_segment), "本人的浏览器目录")
        own_real = os.path.realpath(own)
        if (not _under(own_real, browser_real)
                or os.path.normcase(own_real) == os.path.normcase(browser_real)):
            raise ValueError("本人的浏览器目录不合法，拒绝访问")
        return own_real
    # 有会话：浏览器文件放在会话私有工作区内的 browser/，随会话一起隔离
    # 也便于文件工具和下载链接按同一会话根解析。
    user_root = _user_root(owner_segment, session_segment)
    own = _ensure_dir(os.path.join(user_root, BROWSER), "本人的浏览器目录")
    own_real = os.path.realpath(own)
    if not _under(own_real, user_root):
        raise ValueError("本人的浏览器目录不合法，拒绝访问")
    return own_real


def browser_workspace(owner=None, *, session_id=None):
    """当前身份（用户 + 会话）的浏览器文件落盘根的真实路径。"""
    owner_segment, session_segment = _resolve_identity(owner, session_id)
    return _browser_root(owner_segment, session_segment)


def shared_skills_root():
    """共享技能目录的真实路径（线上 workspace/skills 可能是指向 /opt/taffy-skills 的链接）。"""
    return os.path.realpath(os.path.join(WORKSPACE, SHARED_SKILLS))


def _under(path: str, root: str) -> bool:
    """path 是否等于 root 或在 root 里面（两边都按文件系统大小写规则比较）。"""
    target = os.path.normcase(path)
    base = os.path.normcase(root)
    return target == base or target.startswith(base.rstrip(os.sep) + os.sep)


# Windows 保留设备名：CON / NUL / COM1 之类会绕到设备上去，别当普通文件名放行
_RESERVED = frozenset(
    ["CON", "PRN", "AUX", "NUL"]
    + [f"COM{i}" for i in range(1, 10)]
    + [f"LPT{i}" for i in range(1, 10)]
)


def _reserved(name: str) -> bool:
    base = os.path.splitext(name)[0].rstrip(" .").upper()
    return base in _RESERVED


def _workspace_relative(path: str) -> str:
    """模型有时会拿到绝对路径（浏览器截图等）：只接受落在 workspace 内的，转回相对路径。"""
    rel = os.path.normpath(str(path or "."))
    if not os.path.isabs(rel):
        return rel
    root = os.path.realpath(WORKSPACE)
    absolute = os.path.realpath(rel)
    if os.path.normcase(absolute) == os.path.normcase(root):
        return "."
    if not _under(absolute, root):
        raise ValueError(f"路径超出工作区，只能操作 workspace 下的文件：{path}")
    return os.path.relpath(absolute, root)


def _session_relative(path: str, owner_segment, session_segment) -> str:
    """有用户上下文时的绝对路径归一：只接受当前会话工作区 / 浏览器根里的路径。"""
    absolute = os.path.realpath(os.path.normpath(str(path or ".")))
    browser = os.path.realpath(_browser_root(owner_segment, session_segment))
    if _under(absolute, browser):
        inside = os.path.relpath(absolute, browser)
        parts = [BROWSER, owner_segment]
        if inside != ".":
            parts.extend(inside.split(os.sep))
        return os.sep.join(parts)
    root = _user_root(owner_segment, session_segment)
    if _under(absolute, root):
        if os.path.normcase(absolute) == os.path.normcase(root):
            return "."
        return os.path.relpath(absolute, root)
    if _under(absolute, os.path.realpath(WORKSPACE)):
        raise ValueError(f"路径不属于当前会话的工作区：{path}")
    raise ValueError(f"路径超出工作区，只能操作自己的会话工作区里的文件：{path}")


def safe_path(path: str, owner=None, *, write: bool = False, session_id=None) -> str:
    """把相对路径解析成当前身份工作区内的绝对路径，越界就抛 ValueError。

    write=True 表示这次调用会写入 / 删除目标：共享技能目录一律拒绝，链接逃逸、
    跨用户、跨会话、越界同样拒绝。只读调用（默认）保持原有读语义。

    比较时两边都过一遍 normcase：Windows 文件系统不区分大小写，而 IDE 传进来的
    __file__ 可能是小写盘符 f:\\，realpath 返回的却是大写 F:\\，直接比字符串会误判越界。

    owner=None 表示没有登录身份（维护脚本 / 开发 CLI / 已认证后台）：沿用全局
    workspace 的旧行为，避免管理员后台和开发 CLI 回归；但共享技能目录不会因此变成
    可写目录。session_id=None 时用当前线程会话；显式传入时覆盖线程会话，供没有
    线程身份的 HTTP 回查使用。有用户无会话时落在独立兼容根。
    """
    if os.name == "nt":
        for seg in re.split(r"[\\/]+", str(path)):
            if seg and _reserved(seg):
                raise ValueError(f"路径里含 Windows 保留设备名，不能当普通文件用：{path}")
    owner_segment, session_segment = _resolve_identity(owner, session_id)
    raw = os.path.normpath(str(path or "."))
    if owner_segment is None:
        rel = _workspace_relative(raw)
    elif os.path.isabs(raw):
        rel = _session_relative(raw, owner_segment, session_segment)
    else:
        rel = raw

    # users 容器本身是链接：不管当前有没有 owner，都不能把它当可信根。
    if rel == USERS or rel.startswith(USERS + os.sep):
        if os.path.islink(os.path.join(WORKSPACE, USERS)):
            raise ValueError("users 目录是链接，拒绝访问用户工作区")

    # 兼容模型把「用户根」也写进路径：users/<当前用户>/xxx 等价于 xxx。
    # 别的用户的前缀直接拒绝，不能借这个绕过隔离。
    if owner_segment is not None and rel not in (".", ""):
        parts = rel.split(os.sep)
        if parts[0] == USERS:
            if len(parts) < 2:
                raise ValueError("不能直接访问 users 目录，请用自己工作区里的相对路径")
            if parts[1] != owner_segment:
                raise ValueError("不能访问其他用户的工作区")
            rel = os.sep.join(parts[2:]) if len(parts) > 2 else "."

    # 共享技能目录：只读；用真实路径做包含检查，防止目录里的链接跳出去。
    if rel == SHARED_SKILLS or rel.startswith(SHARED_SKILLS + os.sep):
        if write:
            raise ValueError("共享技能目录是只读的，不能写入或删除其中的文件")
        base = shared_skills_root()
        inside = "" if rel == SHARED_SKILLS else rel.split(os.sep, 1)[1]
        full = os.path.realpath(os.path.join(base, inside)) if inside else base
        if not _under(full, base):
            raise ValueError(f"共享技能目录不能通过链接访问目录外的文件：{path}")
        return full

    # 浏览器目录：本人只映射到 browser/<自己的 id>（会话调用落在会话根内的
    # browser/，无会话保留旧 workspace/browser/<uid>/），别人的目录直接拒绝。
    if rel == BROWSER or rel.startswith(BROWSER + os.sep):
        raw_root = os.path.join(WORKSPACE, BROWSER)
        # browser 本身是链接时，链接目标不能被当作可信根（后台/CLI 路线同样拒绝）。
        if os.path.islink(raw_root):
            raise ValueError("browser 目录是链接，拒绝访问浏览器文件")
        if owner_segment is None:
            # 维护脚本 / 后台：沿用全局 browser/ 目录，只做越界检查。
            root = os.path.realpath(raw_root)
            full = os.path.realpath(os.path.join(WORKSPACE, rel))
            if not _under(full, root):
                raise ValueError(f"浏览器路径超出浏览器目录：{path}")
            return full
        base = _browser_root(owner_segment, session_segment)
        parts = rel.split(os.sep)
        if len(parts) > 1 and parts[1] != owner_segment:
            raise ValueError("不能访问其他用户的浏览器文件")
        inside = os.sep.join(parts[2:]) if len(parts) > 2 else ""
        full = os.path.realpath(os.path.join(base, inside)) if inside else base
        if not _under(full, base):
            raise ValueError(f"浏览器路径超出本人的浏览器目录：{path}")
        return full

    # 其余都是私有工作区：owner + 会话决定根目录；owner=None 时是全局 workspace。
    if owner_segment is None:
        root = os.path.realpath(WORKSPACE)
    else:
        root = _user_root(owner_segment, session_segment)
    full = os.path.realpath(os.path.join(root, rel))
    if not _under(full, root):
        raise ValueError(f"路径超出工作区，只能操作 workspace 下的文件：{path}")
    # 写路径兜底：任何别名链接解析后落到真实共享技能目录都拒绝。
    # （owner=None 的后台 / CLI 路线走全局 workspace，绝不能借链接把共享技能写坏。）
    if write and _under(full, shared_skills_root()):
        raise ValueError("共享技能目录是只读的，不能通过链接别名写入")
    return full
