"""两类绘图 C 校验的隔离适配器：隔离开启后不许在宿主 gcc 上编译 / 执行。

背景：``diagram_model``（活动 / 时序 / 结构图）和 ``usecase_model``（用例图）都会
在源码里拼一段 C 结构断言程序，然后用宿主 gcc 编译并运行。隔离开启后这两条路径
必须改走 ``deck/diagram_execution.py`` 的内部适配器（复用 ``deck/execution.py`` 的
临时单元、并发锁、probe、``_build_rootdir`` / ``_unit_properties`` / ``_run_unit``）：
不需要用户工作区、没有技能挂载、不回写，只接受服务端生成的 C 字符串和固定编译模式。

主会话代跑：``pytest -q tests/test_isolated_diagram.py``。
集成用例需要 root + systemd + 可执行 tmpfs 副本区（同 ``tests/test_execution.py``）；
环境不满足时明确 skip，不用 mock 冒充隔离环境。副本区可用 ``TAFFY_EXEC_TEST_BASE`` 指定。

开发机（无 root / 无 systemd）可跑的用例只有“拒绝 + 接口面 + 开发模式兼容”三组。
"""
import inspect
import json
import os
import pathlib

import pytest

from deck import auth, db, diagram_execution, execution, execution_policy, sandbox
from deck.tools import diagram_model, usecase_model

# 线上 owner 是后台正整数用户 id，测试沿用同样的形状
ALICE = 1001


# ---------------- 公共夹具 / 工具 ----------------

def _enable_isolation(monkeypatch, tmp_path, base=None, create=True):
    """显式打开隔离模式，并把副本区 / UID 区间指到测试自己的目录。"""
    if base is None:
        base = pathlib.Path(os.environ.get("TAFFY_EXEC_TEST_BASE") or (tmp_path / "exec-base"))
    else:
        base = pathlib.Path(base)
    if create:
        base.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("TAFFY_EXEC_MODE", "systemd")
    monkeypatch.setenv("TAFFY_EXEC_BASE", str(base))
    monkeypatch.setenv("TAFFY_EXEC_UID_MIN", "200000")
    monkeypatch.setenv("TAFFY_EXEC_UID_MAX", "200999")
    monkeypatch.setenv("TAFFY_EXEC_UID_REGISTRY", str(tmp_path / "exec-uids.json"))
    return base


def _require_isolation():
    ready, reason = execution.probe()
    if not ready:
        pytest.skip(f"隔离执行环境不可用（需要 root + systemd + 可执行 tmpfs 副本区）：{reason}")


def _write(path, text):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as fh:
        fh.write(text)
    return path


def _read(path):
    with open(path, encoding="utf-8", errors="replace") as fh:
        return fh.read()


def _boom(*args, **kwargs):
    raise AssertionError("隔离模式下回退了宿主 gcc")


class _NoHostSubprocess:
    """只替换 diagram_model / usecase_model 里的 subprocess 引用，不动全局模块。"""

    run = staticmethod(_boom)


class _NoHostShutil:
    which = staticmethod(_boom)


def _forbid_host_gcc(monkeypatch):
    """证明两条绘图入口没有偷偷回退宿主 gcc。

    只替换绘图模块自己的 ``subprocess`` / ``shutil`` 引用（以及 usecase 的
    ``shutil_which`` 包装），不替换全局模块，避免影响 ``execution`` 自己的
    ``subprocess.run`` / ``shutil.which``。
    """
    monkeypatch.setattr(diagram_model, "subprocess", _NoHostSubprocess)
    monkeypatch.setattr(diagram_model, "shutil", _NoHostShutil)
    monkeypatch.setattr(usecase_model, "subprocess", _NoHostSubprocess)
    monkeypatch.setattr(usecase_model, "shutil_which", _boom)


_ADMIN_ACCOUNT = None


