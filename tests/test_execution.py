"""执行隔离：缺身份拒绝、取消回收整组、编译 / 技能在独立低权限环境运行。

主会话代跑：``pytest -q tests/test_execution.py``。

集成用例需要 root + systemd 255 + 一个可执行的 tmpfs 副本区；环境不满足时明确
skip 并给出原因，不用 mock 冒充隔离环境。可用 ``TAFFY_EXEC_TEST_BASE`` 指定
测试副本区（默认取 pytest 的 tmp_path，它通常在 /tmp 这个 tmpfs 上）。
"""
import dataclasses
import hashlib
import json
import os
import pathlib
import re
import stat
import time
import uuid

import pytest

from deck import auth, db, execution, execution_policy, sandbox
from deck.tools import jobs, runner

# 线上 owner 是后台正整数用户 id，测试沿用同样的形状
ALICE = 1001
ADMIN = 1002
CANCEL_USER = 1003


def _enable_isolation(monkeypatch, tmp_path):
    """显式打开隔离模式，并把副本区 / UID 区间指到测试自己的目录。"""
    base = pathlib.Path(os.environ.get("TAFFY_EXEC_TEST_BASE") or (tmp_path / "exec-base"))
    base.mkdir(parents=True, exist_ok=True)
    registry = tmp_path / "exec-uids.json"
    monkeypatch.setenv("TAFFY_EXEC_MODE", "systemd")
    monkeypatch.setenv("TAFFY_EXEC_BASE", str(base))
    monkeypatch.setenv("TAFFY_EXEC_UID_MIN", "200000")
    monkeypatch.setenv("TAFFY_EXEC_UID_MAX", "200999")
    monkeypatch.setenv("TAFFY_EXEC_UID_REGISTRY", str(registry))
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


_ADMIN_ACCOUNT = None


def _make_account(name, is_admin=False):
    user, err = auth.create_user(name, "password123", is_admin=is_admin)
    assert not err, err
    return user


@pytest.fixture(autouse=True)
def workspace(tmp_path, monkeypatch):
    """每个用例独立 workspace + 真实临时账号库，绝不碰仓库真实 workspace / 生产库。

    进入时必须清 owner / session：``tests/test_files.py`` 等旧用例会残留
    ``sandbox.set_owner(1)``，不清就会拿别人的身份去跑 safe_path / 执行策略，
    测试结果就依赖运行顺序了。
    """
    sandbox.set_owner(None)
    sandbox.set_session(None)
    monkeypatch.setattr(sandbox, "WORKSPACE", str(tmp_path / "workspace"))
    os.makedirs(sandbox.WORKSPACE, exist_ok=True)
    # 真实临时 SQLite 账号库：execute / policy 的 find_by_id、is_banned 都真查库
    monkeypatch.setattr(db, "DB_PATH", str(tmp_path / "exec.db"))
    monkeypatch.setattr(db, "_ready", False)
    monkeypatch.setattr(auth, "hash_password", lambda password: "test$" + password)
    monkeypatch.setattr(execution_policy, "_initialized", set())
    monkeypatch.delenv("INVOCATION_ID", raising=False)
    db.init()
    global ALICE, ADMIN, CANCEL_USER, _ADMIN_ACCOUNT
    _ADMIN_ACCOUNT = _make_account("execadmin", is_admin=True)
    ALICE = _make_account("execalice")["id"]
    ADMIN = _make_account("execbob", is_admin=True)["id"]
    CANCEL_USER = _make_account("execcarol")["id"]
    # 旧集成用例保持“本地离线”语义：角色默认网络 off，不接出口、不访问公网
    execution_policy.admin_update(
        _ADMIN_ACCOUNT["id"],
        {"role_defaults": {"user": {"network": "off"}, "admin": {"network": "off"}}},
    )
    sandbox.set_session("pytest-exec")
    yield tmp_path
    sandbox.set_owner(None)
    sandbox.set_session(None)
    monkeypatch.setattr(db, "_ready", False)


def test_missing_owner_denied(tmp_path, monkeypatch):
    """隔离开启时没有服务端身份就拒绝；模型侧接口不得携带角色 / 宿主路径。"""
    _enable_isolation(monkeypatch, tmp_path)

    # 1) 各种语言都没有宿主回退：缺 owner 一律拒绝
    for language in ("python", "node", "c", "cpp", "java"):
        with pytest.raises(execution.ExecutionDenied):
            execution.run_task(
                execution.TaskSpec(owner=None, language=language, path="hello.py")
            )
    # 空白、非正整数、带路径成分的 owner 同样拒绝（owner 只来自服务端登录态）
    for bad in ("", "   ", "alice", "../1001", "/root/1001", 0, -5):
        with pytest.raises(execution.ExecutionDenied):
            execution.run_task(
                execution.TaskSpec(owner=bad, language="python", path="hello.py")
            )

    # 2) 走公开工具入口也一样：拒绝，而且真的没在共享目录执行过
    shared = sandbox.WORKSPACE
    marker = os.path.join(shared, "ran.marker")
    _write(os.path.join(shared, "hello.py"), "open(%r, 'w').write('x')\n" % marker)
    text = runner.run_code("hello.py")
    assert "身份" in text
    assert not os.path.exists(marker)

    # 3) 身份、运行目录、角色只能由服务端构造，TaskSpec 里不允许出现这些入口
    fields = {f.name for f in dataclasses.fields(execution.TaskSpec)}
    forbidden = {
        "role", "roles", "uid", "gid", "cwd", "root", "host_path",
        "command", "shell", "argv",
    }
    assert not fields & forbidden, f"TaskSpec 暴露了模型可传的提权字段：{fields & forbidden}"
    with pytest.raises(TypeError):
        execution.TaskSpec(owner=ALICE, language="python", path="a.py", role="admin")


def _marker_process(marker):
    """本机（宿主）进程表里有没有带着 marker 的命令行——用来确认整组回收。"""
    needle = marker.encode()
    try:
        pids = os.listdir("/proc")
    except OSError:
        return False
    for pid in pids:
        if not pid.isdigit():
            continue
        try:
            with open(f"/proc/{pid}/cmdline", "rb") as fh:
                if needle in fh.read():
                    return True
        except OSError:
            continue
    return False


CPP_PROGRAM = r"""
#include <iostream>
#include <unistd.h>

int main() {
    std::cout << "cpp_uid=" << (int) getuid() << "\n";
    std::cout << "hello-isolated" << "\n";
    return 0;
}
"""

# 直接走 execution.run_task（服务端底层接口）做安全探针：这条路径不经过
# run_code 的静态扫描器，用来单独验证隔离边界本身，而不是放松扫描器。
ISOLATION_PROBE = r'''
import os
import socket

HOST_SECRET = r"@HOST@"
print("isolated_uid=%d" % os.getuid())
print("isolated_shadow=%s" % ("open" if os.path.exists("/etc/shadow") else "denied"))
print("isolated_host=%s" % ("visible" if os.path.exists(HOST_SECRET) else "missing"))
print("isolated_secret=%s" % ("leaked" if os.environ.get("DEEPSEEK_API_KEY") else "absent"))
sock = socket.socket()
try:
    sock.settimeout(2)
    sock.connect(("1.1.1.1", 443))
    print("isolated_offline=no")
except OSError:
    print("isolated_offline=yes")
finally:
    sock.close()
open("result.txt", "w").write("written-inside-isolation")
'''


