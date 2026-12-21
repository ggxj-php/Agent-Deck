"""执行访问控制：联网步骤的唯一受控入口（run_code 与后续 Git 复用）。

口径来自 ``docs/superpowers/specs/2026-12-20-execution.md`` 与 task-40：

- 身份 / 角色 / 联网 / Git 授权只认服务端账号库，每次 ``resolve_policy`` 现查；
  模型不能传角色，也不能用参数把权限“升级”成角色默认之外的东西。
- ``network_step`` 是唯一允许把任务接上宿主机出口的上下文管理器：内部为当前任务建
  ``EgressSession(staging.path + "/egress.sock", staging.uid, provider)``，只把 0600
  socket 与回环桥、公网 CA 以只读方式挂进隔离环境。
- ``provider`` 每个 CONNECT / 每次连接刷新都重新查库：``run_code`` 被撤销、账号被
  封禁、角色被降级、网络总开关被关，下一次查询就拒绝；已建立连接据此断开。
  ``purpose='git'`` 时额外要求 ``git_local``；网络 off 一律拒绝。
- 网络关闭时不会“偷偷直连”：不建出口会话、不注入代理变量，直接抛 ``AccessDenied``。
- ``wrapped_argv`` 固定为 ``env <CA 变量> <NODE_USE_ENV_PROXY=1> /usr/bin/python3 -I
  /opt/egress_bridge.py <原 argv>``，由调用方拼在 ``setpriv`` 与 ``env -i <白名单>``
  之后（``env`` 会先解析这些 NAME=VALUE 再执行 bridge；Node 22.23+ 靠
  ``NODE_USE_ENV_PROXY`` 让 fetch / https 读取 HTTPS_PROXY）；``augmented_ro_entries``
  是原列表的副本，绝不修改调用方传入的 argv / ro_entries。
"""
import contextlib
import os

from . import egress, execution_policy

# 沙箱内固定路径：回环桥脚本、宿主出口 socket、公网 CA。
EGRESS_BRIDGE_MOUNT = "/opt/egress_bridge.py"
EGRESS_SOCKET_MOUNT = "/run/taffy-egress.sock"
EGRESS_SOCKET_NAME = "egress.sock"
CA_BUNDLE = "/etc/ssl/certs/ca-certificates.crt"
PYTHON = "/usr/bin/python3"

# purpose 只允许这两个：run_code 普通脚本 / git 工具（后续任务复用）。
PURPOSES = ("run_code", "git")


class AccessDenied(RuntimeError):
    """身份、策略或联网授权不满足：拒绝执行，绝不回退宿主直连。"""


def _positive_owner(owner) -> int:
    """owner 只接受服务端登录态里的正整数账号 id。"""
    if isinstance(owner, bool) or not isinstance(owner, int) or owner <= 0:
        raise AccessDenied("缺少有效的服务端正整数账号身份，拒绝联网 / 执行")
    return owner


def _ca_bundle() -> str:
    path = os.path.realpath(CA_BUNDLE)
    if not os.path.isfile(path):
        raise AccessDenied("隔离环境缺少公网 CA 证书，拒绝联网")
    return path


def _bridge_path() -> str:
    path = os.path.realpath(
        os.path.join(os.path.dirname(os.path.abspath(__file__)), "egress_bridge.py")
    )
    if not os.path.isfile(path):
        raise AccessDenied("隔离环境缺少回环桥脚本，拒绝联网")
    return path


def require_run_code(owner):
    """实时解析策略；``run_code`` 不允许（或账号不存在 / 被封 / 查库失败）即拒绝。"""
    owner = _positive_owner(owner)
    try:
        policy = execution_policy.resolve_policy(owner)
    except execution_policy.PolicyDenied as exc:
        raise AccessDenied(f"执行权限校验失败：{exc}") from exc
    if not policy.run_code:
        raise AccessDenied("执行权限已被禁用（run_code=false）")
    return policy


def _check_purpose_policy(policy, purpose):
    """在已解析的策略上检查本 purpose 的额外授权；网络 off 一律拒绝。"""
    if purpose not in PURPOSES:
        raise AccessDenied(f"未知的联网用途：{purpose!r}")
    if policy.network == "off":
        raise AccessDenied("联网未授权（网络已关闭）")
    if purpose == "git":
        if not policy.git_local:
            raise AccessDenied("未授权本地 Git（git_local=false），拒绝联网")
    return policy