@pytest.fixture(autouse=True)
def workspace(tmp_path, monkeypatch):
    """每个用例独立 workspace + 真实临时账号库，绝不碰仓库真实 workspace / 生产库。"""
    sandbox.set_owner(None)
    sandbox.set_session(None)
    monkeypatch.setattr(sandbox, "WORKSPACE", str(tmp_path / "workspace"))
    os.makedirs(sandbox.WORKSPACE, exist_ok=True)
    monkeypatch.setattr(db, "DB_PATH", str(tmp_path / "diagram.db"))
    monkeypatch.setattr(db, "_ready", False)
    monkeypatch.setattr(auth, "hash_password", lambda password: "test$" + password)
    monkeypatch.setattr(execution_policy, "_initialized", set())
    monkeypatch.delenv("INVOCATION_ID", raising=False)
    db.init()
    global ALICE, _ADMIN_ACCOUNT
    _ADMIN_ACCOUNT, err = auth.create_user("diagramadmin", "password123", is_admin=True)
    assert not err, err
    alice, err = auth.create_user("diagramalice", "password123")
    assert not err, err
    ALICE = alice["id"]
    sandbox.set_session("pytest-diagram")
    yield tmp_path
    sandbox.set_owner(None)
    sandbox.set_session(None)
    monkeypatch.setattr(db, "_ready", False)


# ---------------- 两类图的合法 spec ----------------

def _activity_spec(source_id="isolated-activity"):
    return {
        "source_id": source_id,
        "goal": "隔离校验：预约流程",
        "source_clauses": ["判断后处理"],
        "nodes": [
            {"id": "s", "label": "开始", "kind": "start"},
            {"id": "d", "label": "", "kind": "decision"},
            {"id": "a", "label": "处理", "kind": "action"},
            {"id": "e", "label": "结束", "kind": "end"},
        ],
        "edges": [
            {"from": "s", "to": "d"},
            {"from": "d", "to": "a", "label": "是"},
            {"from": "d", "to": "e", "label": "否"},
        ],
        "decisions": [
            {
                "id": "d",
                "question": "是否通过",
                "branches": [
                    {"condition": "是", "next": "a"},
                    {"condition": "否", "next": "e"},
                ],
            }
        ],
        "coverage": [{"source": "判断后处理", "target": "d"}],
    }


def _usecase_spec(source_id="isolated-usecase"):
    return {
        "source_id": source_id,
        "goal": "隔离校验：公司用车管理系统用例模型",
        "source_clauses": [
            "员工填写申请并提交",
            "员工打印用车单",
            "部门经理在线审批",
            "车辆管理员办理手续",
            "审批时查询车辆信息",
            "打印出库单",
            "记录车辆出库信息",
        ],
        "actors": [
            {"id": "employee", "label": "员工"},
            {"id": "manager", "label": "部门经理"},
            {"id": "vehicle_admin", "label": "车辆管理员"},
        ],
        "use_cases": [
            {"id": "apply", "label": "提交用车申请"},
            {"id": "print_form", "label": "打印用车单"},
            {"id": "approve", "label": "审批用车申请"},
            {"id": "handover", "label": "办理用车手续"},
            {"id": "query_vehicle", "label": "查询车辆信息"},
            {"id": "print_out", "label": "打印出库单"},
            {"id": "record_out", "label": "记录车辆出库信息"},
        ],
        "relations": [
            {"type": "association", "from": "employee", "to": "apply"},
            {"type": "association", "from": "employee", "to": "print_form"},
            {"type": "association", "from": "manager", "to": "approve"},
            {"type": "association", "from": "vehicle_admin", "to": "handover"},
            {"type": "include", "from": "approve", "to": "query_vehicle"},
            {"type": "include", "from": "handover", "to": "query_vehicle"},
            {"type": "include", "from": "handover", "to": "print_out"},
            {"type": "include", "from": "handover", "to": "record_out"},
        ],
        "coverage": [
            {"source": "员工填写申请并提交", "target": "apply"},
            {"source": "员工打印用车单", "target": "print_form"},
            {"source": "部门经理在线审批", "target": "approve"},
            {"source": "车辆管理员办理手续", "target": "handover"},
            {"source": "审批时查询车辆信息", "target": "query_vehicle"},
            {"source": "打印出库单", "target": "print_out"},
            {"source": "记录车辆出库信息", "target": "record_out"},
        ],
    }


