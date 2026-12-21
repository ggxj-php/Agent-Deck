"""Git 结构化协议的纯函数层：只做参数校验、固定 argv 与干净 env 的构造。

任务 3 的执行侧（临时仓库、隔离服务、工具注册）不在本模块：这里没有进程
执行、没有真实文件 I/O，也不读取任何客户端配置。调用方应在 env -i 后用
``git_env()`` 设置环境、固定 cwd=/work 执行 ``build_argv()``。

所有不合规输入统一抛 ``GitProtocolError``；唯一的模型 schema 是 ``SPEC``。
"""
import dataclasses
import re

GIT_BINARY = "/usr/bin/git"
WORKDIR = "/work"
MAIN_BRANCH = "main"
MAX_LOG_COMMITS = 20
MAX_MESSAGE_LEN = 4096

_PROJECT_MAX_BYTES = 1024
_COMPONENT_MAX_BYTES = 255
_URL_MAX = 2048
_HOSTS = ("github.com", "gitee.com")
_RESERVED_TOP = ("users", "browser", "skills")

ACTIONS = (
    "init",
    "status",
    "diff",
    "log",
    "branch",
    "switch",
    "add",
    "commit",
    "clone",
    "remote",
    "pull",
    "push",
    "restore",
)

# 这 4 种动作只提供参数契约；执行必须交独立审批入口，build_argv 一律拒绝。
APPROVAL_ACTIONS = frozenset({"remote", "pull", "push", "restore"})

# 每个 action 允许出现的可选参数；其余键一律拒绝（不接受自定义参数 / 配置）。
_ACTION_KEYS = {
    "init": (),
    "status": (),
    "diff": (),
    "log": (),
    "branch": ("branch",),
    "switch": ("branch",),
    "add": ("files",),
    "commit": ("message",),
    "clone": ("url", "branch"),
    "remote": ("url",),
    "pull": ("branch",),
    "push": ("branch",),
    "restore": ("files",),
}

_BRANCH_PART = re.compile(r"^[A-Za-z0-9._-]+$")
_URL_PART = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*$")


class GitProtocolError(ValueError):
    """Git 请求不合规：在构造 argv / 交给执行层之前拒绝。"""


@dataclasses.dataclass(frozen=True)
class GitRequest:
    """校验通过的结构化请求；path 只给受信存储层，不进入命令行。"""

    action: str
    path: str
    url: "str | None" = None
    branch: "str | None" = None
    files: "tuple[str, ...]" = ()
    message: "str | None" = None


SPEC = {
    "type": "function",
    "function": {
        "name": "git",
        "description": (
            "在公开 Git 项目里做本地版本控制：init（main）、status、diff、log、"
            "branch、switch、add、commit，以及需审批的 remote、pull、push、restore；"
            "clone 仅公开 HTTPS（github.com / gitee.com）。remote 绑定同源公开仓库"
            "并要求 ...repo.git；pull / push 只用审批绑定的 origin 和指定 branch；"
            "restore 恢复到 HEAD。remote / pull / push / restore 属于审批动作："
            "审批通过后需再次调用；push 仅管理员；模型不得代批。本工具只构造参数，"
            "不直出这些命令。"
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "action": {
                    "type": "string",
                    "enum": list(ACTIONS),
                    "description": "固定操作。不支持的命令一律拒绝，不做透传。",
                },
                "path": {
                    "type": "string",
                    "description": "相对工作区的项目路径；不能是根目录、穿越路径或保留目录。",
                },
                "url": {
                    "type": "string",
                    "description": "clone：公开 HTTPS 仓库；remote：必须给仓库地址，缺 .git 会规范化；pull / push / restore 不接收 url。",
                },
                "branch": {
                    "type": "string",
                    "description": "switch、pull、push 必填；branch 创建、clone 可选。只接受 Git 安全子集，远端操作只用审批绑定的 origin。",
                },
                "files": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "add、restore 必填的显式文件列表；restore 恢复到 HEAD；按字面处理，保留中文和空格。",
                },
                "message": {
                    "type": "string",
                    "description": "commit 必填的提交消息（纯文本，不做选项解析）。",
                },
            },
            "required": ["action", "path"],
            "additionalProperties": False,
        },
    },
}
# 唯一 SPEC：注册层只应看到这一条，工具名 git。
SPECS = [SPEC]


