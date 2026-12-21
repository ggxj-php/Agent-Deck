"""工作区沙箱：私有工作区按用户隔离，共享技能目录只读。

路径分三类：

1. **私有工作区** ``workspace/users/<uid>/``：本人可读可写可删；别人的一律拒绝。
2. **共享技能目录** ``workspace/skills``（线上是受管链接，例如指向
   ``/opt/taffy-skills``）：所有用户只读共用，``write=True`` 时一律拒绝。
   这里按**真实路径**做包含检查，目录里的链接不能把访问带出真实共享根。
3. **浏览器目录** ``workspace/browser/<uid>/``：按当前用户映射，别人的目录拒绝。

``owner=None``（没有登录身份的维护脚本 / 开发 CLI / 已认证的后台管理入口）保持
旧行为：落在全局 ``workspace`` 下，可读写；但共享技能目录仍然只读，不能借“缺
owner”把共享目录退化成可写的全局目录。

读写必须显式区分：读路径用默认 ``write=False``；所有会落盘 / 删除的调用要传
``write=True``，这样共享只读目录和链接逃逸在写路径上一定会被拦住。
"""
import os
import re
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


def user_workspace(owner=None):
    """用户的私有工作区。owner=None 时用当前线程 owner；都没有才回退到全局根（仅维护脚本）。

    ``users`` 容器和 ``users/<owner>`` 本身都必须是普通目录：如果它们是指向别处
    （尤其是别的用户）的链接，就把链接目标当成可信根了，一律拒绝。
    owner 也必须是安全单一路径段，兼容历史遗留的安全字符串 owner。
    """
    uid = owner if owner is not None else current_owner()
    if uid is None:
        return WORKSPACE
    segment = _owner_segment(uid)
    container = os.path.join(WORKSPACE, USERS)
    if os.path.islink(container):
        raise ValueError("users 目录是链接，拒绝访问用户工作区")
    path = os.path.join(container, segment)
    try:
        os.makedirs(path, exist_ok=True)
    except OSError as exc:
        raise ValueError(f"用户工作区目录不合法：{exc}") from exc
    if os.path.islink(path):
        raise ValueError("用户工作区目录是链接，拒绝访问")
    return path


def _owner_segment(owner) -> str:
    """把 owner 转成能安全拼进路径的单一段；不安全的标识直接拒绝。"""
    segment = str(owner)
    if (not segment or segment in (".", "..") or _OWNER_BAD.search(segment)
            or (os.altsep and os.altsep in segment)):
        raise ValueError(f"用户标识不合法，拒绝访问工作区：{owner!r}")
    return segment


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


def safe_path(path: str, owner=None, *, write: bool = False) -> str:
    """把相对路径解析成 workspace 内的绝对路径，越界就抛 ValueError。

    write=True 表示这次调用会写入 / 删除目标：共享技能目录一律拒绝，链接逃逸、
    跨用户、越界同样拒绝。只读调用（默认）保持原有读语义。

    比较时两边都过一遍 normcase：Windows 文件系统不区分大小写，而 IDE 传进来的
    __file__ 可能是小写盘符 f:\\，realpath 返回的却是大写 F:\\，直接比字符串会误判越界。

    owner=None 表示没有登录身份（维护脚本 / 开发 CLI / 已认证后台）：沿用全局
    workspace 的旧行为，避免管理员后台和开发 CLI 回归；但共享技能目录不会因此变成
    可写目录。
    """
    if os.name == "nt":
        for seg in re.split(r"[\\/]+", str(path)):
            if seg and _reserved(seg):
                raise ValueError(f"路径里含 Windows 保留设备名，不能当普通文件用：{path}")
    rel = _workspace_relative(path)
    owner = current_owner() if owner is None else owner
    owner_segment = None if owner is None else _owner_segment(owner)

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

    # 浏览器目录：本人只映射到 browser/<自己的 id>，别人的目录直接拒绝。
    if rel == BROWSER or rel.startswith(BROWSER + os.sep):
        raw_root = os.path.join(WORKSPACE, BROWSER)
        # browser 本身是链接时，链接目标不能被当作可信根（后台/CLI 路线同样拒绝）。
        if os.path.islink(raw_root):
            raise ValueError("browser 目录是链接，拒绝访问浏览器文件")
        root = os.path.realpath(raw_root)
        if owner_segment is None:
            # 维护脚本 / 后台：沿用全局 browser/ 目录，只做越界检查。
            full = os.path.realpath(os.path.join(WORKSPACE, rel))
            if not _under(full, root):
                raise ValueError(f"浏览器路径超出浏览器目录：{path}")
            return full
        own = os.path.join(raw_root, owner_segment)
        if os.path.islink(own):
            raise ValueError("本人的浏览器目录是链接，拒绝访问")
        base = os.path.realpath(own)
        if not _under(base, root):
            raise ValueError(f"本人的浏览器目录不合法，拒绝访问：{path}")
        parts = rel.split(os.sep)
        if len(parts) > 1 and parts[1] != owner_segment:
            raise ValueError("不能访问其他用户的浏览器文件")
        inside = os.sep.join(parts[2:]) if len(parts) > 2 else ""
        full = os.path.realpath(os.path.join(base, inside)) if inside else base
        if not _under(full, base):
            raise ValueError(f"浏览器路径超出本人的浏览器目录：{path}")
        return full

    # 其余都是私有工作区：owner 决定根目录；owner=None 时是全局 workspace（后台 / CLI）。
    base = user_workspace(owner)
    root = os.path.realpath(base)
    full = os.path.realpath(os.path.join(root, rel))
    if not _under(full, root):
        raise ValueError(f"路径超出工作区，只能操作 workspace 下的文件：{path}")
    # 写路径兜底：任何别名链接解析后落到真实共享技能目录都拒绝。
    # （owner=None 的后台 / CLI 路线走全局 workspace，绝不能借链接把共享技能写坏。）
    if write and _under(full, shared_skills_root()):
        raise ValueError("共享技能目录是只读的，不能通过链接别名写入")
    return full