# ---------------- 无需特权的拒绝 / 接口面 / 兼容用例 ----------------

def test_missing_owner_denied_without_host_gcc(tmp_path, monkeypatch):
    """隔离开启但服务端没给身份：两类图都拒绝，且绝不在宿主 gcc 上编译。"""
    _enable_isolation(monkeypatch, tmp_path)
    _forbid_host_gcc(monkeypatch)
    sandbox.set_owner(None)

    out = json.loads(diagram_model.diagram_model("activity", _activity_spec()))
    assert out["ok"] is False
    check = out["c_check"]
    assert check["ok"] is False
    assert check.get("denied") is True
    assert "身份" in check["error"]
    assert "隔离" in check["error"]

    uc = json.loads(usecase_model.usecase_model(_usecase_spec()))
    assert uc["ok"] is False
    assert uc["c_check"]["ok"] is False
    assert uc["c_check"].get("denied") is True
    assert "身份" in uc["c_check"]["error"]


def test_isolation_unavailable_denied_without_host_gcc(tmp_path, monkeypatch):
    """隔离开启但环境不就绪（副本区不存在 / 非 root）：拒绝，不回退宿主 gcc。"""
    _enable_isolation(
        monkeypatch, tmp_path, base=tmp_path / "no-such-exec-base", create=False
    )
    _forbid_host_gcc(monkeypatch)
    sandbox.set_owner(ALICE)

    out = json.loads(diagram_model.diagram_model("activity", _activity_spec()))
    assert out["ok"] is False
    check = out["c_check"]
    assert check["ok"] is False
    assert check.get("denied") is True
    assert "隔离" in check["error"]
    # 拒绝原因要能看懂是哪一条部署前提不满足，而不是空字符串
    assert len(check["error"]) > len("隔离绘图校验拒绝执行：")

    uc = json.loads(usecase_model.usecase_model(_usecase_spec()))
    assert uc["ok"] is False
    assert uc["c_check"].get("denied") is True


def test_dev_mode_keeps_host_behaviour_and_shape(tmp_path, monkeypatch):
    """未显式开启隔离时保留旧开发行为，返回结构不变（不能变成空壳）。"""
    monkeypatch.delenv("TAFFY_EXEC_MODE", raising=False)
    # ds-exec 加固后 systemd 服务进程会强制开启；开发机普通进程没有 INVOCATION_ID
    monkeypatch.delenv("INVOCATION_ID", raising=False)
    assert diagram_execution.isolation_enabled() is False
    sandbox.set_owner(ALICE)

    out = json.loads(diagram_model.diagram_model("activity", _activity_spec()))
    assert out["ok"] is True, out
    check = out["c_check"]
    assert check["ok"] is True
    assert check.get("isolated") is not True
    # 有 gcc 时是编译运行结果，没有 gcc 时沿用旧行为明确 skipped
    assert "compiled" in check or check.get("skipped") is True

    uc = json.loads(usecase_model.usecase_model(_usecase_spec()))
    assert uc["ok"] is True, uc
    uc_check = uc["c_check"]
    assert uc_check["ok"] is True
    assert uc_check.get("isolated") is not True
    assert "compiled" in uc_check or uc_check.get("skipped") is True


def test_adapter_surface_and_limits(tmp_path, monkeypatch):
    """适配器只收 C 字符串 + 固定模式；空 / 超长 / 含 NUL / 未知模式在碰系统前拒绝。"""
    params = set(inspect.signature(diagram_execution.run_c_check).parameters)
    assert {"code", "mode"} <= params
    forbidden = {
        "args", "argv", "env", "cwd", "command", "path", "uid", "gid",
        "owner", "role", "gcc", "options", "mounts", "binds",
    }
    assert not params & forbidden, f"适配器暴露了不该由模型控制的参数：{params & forbidden}"

    # 编译选项固定在服务端，只有两种模式；用例图沿用 -Werror，普通图沿用原参数
    assert diagram_execution.COMPILE_OPTIONS["diagram"] == (
        "-std=c11", "-Wall", "-Wextra", "-O0",
    )
    assert "-Werror" in diagram_execution.COMPILE_OPTIONS["usecase"]

    monkeypatch.setenv("TAFFY_EXEC_MODE", "systemd")
    sandbox.set_owner(ALICE)

    empty = diagram_execution.run_c_check("")
    assert empty["ok"] is False and empty.get("denied") is True
    assert "为空" in empty["error"]

    nul = diagram_execution.run_c_check("int main(void) { return 0; }\x00")
    assert nul["ok"] is False and "NUL" in nul["error"]

    too_big = "x" * (diagram_execution.MAX_CODE_BYTES + 1)
    big = diagram_execution.run_c_check(too_big)
    assert big["ok"] is False and "上限" in big["error"]

    unknown = diagram_execution.run_c_check("int main(void) { return 0; }", mode="evil")
    assert unknown["ok"] is False and "模式" in unknown["error"]