# ---------------------------------------------------------------- 基础校验

def _reject(message):
    raise GitProtocolError(message)


def _has_control(text, allow_newline_tab=False):
    for char in text:
        if allow_newline_tab and char in ("\n", "\t"):
            continue
        code = ord(char)
        if code < 0x20 or code == 0x7F or 0x80 <= code <= 0x9F:
            return True
    return False


def _validate_project_path(path):
    """项目 path 是受信存储层用的元数据：必须是相对、干净、非根、非保留目录。"""
    if not isinstance(path, str):
        _reject("path 必须是字符串")
    if not path or path != path.strip():
        _reject("path 不能为空或带首尾空白")
    if "\\" in path or ":" in path or "~" in path:
        _reject("path 含备用分隔符 / 盘符 / 家目录写法")
    if _has_control(path):
        _reject("path 含控制字符")
    if path.startswith("/"):
        _reject("path 必须是相对路径")
    parts = path.split("/")
    for part in parts:
        if part in ("", ".", ".."):
            _reject("path 含空目录 / . / .. 段")
        if part != part.strip():
            _reject("path 目录段不能带首尾空白")
        if part.startswith("-"):
            _reject("path 目录段不能以 - 开头")
        if part.casefold() == ".git":
            _reject("path 不能指向 Git 元数据目录")
        if len(part.encode("utf-8")) > _COMPONENT_MAX_BYTES:
            _reject("path 目录段过长")
    if parts[0].casefold() in _RESERVED_TOP:
        _reject("path 不能占用保留顶层目录")
    if len(path.encode("utf-8")) > _PROJECT_MAX_BYTES:
        _reject("path 过长")


def _validate_file_path(name):
    """add 的显式文件名：相对路径，按字面处理，保留中文和空格。"""
    if not isinstance(name, str):
        _reject("files 里的每个元素必须是字符串")
    if not name or name != name.strip():
        _reject("文件名不能为空或带首尾空白")
    if "\\" in name or ":" in name or "~" in name:
        _reject("文件名含备用分隔符 / 盘符 / 家目录写法")
    if _has_control(name):
        _reject("文件名含控制字符")
    if name.startswith("/"):
        _reject("文件名必须是相对路径")
    parts = name.split("/")
    for part in parts:
        if part in ("", ".", ".."):
            _reject("文件名含空目录 / . / .. 段")
        if part != part.strip():
            _reject("文件名目录段不能带首尾空白")
        if part.startswith("-"):
            _reject("文件名不能以 - 开头")
        if part.casefold() == ".git":
            _reject("文件名不能指向 Git 元数据目录")
        if len(part.encode("utf-8")) > _COMPONENT_MAX_BYTES:
            _reject("文件名目录段过长")
    if len(name.encode("utf-8")) > _PROJECT_MAX_BYTES:
        _reject("文件名过长")


def _normalize_files(files):
    if not isinstance(files, (list, tuple)):
        _reject("files 必须是显式的文件列表")
    if not files:
        _reject("add 必须显式给出至少一个文件")
    names = []
    for name in files:
        _validate_file_path(name)
        names.append(name)
    return tuple(names)


def _validate_message(message):
    if not isinstance(message, str):
        _reject("message 必须是字符串")
    if not message or not message.strip():
        _reject("commit 的 message 必填且不能是空白")
    if len(message) > MAX_MESSAGE_LEN:
        _reject("message 过长")
    if _has_control(message, allow_newline_tab=True):
        _reject("message 含控制字符（只允许换行和制表符）")


