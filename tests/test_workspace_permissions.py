"""工作区权限：本人私有工作区可读写，共享技能目录只读，浏览器目录按用户隔离。

覆盖 Task 1A 的要求，先于实现落盘（TDD 红灯用例）：

- 两个**真实账号**（auth.create_user 建出来的 id）各自的工作区增删改查；
- 跨账号读写删一律拒绝（含 users/<别人>/ 前缀、../ 绕行）；
- 共享技能目录（workspace/skills，线上是指向 /opt/taffy-skills 的受管链接）
  只允许读；写/删一律拒绝，共享目录里的链接也不能把路径带出真实共享根；
- browser/<uid> 按当前用户正确映射，本人可读写自己的目录，别人的一律拒绝；
- docs.extract_images / forensics.carve_files / render.save_artifact 这些
  **间接写**入口同样不能写共享目录，但本人工区照常可写；
- 无身份（owner=None）保留开发 CLI 兼容：全局 workspace 可读写（后台/CLI 依赖），
  但共享技能仍是只读，不能借缺失 owner 退回一个可写的全局目录；
- 后台管理入口（deck/web/content.py 那种已认证的全局路线）照旧管理 workspace。
"""
import os
from types import SimpleNamespace

import pytest

from deck import auth, db, sandbox
from deck.tools import docs, files, forensics, render


@pytest.fixture(autouse=True)
def perm(tmp_path, monkeypatch):
    """一套真实磁盘布局：workspace + 共享技能链接 + 两个真实账号。"""
    ws = tmp_path / "workspace"
    ws.mkdir()

    # 共享技能目录：真实目录在 workspace 之外，workspace/skills 是受管链接（线上形态）
    shared = tmp_path / "shared-skills"
    (shared / "demo").mkdir(parents=True)
    (shared / "demo" / "script.py").write_text("print('hi')\n", encoding="utf-8")
    try:
        os.symlink(shared, ws / "skills")
    except (OSError, NotImplementedError):
        pytest.skip("这个平台不支持软链接，跳过共享技能目录用例")

    monkeypatch.setattr(sandbox, "WORKSPACE", str(ws))

    # 两个真实账号：不手写 id，走创建用户的真实入口
    monkeypatch.setattr(db, "DB_PATH", str(tmp_path / "test.db"))
    monkeypatch.setattr(db, "_ready", False)
    db.init()
    alice, err = auth.create_user("alice", "password123")
    assert not err, err
    bob, err = auth.create_user("bob", "password123")
    assert not err, err

    monkeypatch.setattr(sandbox, 'current_session', lambda: None)
    sandbox.set_owner(alice["id"])
    yield SimpleNamespace(ws=ws, shared=shared, alice=alice["id"], bob=bob["id"])
    sandbox.set_owner(None)
    monkeypatch.setattr(db, "_ready", False)


def _user_root(owner):
    return os.path.realpath(sandbox.user_workspace(owner))


def test_普通账号本人工作区能完整增删改查(perm):
    root = _user_root(perm.alice)

    # 新增
    assert "已写入" in files.write_file("notes/todo.txt", "v1")
    assert files.read_file("notes/todo.txt") == "v1"
    assert "todo.txt" in files.list_files("notes")
    # 更新
    assert "已写入" in files.write_file("notes/todo.txt", "v2")
    assert files.read_file("notes/todo.txt") == "v2"
    with open(os.path.join(root, "notes", "todo.txt"), encoding="utf-8") as fh:
        assert fh.read() == "v2"
    # 删除文件
    assert "已删除" in files.delete_file("notes/todo.txt")
    assert "不存在" in files.read_file("notes/todo.txt")
    # 删除目录（要显式 recursive）
    files.write_file("notes/sub/a.txt", "a")
    assert "错误" in files.delete_file("notes/sub")
    assert "已删除" in files.delete_file("notes/sub", recursive=True)
    assert not os.path.exists(os.path.join(root, "notes", "sub"))