# ---------------- 真实隔离实例上的集成用例 ----------------

PROBE_C = r"""
#include <arpa/inet.h>
#include <dirent.h>
#include <netinet/in.h>
#include <stdio.h>
#include <sys/socket.h>
#include <unistd.h>

int main(void) {
    printf("uid=%d\n", (int)getuid());
    printf("shadow=%s\n", access("/etc/shadow", R_OK) == 0 ? "open" : "denied");
    printf("skills=%s\n", access("/opt/taffy-skills", F_OK) == 0 ? "visible" : "missing");
    /* /root 可能是空占位目录：能读且只有 . / .. 才算 empty，能看到别的内容算 exposed */
    DIR *root = opendir("/root");
    int entries = 0;
    if (root != NULL) {
        struct dirent *entry;
        while ((entry = readdir(root)) != NULL) entries++;
        closedir(root);
    }
    printf("root=%s\n", root == NULL ? "denied" : (entries <= 2 ? "empty" : "exposed"));
    printf("root_ssh=%s\n", access("/root/.ssh", F_OK) == 0 ? "visible" : "missing");
    int sock = socket(AF_INET, SOCK_STREAM, 0);
    int online = 0;
    if (sock >= 0) {
        struct sockaddr_in addr;
        addr.sin_family = AF_INET;
        addr.sin_port = htons(443);
        addr.sin_addr.s_addr = inet_addr("1.1.1.1");
        online = connect(sock, (struct sockaddr *)&addr, sizeof addr) == 0;
        close(sock);
    }
    printf("net=%s\n", online ? "open" : "denied");
    return 0;
}
"""


def test_two_diagram_kinds_compile_isolated(tmp_path, monkeypatch):
    """活动图与用例图的 C 校验都在隔离单元里编译 / 执行，不复制用户工作区、不回写。"""
    base = _enable_isolation(monkeypatch, tmp_path)
    _require_isolation()
    _forbid_host_gcc(monkeypatch)

    # 适配器不该复制用户工作区、也不该回写：一旦调用就当场失败
    monkeypatch.setattr(execution, "_copy_workspace", _boom)
    monkeypatch.setattr(execution, "_write_back", _boom)

    # 也没有技能挂载：捕获 _build_rootdir 的 skill_host 参数（签名不变）
    real_build = execution._build_rootdir
    seen = {}

    def building(staging, uid, gid, skill_host=None):
        seen["skill_host"] = skill_host
        return real_build(staging, uid, gid, skill_host)

    monkeypatch.setattr(execution, "_build_rootdir", building)

    alice_root = sandbox.user_workspace(ALICE)
    marker = _write(os.path.join(alice_root, "user-file.txt"), "user data")

    sandbox.set_owner(ALICE)
    try:
        activity = json.loads(diagram_model.diagram_model("activity", _activity_spec()))
        usecase = json.loads(usecase_model.usecase_model(_usecase_spec()))
    finally:
        sandbox.set_owner(None)

    assert activity["ok"] is True, activity
    assert activity["c_check"]["ok"] is True, activity["c_check"]
    assert activity["c_check"].get("isolated") is True
    assert usecase["ok"] is True, usecase
    assert usecase["c_check"]["ok"] is True, usecase["c_check"]
    assert usecase["c_check"].get("isolated") is True
    assert seen.get("skill_host") is None, "绘图校验不能挂载技能目录"

    # 用户工作区原样：没被复制进任务，也没有回写
    assert _read(marker) == "user data"
    assert sorted(os.listdir(alice_root)) == ["user-file.txt"]
    # 临时任务副本用完就回收，不在副本区留垃圾
    assert os.listdir(base) == []


