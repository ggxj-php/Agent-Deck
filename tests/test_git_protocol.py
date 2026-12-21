"""任务 3 Git 协议纯函数层的契约测试：由主会话代跑
``pytest -q tests/test_git_protocol.py``。

只覆盖 ``deck/git_protocol.py`` 这个独立纯函数层：不启动进程、不做真实文件 I/O、
不在 ``deck/tools/__init__.py`` 注册、不碰临时仓库执行（那些是后续任务）。

本文件验收的接口约定（实现必须满足；测试先于实现）::

    GIT_BINARY == "/usr/bin/git"
    WORKDIR == "/work"                  # 外层统一 cwd，本模块不返回 cwd
    MAIN_BRANCH == "main"               # init 固定主干名
    MAX_LOG_COMMITS: int                # log 固定条数上限，1..50
    MAX_MESSAGE_LEN == 4096

    SPEC: dict                          # deck/tools/files.py 单条格式，name="git"
    SPECS: list[dict]                   # 恰好是 [SPEC]，后续注册一次

    parse_request(action, path, *, url=None, branch=None, files=None,
                  message=None) -> GitRequest
    build_argv(req: GitRequest) -> list[str]
    git_env() -> dict[str, str]

    GitRequest: frozen dataclass，字段 action/path/url/branch/files/message
    GitProtocolError(ValueError): 所有校验失败统一抛出

固定口径：
- argv 一律 ``["/usr/bin/git", "--no-pager", "--literal-pathspecs", ...]``；
  服务端固定 cwd=/work，用户提供的项目 path 只是受信存储层用的元数据，不进 argv。
- 参数严格按 action 白名单：init(main) / status / diff / log(限条数) /
  branch(无参列出、有名创建) / switch(禁强制与远程猜测) / add(必须 files) /
  commit(固定匿名本地身份、不签名、消息必填) / clone(仅公开 HTTPS
  github.com / gitee.com) / remote(必须 url，规范化成 ...repo.git) /
  pull、push(必须 branch 且不能传 url，只用审批绑定的 origin) /
  restore(必须显式 files，与 add 同校验，恢复到 HEAD)。拒绝多余键、绝对路径、
  穿越、控制字符、反斜杠、保留顶层 users/browser/skills、.git 大小写变体、
  空根项目、选项注入。
- 文件名保留中文和空格；路径按字面处理（全局 --literal-pathspecs），不做 glob。
- env 完全由服务端常量构造，不继承宿主环境；不接收模型/客户端配置；固定
  禁系统与 global config、hooks、pager、editor、credential helper、交互、
  fsmonitor、外部 diff/textconv、外部协议、子模块、模板、签名、重定向。
- clone 只接受公开 HTTPS 仓库，禁凭据、端口、query/fragment、百分号等歧义编码、
  重定向、递归、非 HTTPS；目标固定为 cwd=/work 本身（argv 末尾必须显式 "."，
  否则 git 会按仓库名派生 /work/repo）。
- 审批动作 remote / pull / push / restore 只提供参数契约，build_argv 对这 4 种
  一律抛 GitProtocolError，统一交独立审批入口；审批通过后需再次调用，
  push 仅管理员，模型不得代批。其余 9 种动作的既有契约保持不变。

本文件不访问网络、不执行 git、不写用户文件。
"""
import ast
import dataclasses
import json

import pytest

from deck import git_protocol
from deck.git_protocol import (
    GitProtocolError,
    GitRequest,
    build_argv,
    git_env,
    parse_request,
)

GIT = "/usr/bin/git"
GLOBAL_PREFIX = (GIT, "--no-pager", "--literal-pathspecs")
ACTIONS = {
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
}
URL = "https://github.com/owner/repo"


# ---------------------------------------------------------------- 小工具

def parse(action, path="proj", **kwargs):
    return parse_request(action, path, **kwargs)


def argv(action, path="proj", **kwargs):
    return build_argv(parse(action, path, **kwargs))


def rejected(action, path="proj", **kwargs):
    """断言 parse_request 拒绝，返回异常对象方便检查是 GitProtocolError。"""
    with pytest.raises(GitProtocolError):
        parse_request(action, path, **kwargs)


def config_pairs(env):
    """把 GIT_CONFIG_COUNT / GIT_CONFIG_KEY_n / GIT_CONFIG_VALUE_n 还原成 dict。"""
    count = int(env["GIT_CONFIG_COUNT"])
    pairs = {}
    for index in range(count):
        key = env["GIT_CONFIG_KEY_%d" % index]
        value = env["GIT_CONFIG_VALUE_%d" % index]
        assert key not in pairs, "git 配置键重复：%s" % key
        pairs[key] = value
    return pairs


# ---------------------------------------------------------------- 唯一 schema