def test_两个真实账号的工作区互不可见(perm):
    assert perm.alice != perm.bob
    files.write_file("notes/secret.txt", "alice-only")
    alice_file = os.path.join(_user_root(perm.alice), "notes", "secret.txt")
    assert os.path.isfile(alice_file)

    sandbox.set_owner(perm.bob)
    # bob 看不到 alice 的文件：同名相对路径只会落到 bob 自己的目录
    assert "不存在" in files.read_file("notes/secret.txt")
    for bad in (f"users/{perm.alice}/notes/secret.txt",
                f"../users/{perm.alice}/notes/secret.txt",
                f"/{perm.ws}/users/{perm.alice}/notes/secret.txt"):
        with pytest.raises(ValueError):
            files.read_file(bad)
        with pytest.raises(ValueError):
            files.write_file(bad, "pwn")
    with pytest.raises(ValueError):
        files.delete_file(f"users/{perm.alice}/notes/secret.txt")

    # bob 写自己的同名文件，不能影响 alice
    assert "已写入" in files.write_file("notes/secret.txt", "bob-only")
    assert os.path.isfile(os.path.join(_user_root(perm.bob), "notes", "secret.txt"))
    sandbox.set_owner(perm.alice)
    assert files.read_file("notes/secret.txt") == "alice-only"


def test_共享技能目录只读且链接不能跳出去(perm):
    # 读：所有账号都能读真正的共享技能目录（run_code 的技能脚本靠它）
    assert "print('hi')" in files.read_file("skills/demo/script.py")
    assert "script.py" in files.list_files("skills/demo")

    # 写 / 删：必须拒绝，共享目录里不能多出文件
    with pytest.raises(ValueError):
        files.write_file("skills/demo/evil.py", "pwn")
    with pytest.raises(ValueError):
        files.delete_file("skills/demo/script.py")
    assert not (perm.shared / "demo" / "evil.py").exists()
    assert (perm.shared / "demo" / "script.py").is_file()

    # 共享目录里的链接不能把访问带出真实共享根
    outside = perm.ws.parent / "outside-secret.txt"
    outside.write_text("secret", encoding="utf-8")
    os.symlink(outside, perm.shared / "leak.txt")
    with pytest.raises(ValueError):
        files.read_file("skills/leak.txt")
    with pytest.raises(ValueError):
        files.write_file("skills/leak.txt", "pwn")


def test_浏览器目录按用户映射且不能访问别人(perm):
    alice_dir = perm.ws / "browser" / str(perm.alice)
    bob_dir = perm.ws / "browser" / str(perm.bob)
    alice_dir.mkdir(parents=True)
    bob_dir.mkdir(parents=True)
    (alice_dir / "shot.png").write_text("alice-shot", encoding="utf-8")
    (bob_dir / "shot.png").write_text("bob-shot", encoding="utf-8")

    # 本人的 browser 根就是 workspace/browser/<自己的 id>
    assert "shot.png" in files.list_files("browser")
    assert files.read_file(f"browser/{perm.alice}/shot.png") == "alice-shot"
    # 本人可以往自己的浏览器目录写，且只落在自己目录下
    assert "已写入" in files.write_file(f"browser/{perm.alice}/note.txt", "mine")
    assert (alice_dir / "note.txt").is_file()
    assert not (bob_dir / "note.txt").exists()

    # 别人的浏览器目录：读 / 写 / 删都拒绝
    for call in (lambda: files.read_file(f"browser/{perm.bob}/shot.png"),
                 lambda: files.write_file(f"browser/{perm.bob}/x.txt", "x"),
                 lambda: files.delete_file(f"browser/{perm.bob}/shot.png")):
        with pytest.raises(ValueError):
            call()
    assert (bob_dir / "shot.png").is_file()

    # bob 视角只能看到自己的
    sandbox.set_owner(perm.bob)
    assert files.read_file(f"browser/{perm.bob}/shot.png") == "bob-shot"
    with pytest.raises(ValueError):
        files.read_file(f"browser/{perm.alice}/shot.png")