def _validate_branch(branch):
    """Git 安全子集：ASCII 分支名，禁止穿越、@、HEAD、full-ref 与 .lock 结尾。"""
    if not isinstance(branch, str):
        _reject("branch 必须是字符串")
    if not branch or branch != branch.strip():
        _reject("branch 不能为空或带首尾空白")
    if len(branch.encode("utf-8")) > _COMPONENT_MAX_BYTES:
        _reject("branch 过长")
    if _has_control(branch):
        _reject("branch 含控制字符")
    lowered = branch.casefold()
    if lowered == "head" or lowered.startswith("refs/"):
        _reject("branch 不能是 HEAD 或 full ref")
    if ".." in branch or "@" in branch:
        _reject("branch 不能含 .. 或 @")
    if branch.startswith(("/", ".", "-")) or branch.endswith("/"):
        _reject("branch 不能以 / . - 开头或以 / 结尾")
    for part in branch.split("/"):
        if part in ("", ".", ".."):
            _reject("branch 含空段 / . / ..")
        if not _BRANCH_PART.fullmatch(part):
            _reject("branch 只允许字母、数字、. _ - /")
        if part.startswith((".", "-")):
            _reject("branch 目录段不能以 . 或 - 开头")
        if part.endswith(".") or part.endswith(".lock"):
            _reject("branch 目录段不能以 . 或 .lock 结尾")


def _validate_url(url):
    """只接受公开 HTTPS 的 github.com / gitee.com 仓库，拒绝一切歧义写法。"""
    if not isinstance(url, str):
        _reject("url 必须是字符串")
    if not url or url != url.strip():
        _reject("url 不能为空或带首尾空白")
    if len(url) > _URL_MAX or _has_control(url):
        _reject("url 过长或含控制字符")
    if not url.startswith("https://"):
        _reject("url 必须是 https://")
    for token in ("\\", "%", "?", "#", "@"):
        if token in url:
            _reject("url 含备用分隔符 / 编码 / query / fragment / 凭据")
    rest = url[len("https://"):]
    parts = rest.split("/")
    if len(parts) != 3:
        _reject("url 必须是 host/owner/repo 三段")
    host, owner, repo = parts
    if host not in _HOSTS:
        _reject("url 只允许 github.com 或 gitee.com")
    if repo.endswith(".git"):
        repo = repo[:-4]
    if not owner or not repo:
        _reject("url 的 owner / repo 不能为空")
    for part in (owner, repo):
        if len(part.encode("utf-8")) > _COMPONENT_MAX_BYTES:
            _reject("url owner / repo 过长")
        if part.startswith((".", "-")) or part.endswith("."):
            _reject("url owner / repo 不能以 . 或 - 开头、不能以 . 结尾")
        if ".." in part:
            _reject("url 含 ..")
        if not _URL_PART.fullmatch(part):
            _reject("url owner / repo 只允许字母、数字、. _ -")
    if repo.endswith(".git"):
        _reject("url 不能有多层 .git 后缀")


def _validate_remote_url(url):
    """remote 只绑定公开 HTTPS 的 github / gitee 仓库，统一规范成 ...repo.git。"""
    _validate_url(url)
    if not url.endswith(".git"):
        return url + ".git"
    return url


# ---------------------------------------------------------------- 请求构造

