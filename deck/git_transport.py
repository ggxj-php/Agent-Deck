"""隔离 Git 远端步骤与服务端中继的接线（team task-49）。

边界与目标
==========

宿主侧的 ``git_broker.GitBroker`` 只接受固定回环地址的 smart HTTP 请求；沙箱里
没有直连路由，Git 只能经 ``egress_bridge.py`` 的回环桥（127.0.0.1:18080）把原始
HTTP 收发转进任务专属的 AF_UNIX socket。本模块就做这一条窄接线：

- **不执行 Git、不建普通代理、不改桥**：只校验固定 kind / branch / 远端与审批，
  构造固定 argv 和只读挂载，交给执行层已有的 ``step(argv, augmented_ro)``；
- bridge 脚本与 socket 用 ``execution._prepare_binds`` 在 ``staging.root`` 里建挂载
  脚手架；socket 是 ``staging.path`` 下的短路径，挂到桥的固定位置
  ``/run/taffy-egress.sock``；每次调用只起**这一个** ``GitBroker``，退出即撤；
- 网络隔离沿用执行层的固定属性（不额外放宽、也不关闭回环），失败一律抛错，
  绝不回落宿主直连或外部助手；
- Git 只认 ``http://127.0.0.1:18080/repo.git``（``git_broker.LOCAL_URL``）；真实
  远端只作为 ``GitBroker`` 的上游参数，永远不进入 Git 命令行。

固定协议
========

``kind`` 只有三种，服务与读取授权一一对应::

    lookup -> git-upload-pack   git ls-remote --refs <LOCAL_URL> refs/heads/<branch>
                                  approved_read=False：一律匿名，不带凭据
    fetch  -> git-upload-pack   git fetch --no-tags --no-recurse-submodules
                                      <LOCAL_URL> refs/heads/<branch>   # 只写 FETCH_HEAD
                                  approved_read=True：仅外层已消费 pull 审批后才允许
    push   -> git-receive-pack  git push --no-verify --recurse-submodules=no
                                      <LOCAL_URL> <new_oid>:refs/heads/<branch>
                                  按原 approved_update 传入写审批

``push`` 必须带外层已消费的真实用户审批 ``approved_update=(old_oid, new_oid,
branch)``：三元组、小写 40/64 位十六进制、new 不是删除（全 0）、branch 与参数一致；
命令固定非强推（无 ``+``、无 ``--force`` / ``--mirror`` / ``--tags``）。``lookup`` /
``fetch`` 不接受 ``approved_update``。所有 branch 走 ``git_protocol`` 的同一套 Git
安全子集校验。本模块只由服务端 Git 运行时调用，不注册为模型工具，也不对普通脚本
开放。

环境固定为::

    /usr/bin/python3 -I /opt/egress_bridge.py /usr/bin/env -u HTTPS_PROXY -u https_proxy
        ... GIT_ALLOW_PROTOCOL=http /usr/bin/git ...

``env -u`` 清掉桥注入的代理变量，避免 Git 走普通代理；其余赋值来自
``git_protocol.git_env()`` 的干净环境，并强制补齐 ``http.version=HTTP/1.1``、
足够大的 ``http.postBuffer``、``protocol.version=0``（git protocol v0）、
``http.followRedirects=false``（禁重定向）、``credential.helper=""`` /
``core.hooksPath=/dev/null``（无外部凭据助手与 hooks）、``submodule.recurse=false``
与 ``fetch.recurseSubmodules=false``（禁止隐式子模块）。

接口契约（``tests/test_git_transport.py`` 验收）::

    broker_step(staging, owner, ro_entries, step, remote, kind, branch,
                *, approved_update=None) -> step(argv, augmented_ro) 的原样结果
"""
import os
import re

from . import execution, git_broker, git_protocol
from .git_protocol import GIT_BINARY, GitProtocolError, git_env

# 沙箱内固定路径：解释器、回环桥、桥的宿主出口 socket。
PYTHON = "/usr/bin/python3"
ENV_BINARY = "/usr/bin/env"
BRIDGE_MOUNT = "/opt/egress_bridge.py"
EGRESS_SOCKET_MOUNT = "/run/taffy-egress.sock"
# 任务盘里给本步骤用的专属 socket（短路径，满足 AF_UNIX sun_path 上限）。
SOCKET_NAME = "git.sock"

# Git 侧唯一允许的地址；真实远端只进 GitBroker。
LOCAL_URL = git_broker.LOCAL_URL

KINDS = ("lookup", "fetch", "push")
SERVICES = {
    "lookup": "git-upload-pack",
    "fetch": "git-upload-pack",
    "push": "git-receive-pack",
}
# 读取授权：lookup 一律匿名；fetch 只在消费过 pull 审批后带已批准读；push 走写审批。
READ_APPROVAL = {
    "lookup": False,
    "fetch": True,
    "push": False,
}

# 桥会注入的代理变量：Git 必须直连固定回环地址，所以全部解绑。
_PROXY_ENV = ("HTTPS_PROXY", "https_proxy", "HTTP_PROXY", "http_proxy", "ALL_PROXY", "all_proxy")