def test_间接写工具不能把文件写进共享技能目录(perm):
    files.write_file("samples/fake.pdf", "not a real pdf")
    files.write_file("samples/carve.bin", "no signatures here")

    # docs.extract_images 的 out_dir 是用户可控的写路径
    with pytest.raises(ValueError):
        docs.extract_images("samples/fake.pdf", out_dir="skills/extracted")
    # forensics.carve_files 的 out_dir 同样是用户可控的写路径
    with pytest.raises(ValueError):
        forensics.carve_files("samples/carve.bin", out_dir="skills/carved")
    # render.save_artifact 的 save_path 也是写路径
    aid = render._store("<html><body>hi</body></html>", "权限测试")
    with pytest.raises(ValueError):
        render.save_artifact(aid, "skills/card.html", owner=perm.alice)

    assert not (perm.shared / "extracted").exists()
    assert not (perm.shared / "carved").exists()
    assert not (perm.shared / "card.html").exists()


def test_间接写工具在本人工作区仍能正常写(perm):
    root = _user_root(perm.alice)
    samples = os.path.join(root, "samples")
    os.makedirs(samples, exist_ok=True)
    # 造一个带 JPEG 头尾签名的样本，雕复应该能写出文件
    with open(os.path.join(samples, "embedded.jpg"), "wb") as fh:
        fh.write(b"\xff\xd8\xff" + b"hello" + b"\xff\xd9")
    out = forensics.carve_files("samples/embedded.jpg", out_dir="samples/carved")
    assert "carved_" in out
    assert any(name.startswith("carved_")
               for name in os.listdir(os.path.join(samples, "carved")))

    aid = render._store("<html><body>ok</body></html>", "保存测试")
    info = render.save_artifact(aid, "artifacts/card.html", owner=perm.alice)
    assert info["saved_path"] == "artifacts/card.html"
    assert os.path.isfile(os.path.join(root, "artifacts", "card.html"))


def test_无身份调用保留开发CLI兼容但不能写共享技能(perm):
    sandbox.set_owner(None)
    # 共享技能读仍然可以
    assert "print('hi')" in files.read_file("skills/demo/script.py")
    # 共享技能写一律拒绝：不能借缺失 owner 退回一个可写的全局目录
    with pytest.raises(ValueError):
        files.write_file("skills/demo/evil.py", "pwn")
    with pytest.raises(ValueError):
        render.save_artifact(render._store("<html></html>", "x"), "skills/x.html")
    assert not (perm.shared / "demo" / "evil.py").exists()

    # 开发 CLI：没有登录身份时保持旧行为，落在全局 workspace，而不是 users/<id> 下
    assert "已写入" in files.write_file("cli-note.txt", "legacy")
    assert os.path.isfile(str(perm.ws / "cli-note.txt"))
    assert files.read_file("cli-note.txt") == "legacy"


def test_后台管理入口仍然管理全局工作区(perm):
    # 后台接口（content.py）已认证，不走模型 owner：仍是 workspace 根
    sandbox.set_owner(None)
    assert sandbox.safe_path(".") == os.path.realpath(str(perm.ws))
    assert sandbox.safe_path("browser") == os.path.realpath(str(perm.ws / "browser"))

    target = sandbox.safe_path("samples/admin.bin")
    assert target == os.path.realpath(str(perm.ws / "samples" / "admin.bin"))
    os.makedirs(os.path.dirname(target), exist_ok=True)
    with open(target, "wb") as fh:
        fh.write(b"admin")
    assert files.read_file("samples/admin.bin") == "admin"
    # 后台删除接口复用的就是 files.delete_file
    assert "已删除" in files.delete_file("samples/admin.bin")
    assert not os.path.exists(str(perm.ws / "samples" / "admin.bin"))