def _provider(owner, purpose):
    """给 EgressSession 的可信闭包：每个 CONNECT / 刷新都重新查库。"""

    def provider():
        try:
            policy = execution_policy.resolve_policy(owner)
        except execution_policy.PolicyDenied as exc:
            raise egress.EgressDenied(str(exc)) from exc
        if purpose == "run_code" and not policy.run_code:
            raise egress.EgressDenied("执行权限已失效（run_code=false）")
        if policy.network == "off":
            raise egress.EgressDenied("网络授权已撤销")
        if purpose == "git" and not policy.git_local:
            raise egress.EgressDenied("本地 Git 授权已撤销")
        return policy

    return provider


@contextlib.contextmanager
def network_step(staging, owner: int, argv, ro_entries, *, purpose="run_code"):
    """给一个执行步骤接上受控联网；yield ``(wrapped_argv, augmented_ro_entries)``。

    - ``staging`` 是 ``execution.TaskStaging``（用 ``path`` / ``uid``）；
    - ``owner`` 必须是服务端正整数账号 id；
    - ``argv`` / ``ro_entries`` 只读使用，返回副本；
    - 退出上下文即关闭出口会话（撤权、断开已有连接、删除 socket）。
    """
    owner = _positive_owner(owner)
    if purpose not in PURPOSES:
        raise AccessDenied(f"未知的联网用途：{purpose!r}")
    if purpose == "git":
        # Git 不是 run_code：只要求实时策略里 git_local 与网络授权，不依赖 run_code。
        try:
            policy = execution_policy.resolve_policy(owner)
        except execution_policy.PolicyDenied as exc:
            raise AccessDenied(f"执行权限校验失败：{exc}") from exc
        _check_purpose_policy(policy, purpose)
    else:
        policy = require_run_code(owner)
        _check_purpose_policy(policy, purpose)

    socket_path = os.path.join(os.fspath(staging.path), EGRESS_SOCKET_NAME)
    try:
        uid = int(staging.uid)
    except (TypeError, ValueError):
        raise AccessDenied("任务 UID 不合法，拒绝联网") from None
    if uid <= 0:
        raise AccessDenied("任务 UID 不合法，拒绝联网")

    ca = _ca_bundle()
    bridge = _bridge_path()
    # 调用方拿到的 ro_entries 是 ``_build_rootdir`` 已经拼好的 str 列表；
    # 新增挂载点由本模块用执行器的同一套脚手架函数建好，避免各调用方重复实现。
    from . import execution as execution_mod  # 延迟导入：execution 顶层会 import 本模块

    extra_entries = execution_mod._prepare_binds(
        os.fspath(staging.root),
        [
            (bridge, EGRESS_BRIDGE_MOUNT),
            (ca, ca),
            (socket_path, EGRESS_SOCKET_MOUNT),
        ],
    )
    augmented = list(ro_entries or ()) + list(extra_entries)
    # env -i 之后由 /usr/bin/env 解析这些赋值，再执行回环桥。
    wrapped = [
        "SSL_CERT_FILE=" + ca,
        "GIT_SSL_CAINFO=" + ca,
        "NODE_EXTRA_CA_CERTS=" + ca,
        # Node 22.23+ 支持 --use-env-proxy；默认 fetch 不读 HTTPS_PROXY，这里用
        # 官方环境变量开关让联网 Node 脚本也走任务出口（不支持的老版本会忽略）。
        "NODE_USE_ENV_PROXY=1",
        PYTHON,
        "-I",
        EGRESS_BRIDGE_MOUNT,
        *list(argv or ()),
    ]

    session = egress.EgressSession(socket_path, uid, _provider(owner, purpose))
    with session:
        yield wrapped, augmented


__all__ = [
    "AccessDenied",
    "CA_BUNDLE",
    "EGRESS_BRIDGE_MOUNT",
    "EGRESS_SOCKET_MOUNT",
    "EGRESS_SOCKET_NAME",
    "PURPOSES",
    "network_step",
    "require_run_code",
]