def test_spec_is_the_single_git_tool_schema():
    spec = git_protocol.SPEC
    assert isinstance(spec, dict)
    # 必须是严格 JSON（能原样给模型使用）
    assert json.loads(json.dumps(spec)) == spec
    assert spec["type"] == "function"
    fn = spec["function"]
    assert fn["name"] == "git"
    assert isinstance(fn.get("description"), str) and fn["description"].strip()
    # 审批动作的边界必须写进给模型看的说明里。
    description = fn["description"]
    for keyword in ("审批", "管理员", "模型"):
        assert keyword in description, "工具描述缺少 %r 说明" % keyword

    params = fn["parameters"]
    assert params["type"] == "object"
    props = params["properties"]
    assert set(props) == {"action", "path", "url", "branch", "files", "message"}
    assert set(params["required"]) == {"action", "path"}
    assert params.get("additionalProperties") is False

    assert props["action"]["type"] == "string"
    assert set(props["action"]["enum"]) == ACTIONS
    assert props["path"]["type"] == "string"
    for optional in ("url", "branch", "message"):
        assert props[optional]["type"] == "string"
    assert props["files"]["type"] == "array"
    assert props["files"]["items"]["type"] == "string"

    # 唯一 SPEC：注册层只能看见这一条
    assert git_protocol.SPECS == [spec]
    assert git_protocol.SPECS[0] is spec


def test_fixed_constants():
    assert git_protocol.GIT_BINARY == GIT
    assert git_protocol.WORKDIR == "/work"
    assert git_protocol.MAIN_BRANCH == "main"
    assert git_protocol.MAX_MESSAGE_LEN == 4096
    assert isinstance(git_protocol.MAX_LOG_COMMITS, int)
    assert 1 <= git_protocol.MAX_LOG_COMMITS <= 50


# ---------------------------------------------------------------- GitRequest

def test_git_request_is_frozen_and_normalized():
    req = parse("status", "proj")
    assert isinstance(req, GitRequest)
    assert dataclasses.is_dataclass(req)
    assert [f.name for f in dataclasses.fields(req)] == [
        "action",
        "path",
        "url",
        "branch",
        "files",
        "message",
    ]
    assert (req.action, req.path) == ("status", "proj")
    assert req.url is None and req.branch is None and req.message is None
    assert req.files == () and isinstance(req.files, tuple)

    with pytest.raises(dataclasses.FrozenInstanceError):
        req.action = "init"

    # 纯函数：同样的输入得到相等但独立的对象，不改共享状态
    again = parse("status", "proj")
    assert again == req and again is not req
    assert parse("add", "proj", files=["a.txt"]).files == ("a.txt",)


def test_build_argv_does_not_trust_handed_over_request():
    """即使绕过 parse_request 伪造 GitRequest，build_argv 也必须重新校验。"""
    base = parse("status", "proj")
    for patch in (
        {"path": "/etc/passwd"},
        {"path": "../proj"},
        {"action": "push"},
        {"url": "http://github.com/owner/repo"},
        {"files": ("a.txt",)},
    ):
        with pytest.raises(GitProtocolError):
            build_argv(dataclasses.replace(base, **patch))


# ------------------------------------------------------------ action 白名单

def test_action_whitelist_and_required_arguments():
    assert parse("init", "proj").action == "init"
    assert parse("status", "proj").action == "status"
    assert parse("diff", "proj").action == "diff"
    assert parse("log", "proj").action == "log"
    assert parse("branch", "proj").action == "branch"
    assert parse("switch", "proj", branch="main").action == "switch"
    assert parse("add", "proj", files=["a.txt"]).action == "add"
    assert parse("commit", "proj", message="只写本地").action == "commit"
    assert parse("clone", "proj", url=URL).action == "clone"
    assert parse("remote", "proj", url=URL).action == "remote"
    assert parse("pull", "proj", branch="main").action == "pull"
    assert parse("push", "proj", branch="main").action == "push"
    assert parse("restore", "proj", files=["a.txt"]).action == "restore"

    for bad in (
        None,
        1,
        1.5,
        True,
        "",
        " ",
        "STATUS",
        "status ",
        "fetch",
        "reset",
        "clean",
        "gc",
        "config",
        "rebase",
        "merge",
        "checkout",
        "rm",
        "mv",
        "tag",
        "submodule",
        "ls-remote",
        "archive",
        "init\n",
        ["status"],
    ):
        rejected(bad, "proj")

    # 每个 action 的必填项
    for action in ("switch", "add", "commit", "clone", "remote", "pull", "push", "restore"):
        rejected(action, "proj")
    rejected("add", "proj", files=[])
    rejected("commit", "proj", message="")
    rejected("clone", "proj", url=None)
    rejected("remote", "proj", url=None)
    rejected("pull", "proj", branch=None)
    rejected("push", "proj", branch=None)
    rejected("restore", "proj", files=None)