def test_compile_and_skills_isolated(tmp_path, monkeypatch):
    """编译和技能脚本都要在同一套隔离里跑：非 root、宿主不可见、离线、可回写。"""
    base = _enable_isolation(monkeypatch, tmp_path)
    _require_isolation()

    host_secret = tmp_path / "host-secret.txt"
    host_secret.write_text("HOST-SECRET-VALUE", encoding="utf-8")
    monkeypatch.setenv("DEEPSEEK_API_KEY", "sk-should-not-leak")

    alice_root = sandbox.user_workspace(ALICE)

    # 1) 普通代码走 runner：C++ 先编译再运行（不放松 _codescan，用安全程序）
    _write(os.path.join(alice_root, "main.cpp"), CPP_PROGRAM)
    sandbox.set_owner(ALICE)
    try:
        out = runner.run_code("main.cpp", timeout=60)
    finally:
        sandbox.set_owner(None)
    assert "hello-isolated" in out
    assert "cpp_uid=0\n" not in out
    assert int(re.search(r"cpp_uid=(\d+)", out).group(1)) != 0

    # 2) 底层隔离边界：技能脚本（trusted，不经过 run_code 静态扫描）
    probe_path = _write(
        os.path.join(sandbox.WORKSPACE, "skills", "demo", "probe.py"),
        ISOLATION_PROBE.replace("@HOST@", str(host_secret)),
    )
    assert os.path.isfile(probe_path)
    result = execution.run_task(
        execution.TaskSpec(
            owner=ALICE,
            language="python",
            path="skills/demo/probe.py",
            skill_script=True,
            timeout=60,
        )
    )
    assert result.exit_code == 0, result.output
    assert result.timed_out is False
    assert "isolated_uid=0\n" not in result.output
    probe_uid = int(re.search(r"isolated_uid=(\d+)", result.output).group(1))
    assert probe_uid != 0
    assert "isolated_shadow=denied" in result.output
    assert "isolated_host=missing" in result.output
    assert "isolated_secret=absent" in result.output
    assert "sk-should-not-leak" not in result.output
    assert "isolated_offline=yes" in result.output

    # 可信侧安全回写：隔离内写的文件落到本人工作区，属主仍是服务端 root
    copied = os.path.join(alice_root, "result.txt")
    assert os.path.isfile(copied)
    assert _read(copied) == "written-inside-isolation"
    if os.geteuid() == 0:
        assert os.stat(copied).st_uid == 0

    # 3) 普通用户和管理员身份都不继承宿主 root，且各自是独立的非特权 UID
    uids = {}
    for who in (ALICE, ADMIN):
        _write(
            os.path.join(sandbox.user_workspace(who), "whoami.py"),
            "import os\nprint('who_uid=%d' % os.getuid())\n",
        )
        sandbox.set_owner(who)
        try:
            text = runner.run_code("whoami.py")
        finally:
            sandbox.set_owner(None)
        uids[who] = int(re.search(r"who_uid=(\d+)", text).group(1))
    assert all(uid != 0 for uid in uids.values())
    assert len(set(uids.values())) == 2

    # 4) 技能脚本走 runner：同一隔离里可用子进程，带 DSH_SKILL_SCRIPT 信任标记
    _write(
        os.path.join(sandbox.WORKSPACE, "skills", "demo", "skill_probe.py"),
        "import os\n"
        "import subprocess\n"
        "import sys\n"
        "print('skill_env=%s' % os.environ.get('DSH_SKILL_SCRIPT', ''))\n"
        "print('skill_uid=%d' % os.getuid())\n"
        "child = subprocess.run([sys.executable, '-c', \"print('skill_child=ok')\"],"
        " capture_output=True, text=True)\n"
        "print(child.stdout.strip())\n",
    )
    sandbox.set_owner(ALICE)
    try:
        out = runner.run_code("skills/demo/skill_probe.py")
    finally:
        sandbox.set_owner(None)
    assert "skill_env=1" in out
    assert "skill_child=ok" in out
    assert int(re.search(r"skill_uid=(\d+)", out).group(1)) != 0

    # 每任务临时副本用完就回收，不在副本区留垃圾
    assert os.listdir(base) == []


def test_cancel_reaps_children(tmp_path, monkeypatch):
    """后台任务取消时必须杀掉整组（含它拉起的子进程），不能只断客户端。"""
    _enable_isolation(monkeypatch, tmp_path)
    _require_isolation()

    marker = "taffy-cancel-marker-" + uuid.uuid4().hex
    _write(
        os.path.join(sandbox.WORKSPACE, "skills", "demo", "sleeper.py"),
        "import subprocess\n"
        "import sys\n"
        "import time\n"
        f"subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(120) # {marker}'])\n"
        "print('child_started', flush=True)\n"
        "time.sleep(120)\n",
    )

    # job 归属创建时的 owner；job_kill / job_output 也必须在同一 owner 下调用，
    # 否则会被 jobs 的 owner 校验拦成“找不到后台任务”。
    sandbox.set_owner(CANCEL_USER)
    job_id = None
    try:
        receipt = json.loads(
            runner.run_code("skills/demo/sleeper.py", timeout=60, background=True)
        )
        job_id = receipt["job_id"]

        deadline = time.monotonic() + 30
        while time.monotonic() < deadline and not _marker_process(marker):
            time.sleep(0.2)
        assert _marker_process(marker), "隔离任务没有启动子进程，无法验证回收"

        reply = jobs.job_kill(job_id)
        assert job_id in reply or "终止" in reply
        assert "请求" in reply       # 只报告“已请求取消”，不虚称已经终止

        deadline = time.monotonic() + 10
        while time.monotonic() < deadline and _marker_process(marker):
            time.sleep(0.2)
        assert not _marker_process(marker), "取消后子进程仍存活：没有整组回收"

        deadline = time.monotonic() + 10
        while True:
            text = jobs.job_output(job_id)
            if "running" not in text or time.monotonic() > deadline:
                break
            time.sleep(0.2)
        assert "running" not in text
    finally:
        if job_id:
            jobs.job_kill(job_id, "cleanup")
        sandbox.set_owner(None)


# ---------------- 本机（无 root / 无 systemd）可跑的单元用例 ----------------

def test_mountinfo_parser_handles_variable_optional_fields():
    """mountinfo 的可选字段数量可变，fstype 必须按 '-' 分隔符定位（不能写死 parts[7]）。"""
    line = (
        "45 35 0:40 / /var/lib/taffy-exec rw,nosuid,nodev shared:3 master:2 "
        "- tmpfs tmpfs rw,size=524288k,mode=700"
    )
    entry = execution._parse_mountinfo(line)
    assert entry is not None
    assert entry["point"] == "/var/lib/taffy-exec"
    assert entry["fstype"] == "tmpfs"
    assert entry["source"] == "tmpfs"
    assert "size=524288k" in entry["super"]

    no_optional = "46 35 0:41 / /data rw,relatime - ext4 /dev/sdb1 rw,errors=remount-ro"
    entry = execution._parse_mountinfo(no_optional)
    assert entry["fstype"] == "ext4"
    assert entry["super"] == "rw,errors=remount-ro"

    assert execution._parse_mountinfo("bad line") is None
    assert execution._parse_mountinfo("46 35 0:41 / /data rw - tmpfs") is None