def test_越界与符号链接写入仍被拒绝(perm):
    root = _user_root(perm.alice)
    for bad in ("../outside.txt", "/etc/passwd", "a/../../outside.txt"):
        with pytest.raises(ValueError):
            files.write_file(bad, "x")
        with pytest.raises(ValueError):
            files.read_file(bad)

    outside = perm.ws.parent / "escape"
    outside.mkdir()
    os.symlink(outside, os.path.join(root, "escape-link"))
    with pytest.raises(ValueError):
        files.write_file("escape-link/pwn.txt", "x")
    with pytest.raises(ValueError):
        files.read_file("escape-link/pwn.txt")


def test_间接读工具仍能读本人工作区和共享技能(perm):
    files.write_file("samples/fake.pdf", "not a pdf")
    # 读路径没有被写权限改造误伤
    assert "打不开" in docs.read_pdf("samples/fake.pdf")
    shared_hash = forensics.hash_file("skills/demo/script.py")
    assert "MD5" in shared_hash and "SHA256" in shared_hash
    assert "script.py" in forensics.identify_file("skills/demo/script.py")


# ---------------- 可信根本身是链接 / owner 路径段不安全 / 别名写共享目录 ----------------


def test_users目录本身是链接时拒绝(perm, tmp_path, monkeypatch):
    """workspace/users 若是链接，user_workspace 不能把它当成可信根。"""
    ws = tmp_path / "ws-users-link"
    ws.mkdir()
    elsewhere = tmp_path / "elsewhere-users"
    elsewhere.mkdir()
    os.symlink(elsewhere, ws / "users")
    monkeypatch.setattr(sandbox, "WORKSPACE", str(ws))

    sandbox.set_owner(perm.alice)
    with pytest.raises(ValueError):
        files.read_file("a.txt")
    with pytest.raises(ValueError):
        files.write_file("a.txt", "x")
    # 无身份的后台路线也不能借链接 users/ 乱写
    sandbox.set_owner(None)
    with pytest.raises(ValueError):
        files.write_file(f"users/{perm.alice}/a.txt", "x")
    assert not (elsewhere / str(perm.alice) / "a.txt").exists()


def test_本人用户目录是链接时拒绝(perm, tmp_path, monkeypatch):
    """users/<本人 id> 若是链接（指到别人目录），不能把链接目标当成本人可信根。"""
    ws = tmp_path / "ws-user-link"
    ws.mkdir()
    (ws / "users").mkdir()
    bob_dir = ws / "users" / str(perm.bob)
    bob_dir.mkdir()
    (bob_dir / "secret.txt").write_text("bob-secret", encoding="utf-8")
    os.symlink(bob_dir, ws / "users" / str(perm.alice))
    monkeypatch.setattr(sandbox, "WORKSPACE", str(ws))

    sandbox.set_owner(perm.alice)
    with pytest.raises(ValueError):
        files.read_file("secret.txt")
    with pytest.raises(ValueError):
        files.write_file("evil.txt", "x")
    assert not (bob_dir / "evil.txt").exists()
    assert (bob_dir / "secret.txt").read_text(encoding="utf-8") == "bob-secret"


def test_browser目录本身是链接时拒绝(perm, tmp_path, monkeypatch):
    """workspace/browser 若是链接，不能把链接目标当作浏览器可信根。"""
    ws = tmp_path / "ws-browser-link"
    ws.mkdir()
    elsewhere = tmp_path / "elsewhere-browser"
    (elsewhere / str(perm.bob)).mkdir(parents=True)
    (elsewhere / str(perm.bob) / "shot.png").write_text("bob-shot", encoding="utf-8")
    os.symlink(elsewhere, ws / "browser")
    monkeypatch.setattr(sandbox, "WORKSPACE", str(ws))

    sandbox.set_owner(perm.alice)
    with pytest.raises(ValueError):
        files.list_files("browser")
    with pytest.raises(ValueError):
        files.read_file(f"browser/{perm.alice}/shot.png")
    with pytest.raises(ValueError):
        files.write_file(f"browser/{perm.alice}/x.txt", "x")
    # 后台/CLI 路线也不能借链接 browser/ 访问到链接目标
    sandbox.set_owner(None)
    with pytest.raises(ValueError):
        files.write_file(f"browser/{perm.bob}/x.txt", "x")
    assert not (elsewhere / str(perm.bob) / "x.txt").exists()


