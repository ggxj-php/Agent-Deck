"""代码运行工具：只按扩展名挑解释器，不接受任意命令字符串，所以拼不出 shell 命令。"""
import locale
import os
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time

from .. import execution, sandbox
from ..config import CXX
from ..sandbox import safe_path
from . import _codescan
from . import jobs as jobs_mod

SPECS = [
    {
        "type": "function",
        "function": {
            "name": "run_code",
            "description": "编译并运行 workspace 里**已经存在**的代码文件，返回程序输出（含报错）。如果文件是本轮刚生成的，必须先单独 write_file，等它返回成功后再调用 run_code，不要和 write_file 放在同一轮并发调用。支持 .py / .js / .java / .cpp / .c；.java 和 C/C++ 会先编译再运行。只能读写 workspace（相对路径、不许用 ..），起进程 / 越界路径 / 系统文件都会被拦。普通用户默认有基础 HTTPS 联网（约百个常用站点，精确到完整域名：GitHub / Gitee / PyPI / npm、百度 / 必应 / Google / DuckDuckGo / 搜狗、知乎 / B 站公开 API / CSDN / 掘金 / 博客园 / 简书、Stack Overflow / 维基百科 / Wikimedia、Hugging Face / 魔搭 / HF Mirror 及其下载主机、清华 / 阿里云 / 中科大 / 腾讯云 / 华为云镜像、GitLab / GitHub Releases / jsDelivr / unpkg / cdnjs、MDN / Python / Node / 微软 Learn / 菜鸟教程、arXiv / PubMed / Crossref / OpenAlex、Open-Meteo / 公开汇率 / 地理接口 / JSONPlaceholder、Unsplash / Pixabay / Pexels），清单外域名和子域一律拒绝，也不提供通用代理、短链、任意上传或云存储；脚本按需走宿主受控代理，管理员可扩展域名；编译语言和技能默认离线。C/C++ 是 TDM-GCC 4.9.2，只到 C++11：别用 C++14/17 的语法和标准库。\n\n联网说明（仅 .py / .js）：network=true 表示本次脚本要访问公网，只给已授权的 HTTPS 代理，不能借此升权；只有 Python / Node 普通脚本可用，技能脚本和编译语言默认离线。联网时只复制当前脚本所在父目录作为项目副本（工作区根脚本只复制脚本本身，只回写新增输出；子目录脚本以该目录为项目根，按实际回写逻辑增改删），副本里排除 .git、密钥 / 凭据和链接。network 省略时自动判断：脚本里 import / require / fetch 了网络能力才申请联网；network=false 或未授权时明确拒绝网络动作，不会偷偷直连。",
            "parameters": {
                "type": "object",
                "properties": {
                    "path": {
                        "type": "string",
                        "description": "相对 workspace 的代码文件路径，例如 test.py",
                    },
                    "args": {
                        "type": "array",
                        "items": {"type": "string"},
                        "description": "传给程序的命令行参数，可选",
                    },
                    "stdin": {
                        "type": "string",
                        "description": "程序的标准输入内容，可选",
                    },
                    "timeout": {
                        "type": "integer",
                        "description": "超时秒数，默认 20，最大 60",
                    },
                    "background": {
                        "type": "boolean",
                        "description": "后台运行：立即返回 job_id，之后用 job_output 取结果；长任务用。",
                    },
                    "network": {
                        "type": "boolean",
                        "description": "是否联网运行（仅 .py / .js）。true 申请已授权的 HTTPS 代理；false 强制离线；省略按脚本是否 import / require 网络库自动判断。联网时只复制当前脚本所在目录，排除 .git / 密钥 / 凭据 / 链接，只回写新增输出。",
                    },
                },
                "required": ["path"],
            },
        },
    },
]

_RUNNERS = {".js": ["node"], ".mjs": ["node"], ".cjs": ["node"]}