def test_write_all_loops_on_short_writes(tmp_path, monkeypatch):
    """os.write 短写时必须循环写满，不能悄悄截断。"""
    real_write = os.write
    calls = {"count": 0}

    def fake_write(fd, data):
        calls["count"] += 1
        return real_write(fd, memoryview(data)[:3])

    payload = b"short-write-check" * 5
    path = tmp_path / "out.bin"
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        monkeypatch.setattr(execution.os, "write", fake_write)
        execution._write_all(fd, payload)
    finally:
        os.close(fd)
    assert path.read_bytes() == payload
    assert calls["count"] > 1


def test_writeback_does_not_resurrect_concurrently_deleted_file(tmp_path):
    """基线里有、宿主上被并发删掉的文件：回写要冲突，不能把旧副本复活。"""
    user_root = tmp_path / "user"
    user_root.mkdir()
    src = tmp_path / "src.txt"
    src.write_text("isolated copy", encoding="utf-8")
    stale_digest = hashlib.sha256(b"original-host-content").hexdigest()
    outcome = execution._apply_write(str(user_root), str(src), "gone.txt", stale_digest)
    assert outcome == "conflict"
    assert not (user_root / "gone.txt").exists()


def test_writeback_incomplete_scan_writes_nothing(tmp_path):
    """结果目录扫描不完整（超限 / 稀疏文件）时：不写任何文件、也不推断删除。"""
    user_root = tmp_path / "user"
    user_root.mkdir()
    victim = user_root / "keep.txt"
    victim.write_text("user data", encoding="utf-8")
    work = tmp_path / "work"
    work.mkdir()
    (work / "new.txt").write_text("不应被写回", encoding="utf-8")
    huge = work / "huge.bin"
    fd = os.open(huge, os.O_WRONLY | os.O_CREAT, 0o600)
    try:
        os.ftruncate(fd, execution.WRITE_BACK_LIMIT_BYTES + 1)
    finally:
        os.close(fd)
    baseline = {"keep.txt": hashlib.sha256(b"user data").hexdigest()}
    notes = execution._write_back(str(user_root), str(work), baseline, set())
    assert victim.exists()
    assert victim.read_text(encoding="utf-8") == "user data"
    assert not (user_root / "new.txt").exists()
    assert any("未回写任何文件" in note for note in notes)


def test_writeback_write_failure_blocks_deletions(tmp_path, monkeypatch):
    """写入没全部成功时，不允许继续删原文件。"""
    user_root = tmp_path / "user"
    user_root.mkdir()
    victim = user_root / "keep.txt"
    victim.write_text("keep", encoding="utf-8")
    work = tmp_path / "work"
    work.mkdir()
    (work / "new.txt").write_text("new data", encoding="utf-8")
    baseline = {"keep.txt": hashlib.sha256(b"keep").hexdigest()}
    monkeypatch.setattr(execution, "_apply_write", lambda *a, **k: "conflict")
    notes = execution._write_back(str(user_root), str(work), baseline, set())
    assert victim.exists()
    assert any("未全部成功" in note for note in notes)


def test_writeback_multi_file_success(tmp_path):
    """多文件全部成功才一起回写。"""
    user_root = tmp_path / "user"
    user_root.mkdir()
    (user_root / "a.txt").write_text("A1", encoding="utf-8")
    work = tmp_path / "work"
    work.mkdir()
    (work / "a.txt").write_text("A2", encoding="utf-8")
    (work / "b.txt").write_text("B-new", encoding="utf-8")
    baseline = {"a.txt": hashlib.sha256(b"A1").hexdigest()}
    notes = execution._write_back(str(user_root), str(work), baseline, set())
    assert (user_root / "a.txt").read_text(encoding="utf-8") == "A2"
    assert (user_root / "b.txt").read_text(encoding="utf-8") == "B-new"
    assert any("回写 2 个文件" in note for note in notes)


def test_writeback_conflict_rejects_entire_batch(tmp_path):
    """任一候选在宿主被并发修改：整批拒绝，一个文件都不写。"""
    user_root = tmp_path / "user"
    user_root.mkdir()
    (user_root / "a.txt").write_text("用户新编辑", encoding="utf-8")
    work = tmp_path / "work"
    work.mkdir()
    (work / "a.txt").write_text("A-isolated", encoding="utf-8")
    (work / "b.txt").write_text("B-new", encoding="utf-8")
    baseline = {"a.txt": hashlib.sha256(b"A-old").hexdigest()}
    notes = execution._write_back(str(user_root), str(work), baseline, set())
    assert (user_root / "a.txt").read_text(encoding="utf-8") == "用户新编辑"
    assert not (user_root / "b.txt").exists()
    assert any("未回写" in note for note in notes)


def test_writeback_deletion_conflict_rejects_entire_batch(tmp_path):
    """删除前预检失败：整批拒绝，不写新文件也不删旧文件。"""
    user_root = tmp_path / "user"
    user_root.mkdir()
    (user_root / "gone.txt").write_text("用户改过", encoding="utf-8")
    work = tmp_path / "work"
    work.mkdir()
    (work / "new.txt").write_text("N", encoding="utf-8")
    baseline = {"gone.txt": hashlib.sha256(b"old").hexdigest()}
    notes = execution._write_back(str(user_root), str(work), baseline, set())
    assert (user_root / "gone.txt").exists()
    assert not (user_root / "new.txt").exists()
    assert any("未回写" in note for note in notes)


def test_isolation_forced_under_systemd_service(monkeypatch):
    """有 INVOCATION_ID 的 systemd 服务强制隔离；普通开发进程才看显式开关。"""
    monkeypatch.delenv("TAFFY_EXEC_MODE", raising=False)
    monkeypatch.setenv("INVOCATION_ID", "test-invocation")
    assert execution.isolation_enabled() is True
    monkeypatch.setenv("TAFFY_EXEC_MODE", "typo-mode")
    assert execution.isolation_enabled() is True

    monkeypatch.delenv("INVOCATION_ID", raising=False)
    monkeypatch.delenv("TAFFY_EXEC_MODE", raising=False)
    assert execution.isolation_enabled() is False
    monkeypatch.setenv("TAFFY_EXEC_MODE", "typo-mode")
    assert execution.isolation_enabled() is False


def test_uid_registry_corruption_fails_closed(tmp_path, monkeypatch):
    """注册表损坏时必须拒绝，不能清空重建。"""
    monkeypatch.setenv("TAFFY_EXEC_UID_MIN", "200000")
    monkeypatch.setenv("TAFFY_EXEC_UID_MAX", "200009")
    registry = tmp_path / "uids.json"
    monkeypatch.setenv("TAFFY_EXEC_UID_REGISTRY", str(registry))
    registry.write_text("not-json", encoding="utf-8")
    before = registry.read_bytes()
    with pytest.raises(execution.ExecutionUnavailable):
        execution._assign_uid("1001")
    assert registry.read_bytes() == before