def test_unexpected_arguments_are_rejected_per_action():
    extras = (
        ("init", {"url": URL}),
        ("init", {"branch": "dev"}),
        ("init", {"files": ["a.txt"]}),
        ("init", {"message": "x"}),
        ("status", {"url": URL}),
        ("status", {"files": ["a.txt"]}),
        ("status", {"message": "x"}),
        ("diff", {"url": URL}),
        ("diff", {"files": ["a.txt"]}),
        ("log", {"branch": "main"}),
        ("log", {"message": "x"}),
        ("branch", {"url": URL}),
        ("branch", {"files": ["a.txt"]}),
        ("switch", {"url": URL}),
        ("switch", {"files": ["a.txt"]}),
        ("switch", {"message": "x"}),
        ("add", {"url": URL}),
        ("add", {"branch": "main"}),
        ("add", {"message": "x"}),
        ("commit", {"url": URL}),
        ("commit", {"branch": "main"}),
        ("commit", {"files": ["a.txt"]}),
        ("clone", {"files": ["a.txt"]}),
        ("clone", {"message": "x"}),
        ("remote", {"branch": "main"}),
        ("remote", {"files": ["a.txt"]}),
        ("remote", {"message": "x"}),
        ("pull", {"url": URL}),
        ("pull", {"files": ["a.txt"]}),
        ("pull", {"message": "x"}),
        ("push", {"url": URL}),
        ("push", {"files": ["a.txt"]}),
        ("push", {"message": "x"}),
        ("restore", {"url": URL}),
        ("restore", {"branch": "main"}),
        ("restore", {"message": "x"}),
    )
    for action, extra in extras:
        kwargs = {"branch": "main", "files": ["a.txt"], "message": "x", "url": URL}
        kwargs.update(extra)
        rejected(action, "proj", **kwargs)


def test_no_free_form_kwargs_or_client_config():
    # 没见过/未声明的键不能被悄悄吞掉；也没有任何 config/extra 入口
    with pytest.raises(TypeError):
        parse_request("status", "proj", config={"core.hooksPath": "/tmp"})
    with pytest.raises(TypeError):
        parse_request("status", "proj", extra="x")
    with pytest.raises(TypeError):
        parse_request("status", "proj", args=["-c", "core.pager=less"])
    # url/branch/files/message 是 keyword-only（防止位置参数错位注入）
    with pytest.raises(TypeError):
        parse_request("status", "proj", URL)


# ---------------------------------------------------------------- path 校验

BAD_PATHS = (
    "",
    " ",
    "  ",
    ".",
    "..",
    "./",
    "./x",
    "../x",
    "../proj",
    "/",
    "/abs",
    "//proj",
    "proj/",
    "proj//x",
    "proj/./x",
    "proj/../x",
    "a\\b",
    "proj\\x",
    "-rf",
    "--help",
    "-",
    "~",
    "~/proj",
    " proj",
    "proj ",
    "proj\tx",
    "proj\nx",
    "proj\rx",
    "proj\x00x",
    "proj\x1fx",
    "proj\x7fx",
    "C:/proj",
    "C:\\proj",
    "users",
    "Users",
    "USERS",
    "users/proj",
    "browser",
    "BROWSER",
    "browser/proj",
    "skills",
    "Skills",
    "skills/proj",
    ".git",
    ".GIT",
    ".Git",
    ".git/config",
    "proj/.git",
    "proj/.GIT/config",
    "proj/.git/config",
    "a" * 300,
    "a" * 256 + "/b",
    "a/" * 600 + "b",
)
GOOD_PATHS = (
    "proj",
    "项目",
    "我的 项目",
    "a/b",
    "a/b/c",
    "proj-1.2",
    "owner/repo",
    "a.b",
    "a_b",
    "a-b",
    "目录/子目录",
    "proj/users",
    "proj/browser",
    "proj/skills",
    ".gitignore",
)


@pytest.mark.parametrize("path", BAD_PATHS)
def test_bad_project_paths_rejected(path):
    rejected("status", path)


@pytest.mark.parametrize("path", BAD_PATHS)
def test_bad_project_paths_rejected_for_every_action(path):
    rejected("init", path)
    rejected("add", path, files=["a.txt"])
    rejected("commit", path, message="x")
    rejected("clone", path, url=URL)


@pytest.mark.parametrize("path", GOOD_PATHS)
def test_good_project_paths_accepted(path):
    assert parse("status", path).path == path


@pytest.mark.parametrize("path", (None, 1, 1.5, True, b"proj", ["proj"]))
def test_project_path_must_be_str(path):
    rejected("status", path)