def parse_request(action, path, *, url=None, branch=None, files=None, message=None):
    """把模型给的结构化参数校验后变成 frozen ``GitRequest``。"""
    if not isinstance(action, str) or action not in _ACTION_KEYS:
        _reject("不支持的 action：%r" % (action,))
    if not isinstance(path, str):
        _reject("path 必须是字符串")
    _validate_project_path(path)

    supplied = {"url": url, "branch": branch, "files": files, "message": message}
    allowed = _ACTION_KEYS[action]
    for key, value in supplied.items():
        if value is not None and key not in allowed:
            _reject("%s 不接受参数 %s" % (action, key))

    normalized_files = ()
    if action == "switch":
        if branch is None:
            _reject("switch 必须给定 branch")
        _validate_branch(branch)
    elif action == "branch":
        if branch is not None:
            _validate_branch(branch)
    elif action in ("add", "restore"):
        if files is None:
            _reject("%s 必须显式给出 files" % action)
        normalized_files = _normalize_files(files)
    elif action == "commit":
        if message is None:
            _reject("commit 必须给定 message")
        _validate_message(message)
    elif action == "clone":
        if url is None:
            _reject("clone 必须给定 url")
        _validate_url(url)
        if branch is not None:
            _validate_branch(branch)
    elif action == "remote":
        if url is None:
            _reject("remote 必须给定 url")
        url = _validate_remote_url(url)
    elif action in ("pull", "push"):
        if branch is None:
            _reject("%s 必须给定 branch" % action)
        _validate_branch(branch)

    return GitRequest(
        action=action,
        path=path,
        url=url,
        branch=branch,
        files=normalized_files,
        message=message,
    )


def _validate_request(req):
    """build_argv 的防御性复核：即使有人伪造 GitRequest，也不能拼出危险命令。"""
    if not isinstance(req, GitRequest):
        _reject("build_argv 只接受 GitRequest")
    action = req.action
    if not isinstance(action, str) or action not in _ACTION_KEYS:
        _reject("不支持的 action：%r" % (action,))
    _validate_project_path(req.path)
    allowed = _ACTION_KEYS[action]

    # 不接收的参数必须为空；add / restore 的 files 走同一套校验。
    if req.url is not None and "url" not in allowed:
        _reject("%s 不接受 url" % action)
    if req.branch is not None and "branch" not in allowed:
        _reject("%s 不接受 branch" % action)
    if req.message is not None and "message" not in allowed:
        _reject("%s 不接受 message" % action)
    if action in ("add", "restore"):
        if not isinstance(req.files, tuple) or not req.files:
            _reject("%s 必须是显式 files 元组" % action)
        for name in req.files:
            _validate_file_path(name)
    elif req.files != ():
        _reject("%s 不接受 files" % action)

    if action == "switch":
        if req.branch is None:
            _reject("switch 必须给定 branch")
        _validate_branch(req.branch)
    elif action == "branch":
        if req.branch is not None:
            _validate_branch(req.branch)
    elif action == "commit":
        if req.message is None:
            _reject("commit 必须给定 message")
        _validate_message(req.message)
    elif action == "clone":
        if req.url is None:
            _reject("clone 必须给定 url")
        _validate_url(req.url)
        if req.branch is not None:
            _validate_branch(req.branch)
    elif action == "remote":
        if req.url is None:
            _reject("remote 必须给定 url")
        _validate_remote_url(req.url)
    elif action in ("pull", "push"):
        if req.branch is None:
            _reject("%s 必须给定 branch" % action)
        _validate_branch(req.branch)