def test_uid_registry_duplicate_or_out_of_range_fails_closed(tmp_path, monkeypatch):
    """重复 UID / 越界 UID 都视为损坏：拒绝且不改写注册表。"""
    monkeypatch.setenv("TAFFY_EXEC_UID_MIN", "200000")
    monkeypatch.setenv("TAFFY_EXEC_UID_MAX", "200009")
    registry = tmp_path / "uids.json"
    monkeypatch.setenv("TAFFY_EXEC_UID_REGISTRY", str(registry))
    registry.write_text(
        json.dumps({"owners": {"1001": 200000, "1002": 200000}}), encoding="utf-8")
    before = registry.read_bytes()
    with pytest.raises(execution.ExecutionUnavailable):
        execution._assign_uid("1003")
    assert registry.read_bytes() == before

    registry.write_text(json.dumps({"owners": {"1001": 999999}}), encoding="utf-8")
    before = registry.read_bytes()
    with pytest.raises(execution.ExecutionUnavailable):
        execution._assign_uid("1001")
    assert registry.read_bytes() == before


def test_unit_properties_hardening_and_stable_signature(tmp_path):
    """加固属性齐全；_unit_properties 保持 4 参数签名（其它子代理依赖）。"""
    staging = tmp_path / "task"
    root = staging / "root"
    properties = execution._unit_properties(str(staging), str(root), ["/usr"], 30)
    text = "\n".join(properties)
    assert "RootDirectory=" + str(root) in text
    assert "ProtectKernelTunables=yes" in text
    assert "ProtectKernelModules=yes" in text
    assert "ProtectKernelLogs=yes" in text
    assert "RestrictRealtime=yes" in text
    assert "RestrictAddressFamilies=AF_UNIX AF_INET AF_INET6" in text
    assert "LimitFSIZE=128M" in text


def test_bind_specs_ignores_arbitrary_env_binds(monkeypatch):
    """不再支持 TAFFY_EXEC_RO_BINDS 这类任意宿主路径注入。"""
    monkeypatch.setenv("TAFFY_EXEC_RO_BINDS", "/etc:/opt/host-secret")
    specs = execution._bind_specs(None)
    sources = [src for src, _dest in specs]
    assert "/etc" not in sources
    assert "/opt/host-secret" not in sources


# ---------------- 真实隔离实例上的补充集成用例 ----------------

def test_node_and_java_isolated(tmp_path, monkeypatch):
    """普通 Node 和 Java 在隔离里可编译 / 运行，且都是非 root。"""
    _enable_isolation(monkeypatch, tmp_path)
    _require_isolation()
    root = sandbox.user_workspace(ALICE)
    _write(
        os.path.join(root, "hello.js"),
        "console.log('hello-node uid=' + process.getuid());\n",
    )
    _write(
        os.path.join(root, "Main.java"),
        "public class Main {\n"
        "    public static void main(String[] args) {\n"
        "        System.out.println(\"hello-java\");\n"
        "    }\n"
        "}\n",
    )
    sandbox.set_owner(ALICE)
    try:
        node_out = runner.run_code("hello.js", timeout=60)
        java_out = runner.run_code("Main.java", timeout=60)
    finally:
        sandbox.set_owner(None)
    assert "hello-node" in node_out
    assert int(re.search(r"uid=(\d+)", node_out).group(1)) != 0
    assert "hello-java" in java_out
    assert "编译通过" in java_out


def test_compile_failure_exposes_stderr(tmp_path, monkeypatch):
    """编译失败的 stderr 必须回流给模型（验证 --pipe 的 stderr 合并）。"""
    _enable_isolation(monkeypatch, tmp_path)
    _require_isolation()
    root = sandbox.user_workspace(ALICE)
    _write(os.path.join(root, "bad.cpp"), "int main() { this is not cpp; }\n")
    sandbox.set_owner(ALICE)
    try:
        out = runner.run_code("bad.cpp", timeout=60)
    finally:
        sandbox.set_owner(None)
    assert "编译失败" in out
    assert "error:" in out, f"编译器的 stderr 没并进输出：{out!r}"


def test_timeout_and_output_limit_do_not_write_back(tmp_path, monkeypatch):
    """超时 / 输出超限的任务不把半成品副本写回用户工作区。"""
    base = _enable_isolation(monkeypatch, tmp_path)
    _require_isolation()
    root = sandbox.user_workspace(ALICE)
    _write(
        os.path.join(root, "slow.py"),
        "import time\nopen('slow.txt', 'w').write('x')\ntime.sleep(30)\n",
    )
    _write(
        os.path.join(root, "flood.py"),
        "open('flood.txt', 'w').write('x')\nwhile True:\n    print('x' * 1024)\n",
    )
    sandbox.set_owner(ALICE)
    try:
        slow_out = runner.run_code("slow.py", timeout=2)
        flood_out = runner.run_code("flood.py", timeout=10)
    finally:
        sandbox.set_owner(None)
    assert "运行超时" in slow_out
    assert "输出超过" in flood_out and "256KB" in flood_out
    assert not os.path.exists(os.path.join(root, "slow.txt"))
    assert not os.path.exists(os.path.join(root, "flood.txt"))
    assert os.listdir(base) == []


def test_single_owner_concurrency_denied(tmp_path, monkeypatch):
    """同一用户已有任务在跑时，第二个执行请求要排队超时后明确拒绝，不能并发。"""
    _enable_isolation(monkeypatch, tmp_path)
    _require_isolation()
    monkeypatch.setenv("TAFFY_EXEC_QUEUE_SECONDS", "1")
    root = sandbox.user_workspace(ALICE)
    _write(os.path.join(root, "hello.py"), "print('hello')\n")
    sandbox.set_owner(ALICE)
    lock = execution._acquire_slot(str(ALICE))
    try:
        out = runner.run_code("hello.py")
    finally:
        execution._release_slot(lock)
        sandbox.set_owner(None)
    assert "繁忙" in out


def test_task_staging_mount_and_release_isolated(tmp_path, monkeypatch):
    """每任务独立 tmpfs：挂载参数正确、退出后可靠卸载且不 rm 仍挂载的树。"""
    _enable_isolation(monkeypatch, tmp_path)
    _require_isolation()
    holder = {}
    with execution.task_staging(str(ALICE)) as staging:
        holder["path"] = staging.path
        assert staging.uid != 0
        entry = execution._mount_entry(staging.path)
        assert entry is not None
        assert entry["point"] == os.path.realpath(staging.path)
        assert entry["fstype"] == "tmpfs"
        blob = (entry["options"] + "," + entry["super"]).lower()
        assert "nodev" in blob and "nosuid" in blob
        assert "size=196608k" in blob or "size=192m" in blob
        assert "nr_inodes=30000" in blob
        with open(os.path.join(staging.work, "probe.txt"), "w", encoding="utf-8") as fh:
            fh.write("x")
        assert os.path.isfile(os.path.join(staging.work, "probe.txt"))
        task_path = staging.path
    assert not os.path.exists(task_path)
    entry = execution._mount_entry(task_path)
    assert entry is None or entry["point"] != os.path.realpath(task_path)