# --------------------------------------------------------------- files 校验

BAD_FILES = (
    "",
    " ",
    ".",
    "..",
    "./a",
    "../a",
    "../proj/a",
    "/a",
    "//a",
    "a/",
    "a//b",
    "a/./b",
    "a\\b",
    "a\\",
    "-rf",
    "--help",
    "-",
    "a\x00b",
    "a\nb",
    "a\rb",
    "a\x1fb",
    "a\x7fb",
    " a",
    "a ",
    ".git",
    ".GIT",
    "a/.git",
    "a/.Git/config",
    "a/.git/config",
    "a" * 256,
)
GOOD_FILES = (
    "a.txt",
    "说明 文档.md",
    "目录/文件 名.txt",
    "深/层/文件.py",
    ".gitignore",
    "a b/文件 一.txt",
    "a.b-c_d",
)


@pytest.mark.parametrize("name", BAD_FILES)
def test_bad_add_files_rejected(name):
    rejected("add", "proj", files=[name])


@pytest.mark.parametrize("name", GOOD_FILES)
def test_good_add_files_accepted_verbatim(name):
    req = parse("add", "proj", files=[name])
    assert req.files == (name,)


def test_add_files_must_be_explicit_nonempty_sequence_of_str():
    for bad in (
        None,
        "a.txt",
        b"a.txt",
        [],
        (),
        {"a.txt"},
        {"a.txt": 1},
        [1],
        [None],
        [b"a.txt"],
        ["a.txt", 1],
        ["a.txt", ["b.txt"]],
    ):
        rejected("add", "proj", files=bad)


def test_add_files_order_and_tuple_preserved():
    files = ["b.txt", "说明 文档.md", "a.txt"]
    req = parse("add", "proj", files=files)
    assert req.files == ("b.txt", "说明 文档.md", "a.txt")
    req_tuple = parse("add", "proj", files=tuple(files))
    assert req_tuple.files == req.files


# ------------------------------------------------------------- message 校验

def test_commit_message_required_and_preserved():
    message = "修复 登录 页面"
    req = parse("commit", "proj", message=message)
    assert req.message == message
    assert argv("commit", message=message)[-1] == "--message=" + message

    # 多行 / 制表符保留；中文和空格原样
    multiline = "第一行 标题\n第二行\t细节"
    assert parse("commit", "proj", message=multiline).message == multiline


@pytest.mark.parametrize(
    "message",
    (
        "",
        " ",
        "   ",
        "\n",
        "\t",
        "a\x00b",
        "a\rb",
        "a\x1bb",
        "a\x7fb",
        "x" * (4096 + 1),
        123,
        1.5,
        True,
        b"x",
        ["x"],
    ),
)
def test_bad_commit_messages_rejected(message):
    rejected("commit", "proj", message=message)


def test_commit_message_max_length_boundary():
    assert parse("commit", "proj", message="x" * 4096).message == "x" * 4096
    rejected("commit", "proj", message="x" * 4097)


def test_commit_message_cannot_become_an_option():
    a = argv("commit", message="--amend")
    assert a[-1] == "--message=--amend"
    assert "--amend" not in a
    a2 = argv("commit", message="--no-gpg-sign")
    assert a2.count("--no-gpg-sign") == 1  # 只有实现固定加的那一个


# -------------------------------------------------------------- branch 校验

BAD_BRANCHES = (
    "",
    " ",
    "-main",
    "--help",
    "/main",
    "main/",
    "main//x",
    "main/./x",
    "main/../x",
    "..",
    "a..b",
    ".hidden",
    "main.",
    "main.lock",
    "a/feature.lock",
    "@",
    "a@{b",
    "a b",
    "a\tb",
    "a\nb",
    "a~b",
    "a^b",
    "a:b",
    "a?b",
    "a*b",
    "a[b",
    "a\\b",
    "a\x00b",
    "a\x7fb",
    "HEAD",
    "head",
    "refs/heads/main",
    "功能",
    "a" * 300,
)
GOOD_BRANCHES = (
    "main",
    "feature/login",
    "fix-123",
    "a.b_c-d",
    "release/2026.12",
    "user/fix-1",
)


@pytest.mark.parametrize("branch", BAD_BRANCHES)
def test_bad_branches_rejected(branch):
    rejected("switch", "proj", branch=branch)
    rejected("branch", "proj", branch=branch)
    rejected("clone", "proj", url=URL, branch=branch)


@pytest.mark.parametrize("branch", GOOD_BRANCHES)
def test_good_branches_accepted(branch):
    assert parse("switch", "proj", branch=branch).branch == branch
    assert parse("branch", "proj", branch=branch).branch == branch
    assert parse("clone", "proj", url=URL, branch=branch).branch == branch