def build_argv(req):
    """固定 /usr/bin/git 的命令行；cwd 由执行层固定为 /work，不接受额外参数。"""
    _validate_request(req)
    if req.action in APPROVAL_ACTIONS:
        # 远程写与恢复动作必须交独立审批入口；纯函数层只给参数契约。
        _reject("%s 必须经独立审批入口，build_argv 不直出命令" % req.action)
    argv = [GIT_BINARY, "--no-pager", "--literal-pathspecs"]
    action = req.action

    if action == "init":
        argv += ["init", "--initial-branch=" + MAIN_BRANCH, "--template="]
    elif action == "status":
        argv += ["status", "--porcelain=v1", "-z", "--branch"]
    elif action == "diff":
        argv += ["diff", "--no-ext-diff", "--no-textconv", "--no-color"]
    elif action == "log":
        argv += [
            "log",
            "--max-count=%d" % MAX_LOG_COMMITS,
            "--no-decorate",
            "--no-color",
            "--no-ext-diff",
            "--no-textconv",
        ]
    elif action == "branch":
        if req.branch is None:
            argv += ["branch", "--list", "--no-color"]
        else:
            argv += ["branch", "--no-color", req.branch]
    elif action == "switch":
        argv += ["switch", "--no-guess", req.branch]
    elif action == "add":
        argv += ["add", "--"]
        argv.extend(req.files)
    elif action == "commit":
        argv += [
            "commit",
            "--no-gpg-sign",
            "--no-verify",
            "--message=" + req.message,
        ]
    elif action == "clone":
        argv += [
            "clone",
            "--depth=1",
            "--no-local",
            "--no-recurse-submodules",
            "--template=",
        ]
        if req.branch is not None:
            argv += ["--branch", req.branch]
        # 显式 "." 目标：否则 git 会按仓库名派生出 /work/repo，不落在 cwd=/work。
        argv += ["--", req.url, "."]
    return argv


# ---------------------------------------------------------------- 干净环境

# 全部由服务端固定；客户端 / 模型不能追加任何一条配置。
_FIXED_CONFIG = (
    ("core.hooksPath", "/dev/null"),
    ("core.fsmonitor", "false"),
    ("core.pager", "cat"),
    ("core.editor", "true"),
    ("core.attributesFile", "/dev/null"),
    ("core.excludesFile", "/dev/null"),
    ("credential.helper", ""),
    ("diff.external", ""),
    ("protocol.allow", "never"),
    ("protocol.https.allow", "always"),
    ("http.followRedirects", "false"),
    ("submodule.recurse", "false"),
    ("fetch.recurseSubmodules", "false"),
    ("init.templateDir", ""),
    ("commit.gpgsign", "false"),
    ("tag.gpgsign", "false"),
    ("gc.auto", "0"),
    ("maintenance.auto", "false"),
)


def git_env():
    """供执行层在 ``env -i`` 后设置的完整环境；不继承宿主任何变量。"""
    env = {
        "PATH": "/usr/bin:/bin",
        "LC_ALL": "C",
        "HOME": "/nonexistent",
        "XDG_CONFIG_HOME": "/nonexistent",
        # /work/.git/tmp 在 init 时尚不存在；用沙箱私有的 /tmp。
        "TMPDIR": "/tmp",
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_CONFIG_SYSTEM": "/dev/null",
        "GIT_CONFIG_GLOBAL": "/dev/null",
        "GIT_CEILING_DIRECTORIES": "/work",
        "GIT_DISCOVERY_ACROSS_FILESYSTEM": "0",
        "GIT_TERMINAL_PROMPT": "0",
        "GIT_ASKPASS": "/bin/false",
        "SSH_ASKPASS": "/bin/false",
        "GIT_SSH_COMMAND": "/bin/false",
        "GIT_ALLOW_PROTOCOL": "https",
        "GIT_PROTOCOL_FROM_USER": "0",
        "GIT_PAGER": "cat",
        "PAGER": "cat",
        "GIT_EDITOR": "true",
        "GIT_SEQUENCE_EDITOR": "true",
        "GIT_MERGE_AUTOEDIT": "no",
        "GIT_ATTR_NOSYSTEM": "1",
        "GIT_OPTIONAL_LOCKS": "0",
        "GIT_AUTHOR_NAME": "taffy",
        "GIT_AUTHOR_EMAIL": "taffy@localhost",
        "GIT_COMMITTER_NAME": "taffy",
        "GIT_COMMITTER_EMAIL": "taffy@localhost",
    }
    env["GIT_CONFIG_COUNT"] = str(len(_FIXED_CONFIG))
    for index, (key, value) in enumerate(_FIXED_CONFIG):
        env["GIT_CONFIG_KEY_%d" % index] = key
        env["GIT_CONFIG_VALUE_%d" % index] = value
    return env