def test_cross_user_and_multi_file_isolated(tmp_path, monkeypatch):
    """隔离里看不到别的用户工作区；一次写多个文件全部回写到本人目录。"""
    _enable_isolation(monkeypatch, tmp_path)
    _require_isolation()
    alice_root = pathlib.Path(sandbox.user_workspace(ALICE))
    secret = alice_root / "alice-secret.txt"
    _write(str(secret), "ALICE-SECRET")
    _write(
        os.path.join(sandbox.WORKSPACE, "skills", "demo", "cross.py"),
        (
            "import os\n"
            "paths = ('/users/@ALICE_ID@/alice-secret.txt',\n"
            "         '/work/../users/@ALICE_ID@/alice-secret.txt',\n"
            "         '/work/../@ALICE_ID@/alice-secret.txt',\n"
            "         '/alice-secret.txt', '/work/alice-secret.txt',\n"
            "         r'@HOST_SECRET@')\n"
            "print('alice_visible=%s' % ('yes' if any(os.path.exists(p) for p in paths) else 'no'))\n"
            "for name, text in (('a.txt', 'A'), ('b.txt', 'B'), ('c.txt', 'C')):\n"
            "    open(name, 'w').write(text)\n"
        ).replace("@HOST_SECRET@", str(secret)).replace("@ALICE_ID@", str(ALICE)),
    )
    result = execution.run_task(
        execution.TaskSpec(
            owner=ADMIN,
            language="python",
            path="skills/demo/cross.py",
            skill_script=True,
            timeout=60,
        )
    )
    assert result.exit_code == 0, result.output
    assert "alice_visible=no" in result.output
    bob_root = pathlib.Path(sandbox.user_workspace(ADMIN))
    for name, text in (("a.txt", "A"), ("b.txt", "B"), ("c.txt", "C")):
        assert (bob_root / name).read_text(encoding="utf-8") == text
    assert secret.read_text(encoding="utf-8") == "ALICE-SECRET"
    assert not (alice_root / "a.txt").exists()


# ---------------- Task-40：身份 / 策略 / 联网范围 ----------------


def _set_role_network(level="basic", admin_level="extended"):
    execution_policy.admin_update(
        _ADMIN_ACCOUNT["id"],
        {"role_defaults": {"user": {"network": level}, "admin": {"network": admin_level}}},
    )


def _require_test_network():
    if os.environ.get("TAFFY_EXEC_TEST_NETWORK", "") != "1":
        pytest.skip("公网联网集成用例需显式 opt-in：TAFFY_EXEC_TEST_NETWORK=1")


def test_effective_network_detection(tmp_path):
    """默认自动识别 Python / Node 的网络库；编译语言 / 技能 / 显式关闭都不联网。"""
    def make(name, text):
        path = tmp_path / name
        path.write_text(text, encoding="utf-8")
        return str(path)

    plain = make("plain.py", "print('hi')\n")
    net = make("net.py", "import urllib.request\nprint('x')\n")
    sock = make("sock.py", "import socket\nprint('x')\n")
    node_net = make("net.js", "const https = require('https');\n")
    node_plain = make("plain.js", "console.log('hi');\n")
    c_src = make("main.c", "int main(void){return 0;}\n")

    assert execution.effective_network(plain, "python", False, None) is False
    assert execution.effective_network(net, "python", False, None) is True
    assert execution.effective_network(sock, "python", False, None) is True
    assert execution.effective_network(node_net, "node", False, None) is True
    assert execution.effective_network(node_plain, "node", False, None) is False
    # 显式 network=False：就是不联网，运行时由审计钩子拒绝网络动作
    assert execution.effective_network(net, "python", False, False) is False
    # 编译语言 / 技能脚本不能申请联网，显式 true 一律拒绝
    with pytest.raises(execution.ExecutionDenied):
        execution.effective_network(c_src, "c", False, True)
    with pytest.raises(execution.ExecutionDenied):
        execution.effective_network(net, "python", True, True)
    # 非法类型（模型乱传）也拒绝，不按 truthy 处理
    with pytest.raises(execution.ExecutionDenied):
        execution.effective_network(net, "python", False, "yes")


def test_network_copy_scope_root_script_only(tmp_path):
    """工作区根脚本联网时只复制脚本本身，其他已有文件既看不到也不会被回写。"""
    user_root = tmp_path / "user"
    user_root.mkdir()
    (user_root / "keep.txt").write_text("KEEP", encoding="utf-8")
    (user_root / "data").mkdir()
    (user_root / "data" / "secret.txt").write_text("SECRET", encoding="utf-8")
    script = user_root / "main.py"
    script.write_text("print('hi')\n", encoding="utf-8")
    work = tmp_path / "work"
    work.mkdir()

    baseline, stats = execution._copy_network_project(
        str(user_root), str(script), "main.py", str(work), os.getuid(), os.getuid()
    )
    assert sorted(os.listdir(work)) == ["main.py"]
    assert baseline == {}
    assert stats["entries"] == 1


def test_network_copy_scope_subdir_excludes_secrets_and_links(tmp_path):
    """脚本在子目录时只复制该目录，保持相对路径，排除 .git / 密钥 / 链接。"""
    user_root = tmp_path / "user"
    proj = user_root / "proj"
    proj.mkdir(parents=True)
    (proj / "main.py").write_text("print('hi')\n", encoding="utf-8")
    (proj / "data.txt").write_text("DATA", encoding="utf-8")
    (proj / ".git").mkdir()
    (proj / ".git" / "config").write_text("url=https://user:secret@internal", encoding="utf-8")
    (proj / "key.pem").write_text("SECRET", encoding="utf-8")
    (proj / "id_rsa").write_text("SECRET", encoding="utf-8")
    os.symlink("main.py", str(proj / "link.py"))
    work = tmp_path / "work"
    work.mkdir()

    baseline, _stats = execution._copy_network_project(
        str(user_root), str(proj / "main.py"), "proj/main.py", str(work),
        os.getuid(), os.getuid(),
    )
    # 父目录就是项目根：副本直接落在 work 根，项目内相对路径保持不变
    assert os.path.isfile(work / "main.py")
    assert (work / "data.txt").read_text(encoding="utf-8") == "DATA"
    assert not (work / ".git").exists()
    assert not (work / "key.pem").exists()
    assert not (work / "id_rsa").exists()
    assert not (work / "link.py").exists()
    assert set(baseline) == {"main.py", "data.txt"}