@pytest.mark.parametrize("branch", (1, 1.5, True, b"main", ["main"]))
def test_branch_must_be_str(branch):
    rejected("switch", "proj", branch=branch)


def test_switch_rejects_force_and_remote_guessing():
    a = argv("switch", branch="feature/login")
    assert a[3:] == ["switch", "--no-guess", "feature/login"]
    for forbidden in ("--force", "-f", "--discard-changes", "--merge", "--orphan"):
        assert forbidden not in a
    # 没有 branch 就不能 switch；也不会自己去创建/猜测
    rejected("switch", "proj")


# ------------------------------------------------------------------ URL 校验

GOOD_URLS = (
    "https://github.com/owner/repo",
    "https://github.com/owner/repo.git",
    "https://gitee.com/owner/repo",
    "https://gitee.com/owner/repo.git",
    "https://github.com/o-wn.er_1/r-epo_2.git",
    "https://gitee.com/Owner/Repo",
)
BAD_URLS = (
    "",
    " ",
    None,
    123,
    True,
    b"https://github.com/owner/repo",
    "github.com/owner/repo",
    "https://github.com/owner/repo ",
    " https://github.com/owner/repo",
    "https://github.com/owner/repo\n",
    "https://github.com/owner/repo\x00",
    "HTTPS://github.com/owner/repo",
    "Http://github.com/owner/repo",
    "http://github.com/owner/repo",
    "ftp://github.com/owner/repo",
    "git://github.com/owner/repo",
    "ssh://git@github.com/owner/repo",
    "file:///tmp/repo",
    "https:github.com/owner/repo",
    "https://user@github.com/owner/repo",
    "https://user:pass@github.com/owner/repo",
    "https://git@github.com/owner/repo",
    "https://github.com:443/owner/repo",
    "https://github.com:8443/owner/repo",
    "https://github.com/owner/repo?depth=1",
    "https://github.com/owner/repo?",
    "https://github.com/owner/repo#main",
    "https://github.com/owner/repo#",
    "https://github.com/owner/repo%2e",
    "https://github.com/ow%6eer/repo",
    "https://github.com%2e/owner/repo",
    "https://github.com./owner/repo",
    "https://github.com//owner/repo",
    "https://github.com/owner//repo",
    "https://github.com/owner/repo/",
    "https://github.com/owner/repo/extra",
    "https://github.com/owner",
    "https://github.com/",
    "https://github.com",
    "https://github.com/owner/.repo",
    "https://github.com/owner/repo.",
    "https://github.com/owner/-repo",
    "https://github.com/owner/repo..git",
    "https://github.com/owner/repo.git.git",
    "https://github.com/ow ner/repo",
    "https://github.com/owner/re po",
    "https://github.com\\owner\\repo",
    "https://www.github.com/owner/repo",
    "https://github.com.cn/owner/repo",
    "https://github.com.evil.com/owner/repo",
    "https://api.github.com/owner/repo",
    "https://gitlab.com/owner/repo",
    "https://www.gitee.com/owner/repo",
    "https://gitee.com.evil.com/owner/repo",
    "https://gitee.com/用户/仓库",
    "https://github.com/所有者/仓库",
    "https://127.0.0.1/owner/repo",
    "https://localhost/owner/repo",
    "https://[::1]/owner/repo",
)


@pytest.mark.parametrize("url", BAD_URLS)
def test_bad_clone_urls_rejected(url):
    rejected("clone", "proj", url=url)


@pytest.mark.parametrize("url", GOOD_URLS)
def test_good_clone_urls_accepted_verbatim(url):
    req = parse("clone", "proj", url=url)
    assert req.url == url


def test_clone_only_accepts_https_github_and_gitee():
    # 合法域名必须完整匹配，且只允许 https、无端口/凭据/query/fragment
    for url in (
        "https://github.com/owner/repo",
        "https://gitee.com/owner/repo",
        "https://github.com/owner/repo.git",
    ):
        assert parse("clone", "proj", url=url).url == url
    rejected("clone", "proj", url="https://github.com/owner/repo.git?x")
    rejected("clone", "proj", url="ssh://github.com/owner/repo")
    rejected("clone", "proj", url="https://github.com:22/owner/repo")


# ------------------------------------------------------- 审批动作参数契约

@pytest.mark.parametrize("url", GOOD_URLS)
def test_remote_normalizes_repo_url_to_git_suffix(url):
    expected = url if url.endswith(".git") else url + ".git"
    assert parse("remote", "proj", url=url).url == expected


@pytest.mark.parametrize("url", BAD_URLS)
def test_remote_rejects_bad_urls(url):
    rejected("remote", "proj", url=url)