# Python 不是直接跑，而是先过一层审计钩子，越界操作当场被拦
_PY_GUARD = os.path.join(os.path.dirname(os.path.abspath(__file__)), "_pyguard.py")

# JS 没有钩子可用，改用 Node 自带的权限模型：普通脚本只放开 workspace 读写；
# 技能脚本按管理员信任代码处理，额外允许起子进程（archify / PPT 等渲染器需要）。
_NODE_PERM_OK = None


def _node_perm_supported():
    """Node 20+ 才有 --permission；老版本传了会直接 bad option。"""
    global _NODE_PERM_OK
    if _NODE_PERM_OK is None:
        try:
            ver = subprocess.run(["node", "--version"], capture_output=True,
                                 text=True, timeout=5).stdout.strip().lstrip("v")
            _NODE_PERM_OK = int(ver.split(".")[0]) >= 20
        except Exception:  # noqa: BLE001
            _NODE_PERM_OK = False
    return _NODE_PERM_OK


def _node_perm(root, skill=False):
    if not _node_perm_supported():
        return []
    args = ["--permission", "--allow-fs-read=" + root, "--allow-fs-write=" + root]
    if skill:
        args.append("--allow-child-process")
    return args

# 子进程环境变量里这些字样的一律抹掉，免得模型能读到 API Key 之类的机密
_SECRET_ENV = ("KEY", "TOKEN", "SECRET", "PASSWORD", "PASSWD", "CREDENTIAL", "AUTH")

RUN_TIMEOUT = 20         # 默认超时秒数
RUN_MAX_TIMEOUT = 60     # 允许的最大超时
RUN_OUTPUT_LIMIT = 4000  # 输出字符上限
RUN_OUT_BYTES = 256 * 1024  # 子进程输出字节硬上限，超了就杀进程，免得 print 洪水吃爆主进程内存


def _decode_line(raw: bytes) -> str:
    encodings = ["utf-8"]
    if os.name == "nt":
        encodings.append("mbcs")   # Windows 上是当前 ANSI 代码页，中文系统即 GBK
    encodings.append(locale.getpreferredencoding(False))
    for enc in dict.fromkeys(encodings):
        try:
            return raw.decode(enc)
        except (UnicodeDecodeError, LookupError):
            pass
    return raw.decode("utf-8", "replace")


def _decode(raw: bytes) -> str:
    """子进程输出可能是 utf-8，也可能是 Windows 本地编码（GBK），逐行试，
    这样一行解不开也不会把整段输出都带成乱码。"""
    text = "\n".join(_decode_line(line) for line in raw.split(b"\n"))
    return text.replace("\r\n", "\n")   # 统一换行符，免得 \r\n 和 \n 混着进上下文


