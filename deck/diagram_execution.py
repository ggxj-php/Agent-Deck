"""两类绘图 C 结构校验的隔离适配器（内部模块，不是模型工具）。

``deck/tools/diagram_model.py``（活动 / 时序 / 结构图）和 ``deck/tools/usecase_model.py``
（用例图）都会在服务端拼一段 C 结构断言程序，旧行为是在宿主上用 gcc 编译并运行。
部署显式打开隔离（``TAFFY_EXEC_MODE``）后，这两条路径改走本适配器：复用
``deck/execution.py`` 的临时单元机制（``probe`` / ``task_staging`` / ``_build_rootdir`` /
``_unit_properties`` / ``_run_unit`` / 并发锁 / 取消回收）在受限环境里编译执行。

边界（服务端内部契约，模型侧不可达）：

- 只接受服务端生成的 C 字符串和固定编译模式（``diagram`` / ``usecase``）；不接受
  argv / 环境变量 / 挂载 / 路径 / uid / gcc 等参数。
- 身份固定读取 ``sandbox.current_owner()``：缺失、非正整数一律拒绝。
- 不需要用户工作区：``task_staging()`` 里只建空的 ``work`` / ``scratch`` / ``tmp``；
  没有技能挂载（``_build_rootdir(..., skill_host=None)``）、没有回写。
- 隔离未开启、身份缺失、环境不就绪、并发繁忙、被取消：一律 fail closed 返回拒绝结果，
  **绝不回退宿主 gcc**。调用方（两个绘图入口）在隔离开启后直接使用这里的结果。
- 限额在本层收紧：源码 ≤ ``MAX_CODE_BYTES``、编译 + 运行总超时 ``DIAGRAM_MAX_SECONDS``、
  输出累计 ≤ ``OUTPUT_LIMIT_BYTES``（超限由执行器 kill 整个 unit cgroup）。
"""

import inspect
import os
import time
import uuid

from . import execution, execution_access, sandbox

# 固定编译选项：和旧宿主行为一致，只由服务端选择，模型不能传选项
COMPILE_OPTIONS = {
    "diagram": ("-std=c11", "-Wall", "-Wextra", "-O0"),
    "usecase": ("-std=c11", "-Wall", "-Wextra", "-Werror", "-O0"),
}

MAX_CODE_BYTES = 256 * 1024
COMPILE_SECONDS = 15
RUN_SECONDS = 5
DIAGRAM_MAX_SECONDS = COMPILE_SECONDS + RUN_SECONDS
OUTPUT_LIMIT_BYTES = 64 * 1024
COMPILE_ERROR_CHARS = 1800
STDOUT_CHARS = 1000
STDERR_CHARS = 2000
UNIT_PREFIX = "taffy-diagram"
SOURCE_NAME = "main.c"
EXE_NAME = "main"
DENIED_PREFIX = "隔离绘图校验拒绝执行："


def isolation_enabled():
    """部署是否显式打开隔离；关闭时调用方保留旧宿主行为（开发模式）。"""
    return execution.isolation_enabled()


def _denied(reason):
    return {
        "ok": False,
        "compiled": False,
        "isolated": True,
        "denied": True,
        "error": DENIED_PREFIX + str(reason),
    }


def _validated(code, mode):
    """校验服务端输入，返回 (固定编译选项, 问题说明)。不碰任何系统状态。"""
    options = COMPILE_OPTIONS.get(str(mode or "").strip().lower())
    if options is None:
        return None, f"不支持的编译模式：{mode!r}"
    if not isinstance(code, str):
        return None, "C 校验源码必须是服务端生成的字符串"
    if not code.strip():
        return None, "C 校验源码为空"
    if "\x00" in code:
        return None, "C 校验源码不能含 NUL"
    if len(code.encode("utf-8", "replace")) > MAX_CODE_BYTES:
        return None, f"C 校验源码过大（上限 {MAX_CODE_BYTES // 1024} KiB）"
    return options, ""