def test_remote_requires_url():
    rejected("remote", "proj")
    rejected("remote", "proj", url=None)
    rejected("remote", "proj", url="")
    rejected("remote", "proj", url="https://user@github.com/owner/repo.git")
    rejected("remote", "proj", url=URL + "?x=1")
    rejected("remote", "proj", url="https://github.com/owner/repo.git#frag")


@pytest.mark.parametrize("action", ("pull", "push"))
def test_pull_push_require_branch_and_reject_url(action):
    req = parse(action, "proj", branch="feature/login")
    assert req.action == action
    assert req.branch == "feature/login"
    assert req.url is None  # 只能用审批绑定的 origin，不能客户端指定 url
    rejected(action, "proj")
    rejected(action, "proj", branch=None)
    rejected(action, "proj", branch="main", url=URL)
    rejected(action, "proj", branch="main", files=["a.txt"])
    rejected(action, "proj", branch="main", message="x")
    for bad in BAD_BRANCHES:
        rejected(action, "proj", branch=bad)


def test_restore_requires_explicit_files_like_add():
    req = parse("restore", "proj", files=["说明 文档.md"])
    assert req.files == ("说明 文档.md",)
    rejected("restore", "proj")
    rejected("restore", "proj", files=None)
    rejected("restore", "proj", files=[])
    for bad in BAD_FILES:
        rejected("restore", "proj", files=[bad])
    rejected("restore", "proj", files=["a.txt"], url=URL)
    rejected("restore", "proj", files=["a.txt"], branch="main")
    rejected("restore", "proj", files=["a.txt"], message="x")


@pytest.mark.parametrize(
    "action, kwargs",
    (
        ("remote", {"url": "https://github.com/owner/repo.git"}),
        ("pull", {"branch": "main"}),
        ("push", {"branch": "main"}),
        ("restore", {"files": ["a.txt"]}),
    ),
)
def test_approval_actions_never_build_argv(action, kwargs):
    # 远程与恢复动作必须交独立审批入口；纯函数层不直出命令。
    req = parse(action, "proj", **kwargs)
    with pytest.raises(GitProtocolError):
        build_argv(req)


# ---------------------------------------------------------------- build_argv

def test_every_argv_starts_with_fixed_git_and_safe_global_options():
    requests = (
        parse("init", "proj"),
        parse("status", "proj"),
        parse("diff", "proj"),
        parse("log", "proj"),
        parse("branch", "proj"),
        parse("branch", "proj", branch="feature/x"),
        parse("switch", "proj", branch="main"),
        parse("add", "proj", files=["a.txt"]),
        parse("commit", "proj", message="只写本地"),
        parse("clone", "proj", url=URL),
    )
    for req in requests:
        a = build_argv(req)
        assert isinstance(a, list) and all(isinstance(token, str) for token in a)
        assert tuple(a[:3]) == GLOBAL_PREFIX
        assert all("\x00" not in token for token in a)
        # 项目 path 只给受信存储层，不进入命令行
        assert "proj" not in a[3:]
        assert build_argv(req) == a


def test_init_argv_uses_main_and_no_template():
    assert argv("init")[3:] == ["init", "--initial-branch=main", "--template="]


def test_status_argv_is_machine_readable_and_read_only():
    assert argv("status")[3:] == ["status", "--porcelain=v1", "-z", "--branch"]


def test_diff_argv_disables_external_diff_and_textconv():
    assert argv("diff")[3:] == [
        "diff",
        "--no-ext-diff",
        "--no-textconv",
        "--no-color",
    ]


def test_log_argv_limits_count_and_disables_helpers():
    assert argv("log")[3:] == [
        "log",
        "--max-count=%d" % git_protocol.MAX_LOG_COMMITS,
        "--no-decorate",
        "--no-color",
        "--no-ext-diff",
        "--no-textconv",
    ]


def test_branch_argv_list_and_create():
    assert argv("branch")[3:] == ["branch", "--list", "--no-color"]
    assert argv("branch", branch="feature/login")[3:] == [
        "branch",
        "--no-color",
        "feature/login",
    ]


def test_switch_argv():
    assert argv("switch", branch="feature/login")[3:] == [
        "switch",
        "--no-guess",
        "feature/login",
    ]


def test_add_argv_keeps_literal_files_after_separator():
    files = ("说明 文档.md", "目录/文件 名.txt", ".gitignore")
    a = argv("add", files=list(files))
    assert a[:3] == list(GLOBAL_PREFIX)
    assert a[3:5] == ["add", "--"]
    assert tuple(a[5:]) == files
    # 全局 --literal-pathspecs 保证 * ? [ 不被当 glob 展开
    assert "--literal-pathspecs" in a[:3]