def test_run_task_checks_policy_before_any_path(tmp_path, monkeypatch):
    """策略禁止 run_code 时，必须在 safe_path 之前就拒绝（不能先解析用户路径）。"""
    _enable_isolation(monkeypatch, tmp_path)
    execution_policy.admin_update(
        _ADMIN_ACCOUNT["id"],
        {"user_id": ALICE, "override": {"run_code": False}},
    )

    def boom(*args, **kwargs):
        raise AssertionError("策略未通过时不允许解析路径")

    monkeypatch.setattr(sandbox, "safe_path", boom)
    with pytest.raises(execution.ExecutionDenied):
        execution.run_task(
            execution.TaskSpec(owner=ALICE, language="python", path="hello.py")
        )
    sandbox.set_owner(ALICE)
    try:
        out = runner.run_code("hello.py")
    finally:
        sandbox.set_owner(None)
    assert "安全拦截" in out
    assert "执行" in out or "权限" in out


def test_run_task_rechecks_after_lock_and_releases_on_denial(tmp_path, monkeypatch):
    """拿并发锁后必须重新查库；复核失败要拒绝并释放锁（不能锁泄漏）。"""
    _enable_isolation(monkeypatch, tmp_path)
    monkeypatch.setenv("TAFFY_EXEC_QUEUE_SECONDS", "1")
    script = _write(os.path.join(sandbox.WORKSPACE, "hello.py"), "print('hi')\n")
    monkeypatch.setattr(execution, "probe", lambda: (True, ""))
    monkeypatch.setattr(
        execution, "_resolve_source",
        lambda spec, owner_key, language: (script, "hello.py", False),
    )
    real_acquire = execution._acquire_slot

    def acquire_then_revoke(owner):
        lock = real_acquire(owner)
        auth.set_ban(ALICE, minutes=10)
        return lock

    monkeypatch.setattr(execution, "_acquire_slot", acquire_then_revoke)
    with pytest.raises(execution.ExecutionDenied):
        execution.run_task(
            execution.TaskSpec(owner=ALICE, language="python", path="hello.py")
        )
    # 锁必须已释放：同一个 owner 再拿一次不能“繁忙”
    lock = real_acquire(str(ALICE))
    execution._release_slot(lock)


def test_lock_released_when_user_workspace_fails(tmp_path, monkeypatch):
    """取锁后 user_workspace 抛异常（如 users 目录被换成链接）也不能泄漏并发锁。"""
    _enable_isolation(monkeypatch, tmp_path)
    monkeypatch.setenv("TAFFY_EXEC_QUEUE_SECONDS", "1")
    script = _write(os.path.join(sandbox.WORKSPACE, "hello.py"), "print('hi')\n")
    monkeypatch.setattr(execution, "probe", lambda: (True, ""))
    monkeypatch.setattr(
        execution, "_resolve_source",
        lambda spec, owner_key, language: (script, "hello.py", False),
    )

    def boom(*args, **kwargs):
        raise ValueError("users 目录是链接，拒绝访问用户工作区")

    monkeypatch.setattr(sandbox, "user_workspace", boom)
    with pytest.raises(ValueError):
        execution.run_task(
            execution.TaskSpec(owner=ALICE, language="python", path="hello.py")
        )
    lock = execution._acquire_slot(str(ALICE))
    execution._release_slot(lock)


def test_root_script_network_scope_only_itself(tmp_path, monkeypatch):
    """联网根脚本：隔离里只看得到脚本自己，新增输出正常回写。"""
    base = _enable_isolation(monkeypatch, tmp_path)
    _require_isolation()
    _set_role_network("basic")
    alice_root = pathlib.Path(sandbox.user_workspace(ALICE))
    (alice_root / "keep.txt").write_text("KEEP", encoding="utf-8")
    (alice_root / "data").mkdir()
    (alice_root / "data" / "secret.txt").write_text("SECRET", encoding="utf-8")
    _write(
        str(alice_root / "scope.py"),
        "import os\n"
        "print('visible=' + ','.join(sorted(os.listdir('.'))))\n"
        "open('out.txt', 'w').write('NEW')\n",
    )

    sandbox.set_owner(ALICE)
    try:
        out = runner.run_code("scope.py", network=True)
    finally:
        sandbox.set_owner(None)
    assert "visible=scope.py" in out, out
    assert (alice_root / "out.txt").read_text(encoding="utf-8") == "NEW"
    assert (alice_root / "keep.txt").read_text(encoding="utf-8") == "KEEP"
    assert os.listdir(base) == []


def test_root_script_network_cannot_overwrite_existing_file(tmp_path, monkeypatch):
    """联网根脚本不能覆盖工作区已有文件：回写按冲突整批拒绝。"""
    _enable_isolation(monkeypatch, tmp_path)
    _require_isolation()
    _set_role_network("basic")
    alice_root = pathlib.Path(sandbox.user_workspace(ALICE))
    (alice_root / "keep.txt").write_text("KEEP", encoding="utf-8")
    _write(
        str(alice_root / "overwrite.py"),
        "open('keep.txt', 'w').write('OVERWRITE')\nprint('done')\n",
    )

    sandbox.set_owner(ALICE)
    try:
        out = runner.run_code("overwrite.py", network=True)
    finally:
        sandbox.set_owner(None)
    assert (alice_root / "keep.txt").read_text(encoding="utf-8") == "KEEP"
    assert "done" in out
    assert "冲突" in out or "未回写" in out, out


def test_network_subdir_project_layout_and_secrets(tmp_path, monkeypatch):
    """联网子目录脚本：只挂当前项目副本，保持相对路径，排除 .git / 密钥。"""
    base = _enable_isolation(monkeypatch, tmp_path)
    _require_isolation()
    _set_role_network("basic")
    alice_root = pathlib.Path(sandbox.user_workspace(ALICE))
    proj = alice_root / "proj"
    proj.mkdir(parents=True)
    _write(
        str(proj / "main.py"),
        "import os\n"
        "print('files=' + ','.join(sorted(os.listdir('.'))))\n"
        "print('data=' + open('data.txt').read())\n"
        "print('git=' + str(os.path.exists('.git')))\n"
        "print('pem=' + str(os.path.exists('key.pem')))\n"
        "open('out.txt', 'w').write('OUT')\n",
    )
    (proj / "data.txt").write_text("DATA", encoding="utf-8")
    (proj / ".git").mkdir()
    (proj / ".git" / "config").write_text("url=https://user:secret@internal", encoding="utf-8")
    (proj / "key.pem").write_text("SECRET", encoding="utf-8")

    sandbox.set_owner(ALICE)
    try:
        out = runner.run_code("proj/main.py", network=True)
    finally:
        sandbox.set_owner(None)
    assert "data=DATA" in out, out
    assert "git=False" in out
    assert "pem=False" in out
    assert (proj / "out.txt").read_text(encoding="utf-8") == "OUT"
    assert (proj / "key.pem").read_text(encoding="utf-8") == "SECRET"
    assert not (alice_root / "out.txt").exists()
    assert os.listdir(base) == []


def test_network_off_denies_script_using_network(tmp_path, monkeypatch):
    """角色默认网络 off：会自动请求联网的脚本被明确拒绝，不回退宿主直连。"""
    _enable_isolation(monkeypatch, tmp_path)
    _require_isolation()
    alice_root = sandbox.user_workspace(ALICE)
    _write(
        os.path.join(alice_root, "net.py"),
        "import urllib.request\n"
        "print(urllib.request.urlopen('https://pypi.org/', timeout=10).status)\n",
    )
    sandbox.set_owner(ALICE)
    try:
        out = runner.run_code("net.py")
    finally:
        sandbox.set_owner(None)
    assert "安全拦截" in out, out
    assert "网络" in out or "联网" in out