def run_c_check(code, mode="diagram", is_cancelled=None):
    """在隔离单元里编译并运行一段 C 结构校验程序。

    返回结构的键与旧宿主实现保持兼容（``ok`` / ``compiled`` / ``run_code`` /
    ``stdout`` / ``stderr`` / ``error``），额外带 ``isolated`` 标记；拒绝时带
    ``denied: True``。任何失败都不会回退宿主 gcc。
    """
    if not isolation_enabled():
        return _denied("隔离执行未开启（TAFFY_EXEC_MODE 未显式配置）")
    options, problem = _validated(code, mode)
    if options is None:
        return _denied(problem)
    try:
        owner_key = execution._validate_owner(sandbox.current_owner())
    except execution.ExecutionDenied as exc:
        return _denied(str(exc))
    # 绘图校验同样是执行入口：实时查库，run_code 被撤销 / 账号被封禁一律拒绝。
    try:
        execution_access.require_run_code(int(owner_key))
    except execution_access.AccessDenied as exc:
        return _denied(str(exc))
    ready, reason = execution.probe()
    if not ready:
        return _denied(f"隔离环境不可用：{reason}")
    try:
        return _run_isolated(code, options, owner_key, is_cancelled)
    except execution.ExecutionDenied as exc:
        return _denied(str(exc))
    except execution.ExecutionBusy as exc:
        return _denied(f"执行繁忙：{exc}")
    except execution.ExecutionUnavailable as exc:
        return _denied(str(exc))
    except OSError as exc:
        return _denied(f"隔离单元启动失败：{exc}")
    except Exception as exc:  # noqa: BLE001 - 绘图校验失败只能拒绝，不能影响工具主流程
        return _denied(f"隔离绘图校验内部错误：{exc}")


def _task_staging(factory, owner_key, uid):
    """调用执行器的 ``task_staging``，兼容两种交付形态。

    执行器约定 ``with execution.task_staging(owner_key, uid=None) as st:``，``st``
    带 ``path`` / ``work`` / ``scratch`` / ``tmp`` 属性；早期约定直接 yield 路径字符串。
    这里按签名传参、按属性取路径，两种都能用，且仍然只用执行器给的临时任务路径，
    不自己建顶层临时目录。
    """
    try:
        params = inspect.signature(factory).parameters
    except (TypeError, ValueError):
        params = {}
    if not params:
        return factory()
    kwargs = {"uid": uid} if "uid" in params else {}
    return factory(owner_key, **kwargs)


def _staging_path(staging):
    """任务临时目录：task_staging 返回对象取 .path，返回字符串就直接用。"""
    raw = getattr(staging, "path", staging)
    return os.fspath(raw)


def _run_isolated(code, options, owner_key, is_cancelled):
    """拿 UID / 并发额度 / 任务临时路径，复用执行器内部函数完成编译 + 运行。"""
    factory = getattr(execution, "task_staging", None)
    if factory is None:
        # 执行器还没提供受限任务路径时也不能自己建顶层临时目录，只能拒绝
        raise execution.ExecutionUnavailable(
            "隔离执行器缺少 task_staging()，拒绝在宿主回退编译"
        )
    uid = execution._assign_uid(owner_key)
    lock = execution._acquire_slot(owner_key)
    try:
        with _task_staging(factory, owner_key, uid) as staging:
            return _compile_and_run(_staging_path(staging), code, options, uid, is_cancelled)
    finally:
        execution._release_slot(lock)


def _prepare_dirs(staging, uid):
    """最小空工作区 + scratch + 私有 /tmp；属主是任务 UID，不碰任何用户文件。"""
    paths = {}
    for name in ("work", "scratch", "tmp"):
        path = os.path.join(staging, name)
        os.makedirs(path, 0o700, exist_ok=True)
        os.chmod(path, 0o700)
        execution._chown(path, uid, uid)
        paths[name] = path
    return paths