def test_commit_argv_fixed_identity_and_no_signing():
    a = argv("commit", message="修复 登录 页面")
    assert a[3:] == [
        "commit",
        "--no-gpg-sign",
        "--no-verify",
        "--message=修复 登录 页面",
    ]


def test_clone_argv_fixed_safe_options_and_empty_target():
    a = argv("clone", url="https://github.com/owner/repo.git")
    assert a == list(GLOBAL_PREFIX) + [
        "clone",
        "--depth=1",
        "--no-local",
        "--no-recurse-submodules",
        "--template=",
        "--",
        "https://github.com/owner/repo.git",
        ".",
    ]
    # 必须显式给 '.' 目标：否则 git 会按仓库名派生出 /work/repo，
    # 而不是落在 cwd=/work；也不能出现递归。
    assert a[-2] == "https://github.com/owner/repo.git"
    assert a[-1] == "."
    assert "--recursive" not in a and "--recurse-submodules" not in a
    assert "work" not in a and "/work" not in a


def test_clone_argv_with_branch():
    a = argv("clone", url=URL, branch="feature/login")
    assert a == list(GLOBAL_PREFIX) + [
        "clone",
        "--depth=1",
        "--no-local",
        "--no-recurse-submodules",
        "--template=",
        "--branch",
        "feature/login",
        "--",
        URL,
        ".",
    ]
    assert a[-2] == URL and a[-1] == "."


def test_build_argv_has_no_client_config_or_extra_options():
    a = argv("commit", message="x")
    assert "-c" not in a
    assert not any(token.startswith("--config") for token in a)
    assert "GIT_CONFIG_PARAMETERS" not in a
    assert not any(token.startswith("--upload-pack") for token in a)
    # 分支/文件/消息都只能出现在固定位置，不能变成独立选项
    a2 = argv("add", files=["说明 文档.md"])
    assert a2.count("--") == 1


# ------------------------------------------------------------------ git_env

REQUIRED_ENV = {
    # 不读系统 / global / XDG 配置，宿主 HOME 不参与
    "GIT_CONFIG_NOSYSTEM": "1",
    "GIT_CONFIG_SYSTEM": "/dev/null",
    "GIT_CONFIG_GLOBAL": "/dev/null",
    "HOME": "/nonexistent",
    "XDG_CONFIG_HOME": "/nonexistent",
    # 固定最小 PATH / locale
    "PATH": "/usr/bin:/bin",
    "LC_ALL": "C",
    # 仓库发现与临时元数据都困在 /work/.git 内
    "GIT_CEILING_DIRECTORIES": "/work",
    "GIT_DISCOVERY_ACROSS_FILESYSTEM": "0",
    "TMPDIR": "/tmp",  # 沙箱私有 /tmp：/work/.git/tmp 在 init 时尚不存在
    # 禁交互 / 凭据 / SSH / 外部协议
    "GIT_TERMINAL_PROMPT": "0",
    "GIT_ASKPASS": "/bin/false",
    "SSH_ASKPASS": "/bin/false",
    "GIT_SSH_COMMAND": "/bin/false",
    "GIT_ALLOW_PROTOCOL": "https",
    "GIT_PROTOCOL_FROM_USER": "0",
    # 禁 pager / editor / 交互合并
    "GIT_PAGER": "cat",
    "PAGER": "cat",
    "GIT_EDITOR": "true",
    "GIT_SEQUENCE_EDITOR": "true",
    "GIT_MERGE_AUTOEDIT": "no",
    # 属性与锁
    "GIT_ATTR_NOSYSTEM": "1",
    "GIT_OPTIONAL_LOCKS": "0",
    # 固定匿名本地身份（不签名）
    "GIT_AUTHOR_NAME": "taffy",
    "GIT_AUTHOR_EMAIL": "taffy@localhost",
    "GIT_COMMITTER_NAME": "taffy",
    "GIT_COMMITTER_EMAIL": "taffy@localhost",
}

REQUIRED_CONFIG = {
    "core.hooksPath": "/dev/null",
    "core.fsmonitor": "false",
    "core.pager": "cat",
    "core.editor": "true",
    "core.attributesFile": "/dev/null",
    "core.excludesFile": "/dev/null",
    "credential.helper": "",
    "diff.external": "",
    "protocol.allow": "never",
    "protocol.https.allow": "always",
    "http.followRedirects": "false",
    "submodule.recurse": "false",
    "fetch.recurseSubmodules": "false",
    "init.templateDir": "",
    "commit.gpgsign": "false",
    "tag.gpgsign": "false",
    "gc.auto": "0",
    "maintenance.auto": "false",
}