def test_network_false_keeps_offline_and_blocks_direct_connection(tmp_path, monkeypatch):
    """network=false 时保持离线：脚本想直连会被审计钩子拒绝（不偷偷直连）。"""
    _enable_isolation(monkeypatch, tmp_path)
    _require_isolation()
    _set_role_network("basic")
    alice_root = sandbox.user_workspace(ALICE)
    _write(
        os.path.join(alice_root, "direct.py"),
        "import socket\n"
        "s = socket.socket()\n"
        "s.settimeout(2)\n"
        "try:\n"
        "    s.connect(('1.1.1.1', 443))\n"
        "    print('connected')\n"
        "except OSError as exc:\n"
        "    print('blocked:%s' % exc)\n",
    )
    sandbox.set_owner(ALICE)
    try:
        out = runner.run_code("direct.py", network=False)
    finally:
        sandbox.set_owner(None)
    assert "connected" not in out
    assert "安全拦截" in out, out


def test_network_enabled_still_blocks_direct_connection(tmp_path, monkeypatch):
    """联网开启也只给回环代理：脚本自己直连公网仍被拒绝。"""
    _enable_isolation(monkeypatch, tmp_path)
    _require_isolation()
    _set_role_network("basic")
    alice_root = sandbox.user_workspace(ALICE)
    _write(
        os.path.join(alice_root, "direct.py"),
        "import socket\n"
        "s = socket.socket()\n"
        "s.settimeout(2)\n"
        "try:\n"
        "    s.connect(('1.1.1.1', 443))\n"
        "    print('connected')\n"
        "except OSError as exc:\n"
        "    print('blocked:%s' % exc)\n",
    )
    sandbox.set_owner(ALICE)
    try:
        out = runner.run_code("direct.py", network=True)
    finally:
        sandbox.set_owner(None)
    assert "connected" not in out
    assert "安全拦截" in out, out


def test_network_disallowed_domain_denied(tmp_path, monkeypatch):
    """未授权域名由宿主出口拒绝（不需要真正出公网）。"""
    _enable_isolation(monkeypatch, tmp_path)
    _require_isolation()
    _set_role_network("basic")
    alice_root = sandbox.user_workspace(ALICE)
    _write(
        os.path.join(alice_root, "example.py"),
        "import urllib.request\n"
        "try:\n"
        "    urllib.request.urlopen('https://example.com/', timeout=5)\n"
        "    print('connected')\n"
        "except Exception as exc:\n"
        "    print('denied:%s' % type(exc).__name__)\n",
    )
    sandbox.set_owner(ALICE)
    try:
        out = runner.run_code("example.py", network=True)
    finally:
        sandbox.set_owner(None)
    assert "connected" not in out
    assert "denied:" in out, out


def test_network_public_https_pypi_head_allowed(tmp_path, monkeypatch):
    """隔离内公开 https://pypi.org/ 的 HEAD 请求可经由任务出口完成（显式 opt-in）。"""
    _enable_isolation(monkeypatch, tmp_path)
    _require_isolation()
    _require_test_network()
    _set_role_network("basic")
    alice_root = sandbox.user_workspace(ALICE)
    _write(
        os.path.join(alice_root, "pypi.py"),
        "import urllib.request\n"
        "req = urllib.request.Request('https://pypi.org/', method='HEAD')\n"
        "resp = urllib.request.urlopen(req, timeout=20)\n"
        "print('status=%d' % resp.status)\n",
    )
    sandbox.set_owner(ALICE)
    try:
        out = runner.run_code("pypi.py", network=True, timeout=60)
    finally:
        sandbox.set_owner(None)
    assert re.search(r"status=2\d\d", out), out


def test_network_node_fetch_pypi_head_allowed(tmp_path, monkeypatch):
    """Node v22.23+ 的 fetch 走 NODE_USE_ENV_PROXY/HTTPS_PROXY，同样能 HEAD pypi。"""
    _enable_isolation(monkeypatch, tmp_path)
    _require_isolation()
    _require_test_network()
    _set_role_network("basic")
    alice_root = sandbox.user_workspace(ALICE)
    _write(
        os.path.join(alice_root, "pypi.mjs"),
        "fetch('https://pypi.org/', { method: 'HEAD' })\n"
        "  .then((resp) => { console.log('status=' + resp.status); })\n"
        "  .catch((err) => { console.log('denied:' + (err && err.message)); });\n",
    )
    sandbox.set_owner(ALICE)
    try:
        out = runner.run_code("pypi.mjs", network=True, timeout=60)
    finally:
        sandbox.set_owner(None)
    assert "denied:" not in out, out
    assert re.search(r"status=2\d\d", out), out


def test_ban_mid_run_skips_writeback(tmp_path, monkeypatch):
    """任务开始后被封禁：写回前重新查库失败，整份副本丢弃、不落盘。"""
    _enable_isolation(monkeypatch, tmp_path)
    _require_isolation()
    alice_root = sandbox.user_workspace(ALICE)
    _write(
        os.path.join(alice_root, "ban_write.py"),
        "open('banned.txt', 'w').write('x')\nprint('done')\n",
    )

    def on_start(_proc=None, _kill=None):
        auth.set_ban(ALICE, minutes=10)

    result = execution.run_task(
        execution.TaskSpec(
            owner=ALICE, language="python", path="ban_write.py",
            on_start=on_start, timeout=30,
        )
    )
    assert result.exit_code == 0, result.output
    assert not os.path.exists(os.path.join(alice_root, "banned.txt"))
    assert any("权限" in note or "未回写" in note for note in result.warnings), result.warnings


def test_demotion_mid_run_revokes_network_and_skips_writeback(tmp_path, monkeypatch):
    """管理员任务运行中被降级：联网授权失效，写回前复核拒绝。"""
    _enable_isolation(monkeypatch, tmp_path)
    _require_isolation()
    _set_role_network("off", admin_level="extended")
    admin_root = sandbox.user_workspace(ADMIN)
    _write(
        os.path.join(admin_root, "demote.py"),
        "open('demoted.txt', 'w').write('x')\nprint('done')\n",
    )

    def on_start(_proc=None, _kill=None):
        with db.cursor() as conn:
            conn.execute("UPDATE users SET is_admin = 0 WHERE id = ?", (ADMIN,))

    result = execution.run_task(
        execution.TaskSpec(
            owner=ADMIN, language="python", path="demote.py",
            network=True, on_start=on_start, timeout=30,
        )
    )
    assert result.exit_code == 0, result.output
    assert not os.path.exists(os.path.join(admin_root, "demoted.txt"))
    assert any("权限" in note or "未回写" in note for note in result.warnings), result.warnings


# ---------------- Task-53：副本可执行位 / 纯 chmod 识别 / 删除失败说明 ----------------