# 本步骤强制补齐 / 覆盖的 Git 配置（其余是 git_env() 已固定的干净环境）。
_POST_BUFFER_BYTES = 50 * 1024 * 1024
_REQUIRED_CONFIG = (
    ("protocol.version", "0"),
    ("http.version", "HTTP/1.1"),
    ("http.postBuffer", str(_POST_BUFFER_BYTES)),
    ("http.followRedirects", "false"),
    ("protocol.http.allow", "always"),
    ("credential.helper", ""),
    ("core.hooksPath", "/dev/null"),
    ("submodule.recurse", "false"),
    ("fetch.recurseSubmodules", "false"),
)

_BRIDGE_SOURCE = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                              "egress_bridge.py")
_MAX_SOCKET_PATH = 107  # Linux AF_UNIX sun_path 108 字节（含结尾 NUL）
_MAX_OWNER = 2 ** 31 - 1
_HEX_OID_RE = re.compile(r"^(?:[0-9a-f]{40}|[0-9a-f]{64})$")


class GitTransportError(ValueError):
    """Git 远端步骤参数不合规：在建立中继 / 执行之前拒绝。"""


# ---------------------------------------------------------------- 输入校验

def _validate_owner(owner):
    """owner 只接受服务端登录态里的正整数账号 id。"""
    if isinstance(owner, bool) or not isinstance(owner, int):
        raise GitTransportError("缺少服务端账号身份（owner 必须是正整数）")
    if not 0 < owner <= _MAX_OWNER:
        raise GitTransportError("用户身份超出合法范围")
    return owner


def _validate_branch(branch):
    """复用结构化协议层的同一套 Git 安全子集校验。"""
    try:
        git_protocol._validate_branch(branch)
    except GitProtocolError as exc:
        raise GitTransportError("branch 不合法：%s" % exc) from exc
    return branch


def _canonical_remote(remote):
    """远端只允许规范 HTTPS github / gitee 三段地址，返回规范写法。"""
    try:
        return git_broker.canonical_remote(remote)
    except git_broker.BrokerError as exc:
        raise GitTransportError("远端不合法：%s" % exc) from exc


def _validate_approved_update(approved_update, branch):
    """push 审批三元组：小写 oid、new 不是删除、branch 与本次参数完全一致。"""
    if not isinstance(approved_update, tuple) or len(approved_update) != 3:
        raise GitTransportError("approved_update 必须是 (old_oid, new_oid, branch) 三元组")
    old_oid, new_oid, approved_branch = approved_update
    for label, oid in (("old_oid", old_oid), ("new_oid", new_oid)):
        if not isinstance(oid, str) or _HEX_OID_RE.fullmatch(oid) is None:
            raise GitTransportError("%s 必须是 40/64 位小写十六进制" % label)
    if set(new_oid) == {"0"}:
        raise GitTransportError("推送不能是删除")
    if approved_branch != branch:
        raise GitTransportError("审批分支与本次 push 分支不一致")
    _validate_branch(approved_branch)
    return (old_oid, new_oid, approved_branch)


def _staging_uid(staging):
    try:
        uid = staging.uid
    except AttributeError:
        raise GitTransportError("staging 必须是任务临时区（TaskStaging）") from None
    if isinstance(uid, bool) or not isinstance(uid, int) or not 0 < uid <= _MAX_OWNER:
        raise GitTransportError("任务 UID 不合法")
    return uid


def _staging_root_path(staging):
    try:
        raw = staging.root
    except AttributeError:
        raise GitTransportError("staging 必须是任务临时区（TaskStaging）") from None
    try:
        path = os.fspath(raw)
    except TypeError:
        raise GitTransportError("任务临时根路径不合法") from None
    if not isinstance(path, str) or not path:
        raise GitTransportError("任务临时根路径不合法")
    return path


def _socket_path(staging):
    """任务盘里的专属短 socket；宿主 GitBroker 绑这里，沙箱挂在固定位置。"""
    try:
        raw = staging.path
    except AttributeError:
        raise GitTransportError("staging 必须是任务临时区（TaskStaging）") from None
    try:
        base = os.fspath(raw)
    except TypeError:
        raise GitTransportError("任务临时盘路径不合法") from None
    if not isinstance(base, str) or not base:
        raise GitTransportError("任务临时盘路径不合法")
    path = os.path.join(base, SOCKET_NAME)
    if len(os.fsencode(path)) > _MAX_SOCKET_PATH:
        raise GitTransportError("任务中继 socket 路径过长")
    return path


def _bridge_source():
    """宿主侧回环桥脚本（只读挂进沙箱，内容不改）。"""
    path = os.path.realpath(_BRIDGE_SOURCE)
    if not os.path.isfile(path):
        raise GitTransportError("隔离环境缺少回环桥脚本，拒绝 Git 远端步骤")
    return path


# ---------------------------------------------------------------- 固定 argv