def _write_source(scratch, code, uid):
    source = os.path.join(scratch, SOURCE_NAME)
    with open(source, "w", encoding="utf-8") as fh:
        fh.write(code)
    os.chmod(source, 0o600)
    execution._chown(source, uid, uid)
    return source


def _remaining(deadline):
    return deadline - time.monotonic()


def _compile_and_run(staging, code, options, uid, is_cancelled):
    dirs = _prepare_dirs(staging, uid)
    _write_source(dirs["scratch"], code, uid)
    root, ro_entries = execution._build_rootdir(staging, uid, uid, None)
    gcc = execution._compiler(".c")
    exe = execution.SCRATCH_MOUNT + "/" + EXE_NAME
    compile_argv = [
        gcc,
        *options,
        "-static",
        execution.SCRATCH_MOUNT + "/" + SOURCE_NAME,
        "-o",
        exe,
    ]
    env_argv = execution._env_argv(False)
    token = uuid.uuid4().hex[:12]
    deadline = time.monotonic() + DIAGRAM_MAX_SECONDS

    if is_cancelled is not None and is_cancelled():
        raise execution.ExecutionDenied("绘图 C 校验已被取消")
    remaining = _remaining(deadline)
    if remaining <= 0:
        raise execution.ExecutionUnavailable("绘图 C 校验超时")
    properties = execution._unit_properties(staging, root, ro_entries, remaining)
    compile_rc, raw, timed, limited, cancelled = execution._run_unit(
        f"{UNIT_PREFIX}-{token}-0.service",
        uid,
        env_argv,
        compile_argv,
        "",
        min(remaining, COMPILE_SECONDS),
        None,
        is_cancelled,
        properties,
        OUTPUT_LIMIT_BYTES,
    )
    text = execution._decode(raw) if raw else ""
    if cancelled:
        raise execution.ExecutionDenied("绘图 C 校验已被取消")
    if timed:
        raise execution.ExecutionUnavailable("绘图 C 校验编译超时")
    if limited:
        return _denied("C 校验编译输出超过隔离上限")
    if compile_rc != 0:
        return {
            "ok": False,
            "compiled": False,
            "isolated": True,
            "error": text[-COMPILE_ERROR_CHARS:] or "gcc 编译失败",
        }

    if is_cancelled is not None and is_cancelled():
        raise execution.ExecutionDenied("绘图 C 校验已被取消")
    remaining = _remaining(deadline)
    if remaining <= 0:
        raise execution.ExecutionUnavailable("绘图 C 校验超时")
    properties = execution._unit_properties(staging, root, ro_entries, remaining)
    run_rc, raw, timed, limited, cancelled = execution._run_unit(
        f"{UNIT_PREFIX}-{token}-1.service",
        uid,
        env_argv,
        [exe],
        "",
        min(remaining, RUN_SECONDS),
        None,
        is_cancelled,
        properties,
        OUTPUT_LIMIT_BYTES,
    )
    text = execution._decode(raw) if raw else ""
    if cancelled:
        raise execution.ExecutionDenied("绘图 C 校验已被取消")
    if timed:
        return {
            "ok": False,
            "compiled": True,
            "isolated": True,
            "denied": True,
            "error": DENIED_PREFIX + "C 校验程序运行超时",
        }
    if limited:
        return {
            "ok": False,
            "compiled": True,
            "isolated": True,
            "denied": True,
            "error": DENIED_PREFIX + "C 校验程序输出超过隔离上限",
        }
    # 隔离单元用 --pipe 把 stderr 并进同一路输出，无法再区分流：两路都放合并结果，
    # 保持旧返回结构的键不变（编译 / 结构断言的提示都走 stderr）。
    return {
        "ok": run_rc == 0,
        "compiled": True,
        "run_code": run_rc,
        "isolated": True,
        "stdout": text[-STDOUT_CHARS:],
        "stderr": text[-STDERR_CHARS:],
    }