def _file_mode(path) -> int:
    return stat.S_IMODE(os.lstat(path).st_mode)


def test_copy_file_keeps_owner_exec_bit_and_mode_domain(tmp_path):
    """副本只保留所有者执行位（0600/0700），并在摘要里用域外前缀标出可执行位。"""
    uid = os.getuid()
    exe = tmp_path / "run.sh"
    exe.write_text("#!/bin/sh\necho hi\n", encoding="utf-8")
    os.chmod(exe, 0o755)
    copied = tmp_path / "run-copy.sh"
    digest = execution._copy_file(str(exe), str(copied), uid, uid)
    assert _file_mode(copied) == 0o700, "隔离副本只给所有者执行位，不带 group/other x"
    assert digest.startswith("x:"), "可执行文件的摘要要带明确域外前缀"
    assert digest[2:] == hashlib.sha256(exe.read_bytes()).hexdigest()
    # _hash_fd / _hash_file 用同一域，基线才能和副本扫描结果比较
    assert execution._hash_file(str(exe)) == digest

    plain = tmp_path / "data.txt"
    plain.write_text("data", encoding="utf-8")
    os.chmod(plain, 0o644)
    copied_plain = tmp_path / "data-copy.txt"
    digest_plain = execution._copy_file(str(plain), str(copied_plain), uid, uid)
    assert _file_mode(copied_plain) == 0o600
    assert digest_plain == hashlib.sha256(b"data").hexdigest(), "非可执行文件保持原 sha256"
    assert execution._hash_file(str(plain)) == digest_plain

    # 源文件带 setuid：副本不能继承任何提权位，只保留所有者执行位
    suid = tmp_path / "suid.bin"
    suid.write_text("x", encoding="utf-8")
    os.chmod(suid, 0o4755)
    copied_suid = tmp_path / "suid-copy.bin"
    digest_suid = execution._copy_file(str(suid), str(copied_suid), uid, uid)
    assert _file_mode(copied_suid) == 0o700
    assert digest_suid.startswith("x:")


def test_writeback_detects_pure_chmod_change(tmp_path):
    """纯 chmod（内容不变）也要被基线识别，并同步所有者执行位；不误报成功。"""
    user_root = tmp_path / "user"
    user_root.mkdir()
    host = user_root / "tool.sh"
    host.write_text("echo hi\n", encoding="utf-8")
    os.chmod(host, 0o700)
    baseline = {"tool.sh": execution._hash_file(str(host))}

    work = tmp_path / "work"
    work.mkdir()
    copy = work / "tool.sh"
    copy.write_text("echo hi\n", encoding="utf-8")
    os.chmod(copy, 0o600)          # 只去掉所有者执行位
    results, _stats, complete = execution._scan_results(str(work), set())
    assert complete is True
    assert results["tool.sh"][0] != baseline["tool.sh"], "纯 chmod 必须改变摘要域"

    notes = execution._write_back(str(user_root), str(work), baseline, set())
    assert _file_mode(host) == 0o600, notes
    assert any("回写 1 个文件" in note for note in notes), notes

    # 反向：副本加上可执行位，宿主已有文件要同步为 0700
    host2 = user_root / "run2.sh"
    host2.write_text("echo two\n", encoding="utf-8")
    os.chmod(host2, 0o600)
    baseline2 = {"run2.sh": execution._hash_file(str(host2))}
    work2 = tmp_path / "work2"
    work2.mkdir()
    copy2 = work2 / "run2.sh"
    copy2.write_text("echo two\n", encoding="utf-8")
    os.chmod(copy2, 0o700)
    notes2 = execution._write_back(str(user_root), str(work2), baseline2, set())
    assert _file_mode(host2) == 0o700, notes2


def test_precheck_write_detects_concurrent_chmod(tmp_path):
    """宿主侧并发 chmod（内容不变）也要按并发修改拒绝覆盖。"""
    user_root = tmp_path / "user"
    user_root.mkdir()
    host = user_root / "tool.sh"
    host.write_text("echo hi\n", encoding="utf-8")
    os.chmod(host, 0o700)
    baseline = execution._hash_file(str(host))
    os.chmod(host, 0o600)
    ok, why = execution._precheck_write(str(user_root), "tool.sh", baseline)
    assert ok is False
    assert "并发修改" in why


def test_apply_write_syncs_owner_exec_without_widening(tmp_path):
    """写回只同步所有者执行位：不放宽私有 rw、不加 group/other x、不带提权位。"""
    user_root = tmp_path / "user"
    user_root.mkdir()
    target = user_root / "keep.txt"
    target.write_text("OLD", encoding="utf-8")
    os.chmod(target, 0o640)
    src = tmp_path / "new.txt"
    src.write_text("NEW", encoding="utf-8")
    os.chmod(src, 0o700)
    base = execution._hash_file(str(target))
    assert execution._apply_write(str(user_root), str(src), "keep.txt", base) == "written"
    assert target.read_text(encoding="utf-8") == "NEW"
    mode = _file_mode(target)
    assert mode & 0o100, "源文件所有者可执行位要同步到目标"
    assert mode & 0o011 == 0, "不能给 group/other 加执行位"
    assert mode & 0o7000 == 0, "禁止 setuid/setgid/sticky"
    assert mode & 0o600 == 0o600, "原有私有读写位不能被放宽/收窄"

    # 新建文件：私有不放大；源可执行才给 0700
    exec_src = tmp_path / "tool.sh"
    exec_src.write_text("x", encoding="utf-8")
    os.chmod(exec_src, 0o755)
    assert execution._apply_write(str(user_root), str(exec_src), "fresh.sh", None) == "written"
    assert _file_mode(user_root / "fresh.sh") == 0o700

    plain_src = tmp_path / "plain.txt"
    plain_src.write_text("p", encoding="utf-8")
    os.chmod(plain_src, 0o644)
    assert execution._apply_write(str(user_root), str(plain_src), "fresh.txt", None) == "written"
    assert _file_mode(user_root / "fresh.txt") == 0o600


def test_writeback_delete_failure_reports_incomplete(tmp_path, monkeypatch):
    """删除阶段失败不能静默：要明确报告“回写未全部成功”，且不误报删光。"""
    user_root = tmp_path / "user"
    user_root.mkdir()
    for name in ("a.txt", "b.txt"):
        (user_root / name).write_text(name, encoding="utf-8")
    baseline = {
        name: execution._hash_file(str(user_root / name))
        for name in ("a.txt", "b.txt")
    }
    work = tmp_path / "work"
    work.mkdir()
    real_delete = execution._apply_delete

    def flaky_delete(user_root_arg, rel, digest):
        if rel == "b.txt":
            return "conflict"
        return real_delete(user_root_arg, rel, digest)

    monkeypatch.setattr(execution, "_apply_delete", flaky_delete)
    notes = execution._write_back(str(user_root), str(work), baseline, set())
    assert not (user_root / "a.txt").exists()
    assert (user_root / "b.txt").exists()
    assert any("删除 1 个文件" in note for note in notes), notes
    assert any("未全部成功" in note for note in notes), notes
    assert not any("删除 2 个文件" in note for note in notes), notes