FORBIDDEN_ENV = (
    "GIT_DIR",
    "GIT_WORK_TREE",
    "GIT_INDEX_FILE",
    "GIT_OBJECT_DIRECTORY",
    "GIT_ALTERNATE_OBJECT_DIRECTORIES",
    "GIT_NAMESPACE",
    "GIT_CONFIG_PARAMETERS",
    "GIT_CONFIG",
    "GIT_SSH",
    "GIT_PROXY_COMMAND",
    "GIT_EXTERNAL_DIFF",
)


def test_git_env_is_fixed_and_complete():
    env = git_env()
    assert isinstance(env, dict)
    assert all(isinstance(k, str) and isinstance(v, str) for k, v in env.items())
    for key, value in REQUIRED_ENV.items():
        assert env.get(key) == value, "%s 应为 %r，实际 %r" % (key, value, env.get(key))
    for key in FORBIDDEN_ENV:
        assert key not in env, "不应带 %s" % key


def test_git_env_disables_hooks_pager_editor_credentials_protocol_redirects():
    pairs = config_pairs(git_env())
    for key, value in REQUIRED_CONFIG.items():
        assert pairs.get(key) == value, "%s 应为 %r，实际 %r" % (
            key,
            value,
            pairs.get(key),
        )
    # 计数与实际键值对数量一致，编号连续
    count = int(git_env()["GIT_CONFIG_COUNT"])
    assert count > 0
    for index in range(count):
        assert isinstance(git_env()["GIT_CONFIG_KEY_%d" % index], str)
        assert isinstance(git_env()["GIT_CONFIG_VALUE_%d" % index], str)


def test_git_env_ignores_hostile_inherited_environment(monkeypatch):
    monkeypatch.setenv("GIT_DIR", "/tmp/evil")
    monkeypatch.setenv("GIT_CONFIG_PARAMETERS", "-c core.pager=less")
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", "/tmp/evil.gitconfig")
    monkeypatch.setenv("GIT_ALLOW_PROTOCOL", "file:ext")
    monkeypatch.setenv("GIT_SSH_COMMAND", "sh -c evil")
    monkeypatch.setenv("GIT_TERMINAL_PROMPT", "1")
    monkeypatch.setenv("HOME", "/root")
    monkeypatch.setenv("https_proxy", "http://evil.example:8080")

    env = git_env()
    assert "GIT_DIR" not in env
    assert "GIT_CONFIG_PARAMETERS" not in env
    assert "https_proxy" not in env
    assert env["GIT_CONFIG_GLOBAL"] == "/dev/null"
    assert env["GIT_ALLOW_PROTOCOL"] == "https"
    assert env["GIT_SSH_COMMAND"] == "/bin/false"
    assert env["GIT_TERMINAL_PROMPT"] == "0"
    assert env["HOME"] == "/nonexistent"


def test_git_env_returns_fresh_dict():
    first = git_env()
    second = git_env()
    assert first is not second
    first["GIT_DIR"] = "/tmp/evil"
    assert git_env().get("GIT_DIR") is None


def test_git_env_tmpdir_is_private_tmp():
    # /work/.git/tmp 在 init 前不存在，git 写临时文件会失败；固定用沙箱私有 /tmp。
    env = git_env()
    assert env["TMPDIR"] == "/tmp"
    assert not env["TMPDIR"].startswith("/work")


# ------------------------------------------------------- 纯函数（无进程/无 I/O）

def test_module_is_pure_no_process_no_file_io():
    path = git_protocol.__file__
    with open(path, encoding="utf-8") as handle:
        source = handle.read()
    assert "subprocess" not in source
    tree = ast.parse(source)

    allowed_imports = {
        "dataclasses",
        "re",
        "typing",
        "urllib",
        "collections",
        "enum",
    }
    roots = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            roots.update(alias.name.split(".")[0] for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            assert node.level == 0, "git_protocol.py 不能有相对导入"
            if node.module:
                roots.add(node.module.split(".")[0])
    assert roots <= allowed_imports, roots - allowed_imports

    forbidden_names = {"open", "exec", "eval", "compile", "input", "__import__"}
    forbidden_attrs = {
        "system",
        "popen",
        "run",
        "call",
        "check_call",
        "check_output",
        "Popen",
        "spawn",
        "spawnv",
        "execv",
        "execve",
        "fork",
        "open",
    }
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        if isinstance(node.func, ast.Name):
            assert node.func.id not in forbidden_names, node.func.id
        elif isinstance(node.func, ast.Attribute):
            assert node.func.attr not in forbidden_attrs, node.func.attr
            root = node.func.value
            while isinstance(root, ast.Attribute):
                root = root.value
            if isinstance(root, ast.Name):
                assert root.id not in {
                    "os",
                    "subprocess",
                    "shutil",
                    "socket",
                    "pathlib",
                    "tempfile",
                    "ctypes",
                }, root.id