def test_isolated_check_cannot_see_network_host_or_skills(tmp_path, monkeypatch):
    """隔离内：非 root、读不到宿主文件、没有技能挂载、没有公网，输出仍能回流。"""
    base = _enable_isolation(monkeypatch, tmp_path)
    _require_isolation()
    sandbox.set_owner(ALICE)

    result = diagram_execution.run_c_check(PROBE_C, mode="diagram")
    assert result["ok"] is True, result
    assert result.get("isolated") is True
    text = (result.get("stderr") or "") + (result.get("stdout") or "")
    assert "uid=0\n" not in text
    assert "shadow=denied" in text
    assert "skills=missing" in text
    # /root 可能只是空占位目录，但不能暴露宿主内容，/root/.ssh 必须不可见
    assert "root=exposed" not in text, text
    assert "root_ssh=missing" in text
    assert "net=denied" in text
    assert os.listdir(base) == []


def test_cancelled_check_is_rejected_and_cleaned(tmp_path, monkeypatch):
    """取消沿用执行器的 unit 回收机制：取消后拒绝返回，副本区不留垃圾。"""
    base = _enable_isolation(monkeypatch, tmp_path)
    _require_isolation()
    sandbox.set_owner(ALICE)

    result = diagram_execution.run_c_check(
        "int main(void) { return 0; }", mode="diagram", is_cancelled=lambda: True
    )
    assert result["ok"] is False
    assert result.get("denied") is True
    assert "取消" in result["error"]
    assert os.listdir(base) == []


def test_single_owner_concurrency_denied(tmp_path, monkeypatch):
    """同一用户已有执行任务时，绘图校验同样排队超时拒绝（复用并发锁），不回退宿主。"""
    base = _enable_isolation(monkeypatch, tmp_path)
    _require_isolation()
    _forbid_host_gcc(monkeypatch)
    monkeypatch.setenv("TAFFY_EXEC_QUEUE_SECONDS", "1")

    sandbox.set_owner(ALICE)
    lock = execution._acquire_slot(str(ALICE))
    try:
        out = json.loads(diagram_model.diagram_model("activity", _activity_spec()))
    finally:
        execution._release_slot(lock)
        sandbox.set_owner(None)

    assert out["ok"] is False
    assert out["c_check"].get("denied") is True
    assert "繁忙" in out["c_check"]["error"]
    assert os.listdir(base) == []


def test_run_code_policy_denied_without_host_gcc(tmp_path, monkeypatch):
    """绘图隔离同样要实时查库：run_code 被撤销 / 账号被封禁时拒绝，不回退宿主 gcc。"""
    _enable_isolation(monkeypatch, tmp_path)
    _forbid_host_gcc(monkeypatch)
    execution_policy.admin_update(
        _ADMIN_ACCOUNT["id"], {"user_id": ALICE, "override": {"run_code": False}}
    )
    sandbox.set_owner(ALICE)

    out = json.loads(diagram_model.diagram_model("activity", _activity_spec()))
    assert out["ok"] is False
    check = out["c_check"]
    assert check["ok"] is False
    assert check.get("denied") is True
    assert "权限" in check["error"] or "执行" in check["error"], check["error"]

    uc = json.loads(usecase_model.usecase_model(_usecase_spec()))
    assert uc["c_check"].get("denied") is True

    # 解封 run_code 后封禁账号：同样拒绝
    execution_policy.admin_update(
        _ADMIN_ACCOUNT["id"], {"user_id": ALICE, "override": {"run_code": True}}
    )
    auth.set_ban(ALICE, minutes=10)
    out = json.loads(diagram_model.diagram_model("activity", _activity_spec()))
    assert out["c_check"].get("denied") is True
    assert "封禁" in out["c_check"]["error"] or "状态" in out["c_check"]["error"]
