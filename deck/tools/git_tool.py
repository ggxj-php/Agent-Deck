"""唯一的 Git 工具入口：结构化 action → 协议校验 → 隔离执行 → 文本结果。

模型只能选固定 action 并给项目路径 / 分支 / 文件 / 消息；参数先由
``git_protocol.parse_request`` 校验，再交给 ``git_runtime`` 在隔离临时单元里执行。
本模块不拼 shell、不执行任意命令、不读凭据，也不会回退宿主 Git。
"""
from .. import execution, git_actions, git_protocol, git_runtime, sandbox

# 唯一 schema：注册层只看见这一条（工具名 git）。
SPECS = git_protocol.SPECS

_ARGS_KEYS = frozenset({"action", "path", "url", "branch", "files", "message"})


def _redact_url(value):
    """克隆 URL 的日志形态：去掉 userinfo / query / fragment，绝不回显凭据。"""
    if not isinstance(value, str):
        return "***"
    scheme, separator, rest = value.partition("://")
    if not separator:
        return "***"
    authority, slash, tail = rest.partition("/")
    if "@" in authority:
        authority = "***@" + authority.rsplit("@", 1)[1]
    tail = tail.split("?", 1)[0].split("#", 1)[0]
    return scheme + "://" + authority + ("/" + tail if slash else "")


def sanitize_arguments(args):
    """工具记录 / 执行之前的安全参数：非法 Git 请求直接拒绝并返回脱敏参数。

    返回 ``(safe_args, error)``：``error`` 非空时调用方不得执行 Git（尤其不能把
    变形后的 URL 交给 Git），只把安全的错误文本交回模型 / 日志。
    """
    if not isinstance(args, dict):
        return {}, "错误：Git 参数必须是 JSON 对象"
    safe = dict(args)
    if "url" in safe:
        safe["url"] = _redact_url(safe["url"])
    unknown = set(args) - _ARGS_KEYS
    if unknown:
        return safe, "错误：Git 参数不合法：不支持的参数：%s" % "、".join(sorted(unknown))
    try:
        git_protocol.parse_request(
            args.get("action"),
            args.get("path"),
            url=args.get("url"),
            branch=args.get("branch"),
            files=args.get("files"),
            message=args.get("message"),
        )
    except (git_protocol.GitProtocolError, TypeError, ValueError) as exc:
        return safe, "错误：Git 参数不合法：%s" % exc
    return safe, None


def git(action, path, *, url=None, branch=None, files=None, message=None):
    """执行一个结构化 Git 请求，返回给模型看的文本结果。"""
    try:
        request = git_protocol.parse_request(
            action, path, url=url, branch=branch, files=files, message=message
        )
    except git_protocol.GitProtocolError as exc:
        return "错误：Git 参数不合法：%s" % exc
    try:
        outcome = git_runtime.run_git(sandbox.current_owner(), request)
    except git_runtime.GitDenied as exc:
        return "错误：%s" % exc
    except git_runtime.GitUnavailable as exc:
        return "错误：隔离 Git 不可用：%s；已拒绝执行，不会回退宿主" % exc
    except git_actions.ActionDenied as exc:
        return "错误：%s" % git_actions._redact(str(exc))
    except execution.ExecutionDenied as exc:
        return "错误：隔离执行拒绝：%s" % exc
    except execution.ExecutionUnavailable as exc:
        return "错误：隔离执行不可用：%s；已拒绝执行，不会回退宿主" % exc
    except execution.ExecutionBusy as exc:
        return "错误：执行环境繁忙：%s" % exc
    if not isinstance(outcome, git_runtime.GitOutcome):
        return "错误：Git 执行层返回了无法识别的结果"
    return outcome.text


__all__ = ["SPECS", "git", "sanitize_arguments"]