def test_本人浏览器目录是链接时拒绝(perm, tmp_path, monkeypatch):
    """browser/<本人 id> 若是链接（指到别人目录），不能把链接目标当成本人浏览器根。"""
    ws = tmp_path / "ws-own-browser-link"
    ws.mkdir()
    browser = ws / "browser"
    browser.mkdir()
    bob_dir = browser / str(perm.bob)
    bob_dir.mkdir()
    (bob_dir / "shot.png").write_text("bob-shot", encoding="utf-8")
    os.symlink(bob_dir, browser / str(perm.alice))
    monkeypatch.setattr(sandbox, "WORKSPACE", str(ws))

    sandbox.set_owner(perm.alice)
    with pytest.raises(ValueError):
        files.read_file(f"browser/{perm.alice}/shot.png")
    with pytest.raises(ValueError):
        files.write_file(f"browser/{perm.alice}/x.txt", "x")
    assert not (bob_dir / "x.txt").exists()
    assert (bob_dir / "shot.png").read_text(encoding="utf-8") == "bob-shot"


def test_不安全owner路径段被拒绝(tmp_path, monkeypatch):
    """owner 只能是单一路径段；旧的合法字符串 owner 照常可用，越界的路径段拒绝。"""
    ws = tmp_path / "ws-owner-check"
    ws.mkdir()
    monkeypatch.setattr(sandbox, "WORKSPACE", str(ws))

    for bad in ("..", ".", "", "../escape", "a/b", "a\\b", "x\x00y"):
        sandbox.set_owner(bad)
        with pytest.raises(ValueError):
            files.write_file("note.txt", "x")
        with pytest.raises(ValueError):
            files.read_file("note.txt")
    sandbox.set_owner(None)
    assert not (ws / "escape").exists()
    assert not (ws / "note.txt").exists()


def test_旧的安全字符串owner仍可用(tmp_path, monkeypatch):
    """兼容历史用字符串 owner 的调用方（测试/维护脚本）：安全字符串照常读写。"""
    ws = tmp_path / "ws-legacy-owner"
    ws.mkdir()
    monkeypatch.setattr(sandbox, "WORKSPACE", str(ws))

    sandbox.set_owner("legacy_owner_1")
    monkeypatch.setattr(sandbox, 'current_session', lambda: None)
    assert "已写入" in files.write_file("notes/a.txt", "ok")
    assert files.read_file("notes/a.txt") == "ok"
    root = os.path.realpath(sandbox.user_workspace("legacy_owner_1"))
    assert root.endswith(os.path.join("users", "legacy_owner_1", "standalone"))
    assert os.path.isfile(os.path.join(root, "notes", "a.txt"))


def test_无身份不能通过别名链接写入共享技能(tmp_path, monkeypatch):
    """owner=None 时，workspace 里指向真实共享技能目录的别名链接也不能写进去。"""
    ws = tmp_path / "ws-alias-write"
    skill = ws / "skills" / "demo"
    skill.mkdir(parents=True)
    (skill / "script.py").write_text("print('hi')\n", encoding="utf-8")
    os.symlink(ws / "skills", ws / "skill-alias")
    (ws / "data").mkdir()
    os.symlink("../skills", ws / "data" / "nested")
    monkeypatch.setattr(sandbox, "WORKSPACE", str(ws))

    sandbox.set_owner(None)
    for bad in ("skill-alias/demo/evil1.py", "data/nested/demo/evil2.py"):
        with pytest.raises(ValueError):
            files.write_file(bad, "pwn")
    assert not (skill / "evil1.py").exists()
    assert not (skill / "evil2.py").exists()
    # 管理入口本身不能被误伤：普通位置照常可写
    assert "已写入" in files.write_file("admin-note.txt", "ok")
    assert os.path.isfile(str(ws / "admin-note.txt"))