def _kill_tree(proc):
    """把子进程连同它拉起的整棵进程树一起干掉"""
    if os.name == "nt":
        subprocess.run(["taskkill", "/F", "/T", "/PID", str(proc.pid)],
                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    else:
        try:
            proc.kill()
        except OSError:
            pass


def _is_skill_script(full_path):
    """是不是装在 workspace/skills/ 下的技能脚本（技能是管理员装的、按信任代码处理）"""
    try:
        rel = os.path.relpath(os.path.realpath(full_path), os.path.realpath(sandbox.WORKSPACE))
    except ValueError:
        return False
    return rel.replace(os.sep, "/").startswith("skills/")


def _exec(cmd: list, timeout: int, stdin: str = "", skill_script: bool = False):
    """在 workspace 目录下执行命令，返回 (退出码, 输出)，超时连子进程一起杀。

    输出是边读边数的，累计超过 RUN_OUT_BYTES 就杀进程——否则 while True: print(...)
    在超时之前就能把主进程内存吃爆。cwd 固定 workspace。
    """
    env = {
        k: v for k, v in os.environ.items()
        if not any(word in k.upper() for word in _SECRET_ENV)
    }
    env["PYTHONIOENCODING"] = "utf-8"   # 让 python 子进程输出 utf-8，免得中文乱码
    env["PYTHONUTF8"] = "1"
    if skill_script:
        # 技能脚本允许起子进程（pptx 转换/字体处理那套要靠它）。
        # 技能由管理员在后台从仓库安装并明确启用，按「受信任代码」处理；
        # 普通 workspace 脚本仍然禁 subprocess。
        env["DSH_SKILL_SCRIPT"] = "1"
    root = sandbox.WORKSPACE if skill_script else sandbox.user_workspace()
    proc = subprocess.Popen(
        cmd,
        cwd=root,
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        env=env,
        creationflags=subprocess.CREATE_NEW_PROCESS_GROUP if os.name == "nt" else 0,
    )
    jobs_mod.register_process(proc, _kill_tree)
    box = {"data": b"", "overflow": False}

    def feed():
        try:
            if stdin:
                proc.stdin.write(stdin.encode("utf-8"))
            proc.stdin.close()
        except (BrokenPipeError, OSError, ValueError):
            pass

    def read():
        data = bytearray()
        while True:
            buf = proc.stdout.read(65536)
            if not buf:
                break
            data += buf
            if len(data) >= RUN_OUT_BYTES:   # 读够了就打住，别把整台机器喂给一行 print
                box["overflow"] = True
                break
        box["data"] = bytes(data)

    threading.Thread(target=feed, daemon=True).start()
    t_read = threading.Thread(target=read, daemon=True)
    t_read.start()
    try:
        code = proc.wait(timeout=timeout)
    except subprocess.TimeoutExpired:
        _kill_tree(proc)
        t_read.join(1.0)
        return None, f"运行超时（{timeout} 秒），进程已终止。\n{_shorten(_decode(box['data']))}"

    t_read.join(1.0)
    if box["overflow"]:
        _kill_tree(proc)
        return code, _shorten(_decode(box["data"])) + \
            f"\n…（输出超过 {RUN_OUT_BYTES // 1024}KB，进程已被终止）"
    return code, _decode(box["data"])


def _shorten(text: str) -> str:
    text = text.strip()
    if not text:
        return "（无输出）"
    if len(text) > RUN_OUTPUT_LIMIT:
        return text[:RUN_OUTPUT_LIMIT] + f"\n…（输出过长已截断，共 {len(text)} 字符）"
    return text


def _c_compiler(ext: str) -> str:
    """C++ 用 CXX（g++），C 用同目录的 gcc；CXX 只有名字没路径时就直接用名字"""
    if ext != ".c":
        return CXX
    name = "gcc.exe" if os.name == "nt" else "gcc"
    folder = os.path.dirname(CXX)
    return os.path.join(folder, name) if folder else name


def _left(deadline: float) -> int:
    """算编译+运行共用一个总超时后，这一步还剩几秒"""
    return max(1, int(round(deadline - time.monotonic())))


def _run_c(full: str, ext: str, args: list, stdin: str, timeout: int) -> str:
    """C/C++ 先编译成临时可执行文件再运行，源文件留在 workspace 里不动。

    编译和运行共用一个总超时；源码先复制进隔离临时目录再编译，这样即便有
    #include "..." 也拉不到 workspace 里别的文件（_codescan 也会先拦掉这种写法）。
    """
    deadline = time.monotonic() + timeout
    with tempfile.TemporaryDirectory() as outdir:
        exe = os.path.join(outdir, "main.exe" if os.name == "nt" else "main")
        src = os.path.join(outdir, "main" + ext)
        shutil.copyfile(full, src)
        # -static 把 libstdc++ 静态链进去，否则运行时还得能找到编译器目录下的 dll
        cmd = [_c_compiler(ext), src, "-static", "-o", exe]
        if ext != ".c":
            cmd.insert(2, "-std=c++11")   # 这台机器的 g++ 4.9.2 默认还是 C++98，得手动指
        code, log = _exec(cmd, _left(deadline))
        if code is None:
            return log
        if code != 0:
            return f"编译失败（退出码 {code}），先改代码：\n{_shorten(log)}"
        code, log = _exec([exe] + args, _left(deadline), stdin)
    return log if code is None else f"编译通过，退出码 {code}\n{_shorten(log)}"


_ABS_ARG = re.compile(r"^(?:[A-Za-z]:[\\/]|\\\\|/)")


def _unsafe_arg(args: list) -> str:
    """命令行参数会被原样喂给程序，不能让模型拿它当「绕过路径检查的第二通道」"""
    for a in args:
        segs = a.replace("\\", "/").split("/")
        if _ABS_ARG.match(a) or ".." in segs:
            return (
                f"安全拦截：参数 {a!r} 看着是绝对路径或带 .. 的越界路径。"
                f"命令行参数只能传普通值（数字、短字符串之类），不能用来指 workspace 以外的文件。"
            )
    return None


def run_code(path: str, args=None, stdin: str = "", timeout: int = RUN_TIMEOUT,
             background: bool = False, network=None) -> str:
    """编译运行 workspace 内的代码文件；background=True 时交给 job 后台跑。"""
    if background:
        return jobs_mod.start_job(
            f"run_code {path}",
            lambda: _run_code_sync(path, args, stdin, timeout, network),
            kind="run_code",
        )
    return _run_code_sync(path, args, stdin, timeout, network)


def _format_isolated(result, ext, timeout):
    """把隔离执行结果排成和旧宿主执行一致的模型可读文本。"""
    out = _shorten(result.output)
    if result.timed_out:
        return f"运行超时（{timeout} 秒），进程已终止。\n{out}"
    if result.cancelled:
        return f"取消请求已发出，任务正在终止（以最终状态为准）。\n{out}"
    if result.output_limited:
        out += f"\n…（输出超过 {RUN_OUT_BYTES // 1024}KB，进程已被终止）"
    if result.warnings:
        out += "\n…（" + "；".join(result.warnings) + "）"
    if result.compile_failed:
        return f"编译失败（退出码 {result.exit_code}），先改代码：\n{out}"
    if ext in (".cc", ".cpp", ".cxx", ".c", ".java"):
        return f"编译通过，退出码 {result.exit_code}\n{out}"
    return f"退出码 {result.exit_code}\n{out}"


def _run_isolated(path, ext, args, stdin, timeout, skill, network=False):
    """显式隔离开启后的唯一执行分支：任何语言都不回退宿主。"""
    language = execution.LANGUAGE_BY_EXT.get(ext)
    if not language:
        return (
            f"错误：不支持运行 {ext or '无扩展名'} 文件，"
            "目前只支持 .py / .js / .java / .cpp / .c"
        )
    spec = execution.TaskSpec(
        owner=sandbox.current_owner(),
        language=language,
        path=path,
        args=tuple(args),
        stdin=stdin or "",
        timeout=timeout,
        skill_script=bool(skill),
        network=network,
        on_start=jobs_mod.register_process,
        is_cancelled=jobs_mod.is_cancelled,
        label=str(path),
    )
    try:
        result = execution.run_task(spec)
    except execution.ExecutionDenied as exc:
        return f"安全拦截：{exc}"
    except execution.ExecutionUnavailable as exc:
        return f"错误：隔离执行环境不可用，已拒绝回退宿主执行：{exc}"
    except execution.ExecutionBusy as exc:
        return f"执行繁忙：{exc}"
    return _format_isolated(result, ext, timeout)


def _run_code_sync(path: str, args=None, stdin: str = "", timeout: int = RUN_TIMEOUT,
                   network=None) -> str:
    """编译运行 workspace 内的代码文件并返回输出，支持 .py / .js / .java / .cpp / .c"""
    isolated = execution.isolation_enabled()
    if isolated:
        # 策略必须在任何 safe_path 之前实时查库；缺身份 / 被禁用一律拒绝。
        try:
            execution.authorize_owner(sandbox.current_owner())
        except execution.ExecutionDenied as exc:
            return f"安全拦截：{exc}"
    full = safe_path(path)
    if not os.path.isfile(full):
        return f"错误：文件不存在 {path}"

    if isinstance(args, str):       # 模型有时会把 args 传成一个字符串
        args = [args]
    args = [str(a) for a in (args or [])]
    bad = _unsafe_arg(args)
    if bad:
        return bad
    try:
        timeout = max(1, min(int(timeout), RUN_MAX_TIMEOUT))
    except (TypeError, ValueError):
        timeout = RUN_TIMEOUT

    ext = os.path.splitext(full)[1].lower()

    # 非 Python 的几种语言跑起来就是原生进程，拦不住运行时行为，
    # 只能先静态审一遍源码，有危险调用直接不给跑
    skill = _is_skill_script(full)
    network_request = False
    if isolated:
        language = execution.LANGUAGE_BY_EXT.get(ext)
        if language:
            try:
                network_request = execution.effective_network(
                    full, language, skill, network)
            except execution.ExecutionDenied as exc:
                return f"安全拦截：{exc}"
    # 技能脚本是管理员安装并明确启用的信任代码；普通 workspace 脚本仍走静态扫描。
    if not skill:
        blocked = _codescan.check(full, ext, network=network_request)
        if blocked:
            return blocked

    # 显式部署开关打开后，所有编译 / 执行都走隔离运行器；缺任何条件都 fail closed。
    if isolated:
        return _run_isolated(path, ext, args, stdin, timeout, skill, network_request)

    root = sandbox.WORKSPACE if skill else sandbox.user_workspace()
    if ext == ".py":
        code, out = _exec(
            [sys.executable, _PY_GUARD, root, full] + args, timeout, stdin,
            skill_script=skill,
        )
        return out if code is None else f"退出码 {code}\n{_shorten(out)}"

    if ext in _RUNNERS:
        perm = _node_perm(root, skill=skill) if ext in (".js", ".mjs", ".cjs") else []
        code, out = _exec(_RUNNERS[ext] + perm + [full] + args, timeout, stdin,
                          skill_script=skill)
        return out if code is None else f"退出码 {code}\n{_shorten(out)}"

    if ext in (".cpp", ".cc", ".cxx", ".c"):
        return _run_c(full, ext, args, stdin, timeout)

    if ext == ".java":
        deadline = time.monotonic() + timeout
        with tempfile.TemporaryDirectory() as outdir:
            # 源码先复制进隔离目录；-implicit:none + -sourcepath 指向该目录，
            # 挡住 javac 顺手把同目录 Helper.java 一起编译并执行静态初始化块的坑
            src = os.path.join(outdir, os.path.basename(full))
            shutil.copyfile(full, src)
            code, log = _exec(["javac", "-encoding", "UTF-8", "-implicit:none",
                               "-sourcepath", outdir, "-d", outdir, src], _left(deadline))
            if code is None:
                return log
            if code != 0:
                return f"编译失败（退出码 {code}），先改代码：\n{_shorten(log)}"
            with open(src, "r", encoding="utf-8", errors="replace") as f:
                m = re.search(r"class\s+(\w+)", f.read())
            cls = m.group(1) if m else os.path.splitext(os.path.basename(src))[0]
            code, log = _exec(["java", "-Dfile.encoding=UTF-8",
                               "-Dstdout.encoding=UTF-8", "-Dstderr.encoding=UTF-8",
                               "-cp", outdir, cls] + args, _left(deadline), stdin)
        return log if code is None else f"编译通过，退出码 {code}\n{_shorten(log)}"

    return f"错误：不支持运行 {ext or '无扩展名'} 文件，目前只支持 .py / .js / .java / .cpp / .c"