def _git_argv(kind, branch, approved_update):
    """按 kind 拼唯一允许的 Git 命令行；输入已在 broker_step 校验。"""
    argv = [GIT_BINARY, "--no-pager", "--literal-pathspecs"]
    ref = "refs/heads/" + branch
    if kind == "lookup":
        argv += ["ls-remote", "--refs", LOCAL_URL, ref]
    elif kind == "fetch":
        # 只取指定的远端分支；无 <src>:<dst> 映射，git 只写 FETCH_HEAD。
        argv += ["fetch", "--no-tags", "--no-recurse-submodules", LOCAL_URL, ref]
    else:
        new_oid = approved_update[1]
        # 固定非强推的单条更新；不接受任何额外 refspec / 选项。
        argv += [
            "push",
            "--no-verify",
            "--recurse-submodules=no",
            LOCAL_URL,
            new_oid + ":" + ref,
        ]
    return argv


def _step_env():
    """桥之后、Git 之前的固定环境赋值；只来自服务端，不含代理与客户端配置。"""
    env = dict(git_env())
    try:
        total = int(env.pop("GIT_CONFIG_COUNT"))
    except (KeyError, TypeError, ValueError):
        raise GitTransportError("Git 干净环境配置缺失") from None
    pairs = {}
    for index in range(total):
        key_name = "GIT_CONFIG_KEY_%d" % index
        value_name = "GIT_CONFIG_VALUE_%d" % index
        if key_name not in env or value_name not in env:
            raise GitTransportError("Git 干净环境配置索引不连续")
        pairs[env.pop(key_name)] = env.pop(value_name)
    pairs.update(_REQUIRED_CONFIG)
    env["GIT_CONFIG_COUNT"] = str(len(pairs))
    for index, (key, value) in enumerate(pairs.items()):
        env["GIT_CONFIG_KEY_%d" % index] = key
        env["GIT_CONFIG_VALUE_%d" % index] = value
    # 只允许 http 协议（覆盖 git_env 的 https）；其余协议一律拒绝。
    env["GIT_ALLOW_PROTOCOL"] = "http"
    entries = [ENV_BINARY]
    for name in _PROXY_ENV:
        entries.extend(("-u", name))
    entries.extend("%s=%s" % (name, value) for name, value in env.items())
    return entries


# ---------------------------------------------------------------- 唯一入口

def broker_step(staging, owner, ro_entries, step, remote, kind, branch, *,
                approved_update=None):
    """给一个隔离执行步骤接上任务专属 Git 中继，返回该步骤结果。

    - ``staging``：``execution.TaskStaging``（用 ``path`` / ``root`` / ``uid``）；
    - ``owner``：服务端正整数账号 id；``remote``：规范 HTTPS github / gitee 地址；
    - ``step(argv, augmented_ro)``：执行层固定步骤调用（如 ``git_runtime`` 的
      ``step``），返回值（退出码 / 输出 / 超时 / 超限 / 取消）原样透传；
    - ``ro_entries``：``_build_rootdir`` 给出的只读挂载列表，只读使用，返回副本；
    - ``approved_update``：仅 push 必填，且必须是外层已消费的真实用户写审批；
      lookup 一律匿名，fetch 的已批准读由本模块固定 ``approved_read=True`` 交给
      GitBroker（调用方负责先消费 pull 审批）；
    - 每次调用只建立一个 ``GitBroker``，退出上下文即撤 socket，绝不并发复用。
    """
    if not callable(step):
        raise GitTransportError("step 必须是执行层可调用对象")
    owner = _validate_owner(owner)
    if not isinstance(kind, str) or kind not in KINDS:
        raise GitTransportError("不支持的 Git 远端操作：%r" % (kind,))
    branch = _validate_branch(branch)
    canonical_remote = _canonical_remote(remote)
    if kind == "push":
        if approved_update is None:
            raise GitTransportError("push 必须带已消费的用户审批 approved_update")
        update = _validate_approved_update(approved_update, branch)
    else:
        if approved_update is not None:
            raise GitTransportError("%s 不接受 approved_update" % kind)
        update = None

    uid = _staging_uid(staging)
    root = _staging_root_path(staging)
    socket_path = _socket_path(staging)
    bridge = _bridge_source()
    argv = [PYTHON, "-I", BRIDGE_MOUNT, *_step_env(), *_git_argv(kind, branch, update)]

    broker = git_broker.GitBroker(
        socket_path,
        uid,
        owner,
        canonical_remote,
        service=SERVICES[kind],
        approved_update=update,
        # lookup / push 不传 approved_read：GitBroker 默认匿名读；fetch 才显式带
        # 已批准的读（外层必须先消费 pull 审批），凭据只在宿主侧构造。
        **({"approved_read": True} if READ_APPROVAL[kind] else {}),
    )
    with broker:
        extra = execution._prepare_binds(
            root,
            [
                (bridge, BRIDGE_MOUNT),
                (socket_path, EGRESS_SOCKET_MOUNT),
            ],
        )
        augmented_ro = list(ro_entries or ()) + list(extra)
        return step(argv, augmented_ro)


__all__ = ["GitTransportError", "broker_step"]
